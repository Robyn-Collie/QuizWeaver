"""Storage for the privacy guard's private terms: class rosters and the never-send list.

These values exist only so the guard can remove them from outbound prompts.
They live in the local database and are never sent anywhere.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from src.database import Class, NeverSendTerm, RosterEntry, get_engine, get_session
from src.llm_provider import ProviderError


class PrivateTermsUnavailableError(ProviderError):
    """The roster could not be read, so a guarded request must not be sent.

    A ``ProviderError`` so existing error handling shows the teacher the
    plain-language ``user_message``.
    """

    def __init__(self, user_message: str):
        super().__init__(user_message, provider_name="privacy-guard", error_code="privacy_guard")


def _clean_lines(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        v = " ".join((v or "").split())
        if v and v.casefold() not in seen:
            seen.add(v.casefold())
            out.append(v)
    return out


# --- Rosters -------------------------------------------------------------------


def get_roster(session: Session, class_id: int) -> list[str]:
    """Return the roster names for one class section, in entry order."""
    rows = session.query(RosterEntry).filter_by(class_id=class_id).order_by(RosterEntry.id).all()
    return [r.display_name for r in rows]


def set_roster(session: Session, class_id: int, names: Iterable[str]) -> list[str]:
    """Replace a class section's roster. Blank lines and duplicates are dropped.

    Raises:
        ValueError: If the class does not exist.
    """
    if session.get(Class, class_id) is None:
        raise ValueError(f"Class {class_id} not found")
    cleaned = _clean_lines(names)
    session.query(RosterEntry).filter_by(class_id=class_id).delete()
    for name in cleaned:
        session.add(RosterEntry(class_id=class_id, display_name=name))
    session.commit()
    return cleaned


# --- Never-send list -----------------------------------------------------------


def list_never_send(session: Session) -> list[str]:
    return [t.term for t in session.query(NeverSendTerm).order_by(NeverSendTerm.term).all()]


def set_never_send(session: Session, terms: Iterable[str]) -> list[str]:
    """Replace the never-send list."""
    cleaned = _clean_lines(terms)
    session.query(NeverSendTerm).delete()
    for term in cleaned:
        session.add(NeverSendTerm(term=term))
    session.commit()
    return cleaned


def add_never_send(session: Session, term: str) -> bool:
    """Add one term. Returns False if it was blank or already present."""
    term = " ".join((term or "").split())
    if not term:
        return False
    existing = {t.casefold() for t in list_never_send(session)}
    if term.casefold() in existing:
        return False
    session.add(NeverSendTerm(term=term))
    session.commit()
    return True


def remove_never_send(session: Session, term: str) -> bool:
    for row in session.query(NeverSendTerm).all():
        if row.term.casefold() == (term or "").strip().casefold():
            session.delete(row)
            session.commit()
            return True
    return False


# --- Loader used by the guard --------------------------------------------------


def _is_missing_table(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg or ("relation" in msg and "does not exist" in msg)


def load_private_terms(config: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Read every roster name and never-send term for the guard.

    Returns ``([], [])`` when no database is configured, the SQLite file does
    not exist yet, or the tables predate migration 014: in each case there is
    nothing stored to protect, and the pattern rules still apply.

    Any other failure raises :class:`PrivateTermsUnavailableError`. The guard
    fails closed: a request that might carry roster names is refused rather
    than sent unredacted.
    """
    db_path = ((config or {}).get("paths") or {}).get("database_file")
    database_url = os.environ.get("DATABASE_URL")
    if not database_url and (not db_path or not os.path.exists(db_path)):
        return [], []

    def read_column(session: Session, column: Any) -> list[str]:
        # Each table is read on its own, so one missing table never hides
        # the other's terms.
        try:
            return [row[0] for row in session.query(column).all()]
        except (OperationalError, ProgrammingError) as exc:
            if not _is_missing_table(exc):
                raise
            session.rollback()  # PostgreSQL aborts the transaction on error
            return []

    engine = None
    try:
        engine = get_engine(db_path=db_path, url=database_url)
        session = get_session(engine)
        try:
            roster = read_column(session, RosterEntry.display_name)
            never = read_column(session, NeverSendTerm.term)
        finally:
            session.close()
        return roster, never
    except (OperationalError, ProgrammingError) as exc:
        raise PrivateTermsUnavailableError(
            "QuizWeaver could not read your class rosters, so it did not send this request. "
            "Close other programs using the database and try again."
        ) from exc
    except Exception as exc:
        raise PrivateTermsUnavailableError(
            "QuizWeaver could not read your class rosters, so it did not send this request."
        ) from exc
    finally:
        if engine is not None:
            engine.dispose()
