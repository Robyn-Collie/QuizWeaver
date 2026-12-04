"""The request context every service takes first (ADR 0003, rule 1)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

SOURCES = ("web", "cli", "api", "mcp")


@dataclass
class RequestContext:
    """Who is asking, from where, with which database session and config.

    Attributes:
        teacher_id: ``users.id`` of the teacher making the request, or None.
            None is normal for the CLI (a local operator working on the
            database file directly) and for web sessions created before
            accounts existed.
        session: SQLAlchemy session. The caller owns its lifecycle.
        config: Application config dict.
        source: "web", "cli", "api" or "mcp".
        scopes: What this caller may do: {"read"} or {"read", "write"}.
            Web and CLI callers get both; API callers get their token's scope.
    """

    teacher_id: int | None
    session: Any
    config: dict[str, Any]
    source: str = "web"
    scopes: frozenset[str] = field(default_factory=lambda: frozenset({"read", "write"}))

    def __post_init__(self) -> None:
        if self.source not in SOURCES:
            raise ValueError(f"Unknown request source '{self.source}'. Use one of: {', '.join(SOURCES)}.")
        self.scopes = frozenset(self.scopes)

    @property
    def is_local_operator(self) -> bool:
        """True for the CLI, which already has the whole database file.

        Ownership checks protect one teacher's classes from another teacher
        signed in to the same server. Someone running the CLI can open the
        SQLite file directly, so checking ownership there would protect
        nothing; the CLI acts as the local operator instead.
        """
        return self.source == "cli" and self.teacher_id is None

    @contextlib.contextmanager
    def bind_teacher(self) -> Iterator[None]:
        """Tell the model gateway whose monthly budget this call spends."""
        from src.model_gateway import _current_teacher, set_current_teacher

        token = set_current_teacher(self.teacher_id)
        try:
            yield
        finally:
            try:
                _current_teacher.reset(token)
            except ValueError:
                _current_teacher.set(None)
