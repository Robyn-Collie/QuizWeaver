"""Deterministic privacy guard for every outbound language-model request.

Every prompt that leaves the machine passes through :class:`PrivacyGuard`
before it reaches a provider SDK. The guard is rule-based on purpose: the
same input always produces the same redaction, teachers can read exactly
what was removed, and no model is asked to decide what counts as private.

What it removes:

* Roster names stored for the teacher's class sections (full names and
  their capitalized parts). There is no "send anyway" path for these.
* Email addresses.
* Phone numbers (US formats with separators or a leading +1).
* ID-like numbers: runs of 7+ digits, or any number after "ID", "student #",
  "student number" and similar labels.
* Street addresses ("123 Main Street", "45 Oak Ave Apt 2").
* The teacher's own "never send" terms.

Each value is swapped for a stable placeholder (``Student A``, ``[EMAIL-1]``,
...). The mapping lives only in memory for that one request; the model's
reply is passed back through :meth:`RedactionSession.restore` so the teacher
sees the real names again.

The guard is wired into ``LLMProvider.generate`` (see ``src/llm_provider.py``),
so a provider cannot be called without it.
"""

from __future__ import annotations

import json
import logging
import re
import string
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Categories, in the order they are applied. Order matters: emails before
# phone/ID patterns so "jo.lee1234567@x.org" is one email, not an email plus
# an ID; addresses before bare IDs so a house number stays with its street.
CATEGORY_NEVER_SEND = "never_send"
CATEGORY_ROSTER = "roster_name"
CATEGORY_EMAIL = "email"
CATEGORY_ADDRESS = "address"
CATEGORY_PHONE = "phone"
CATEGORY_ID = "id_number"

CATEGORY_REASONS = {
    CATEGORY_ROSTER: "Matches a name on a stored class roster",
    CATEGORY_EMAIL: "Looks like an email address",
    CATEGORY_ADDRESS: "Looks like a street address",
    CATEGORY_PHONE: "Looks like a phone number",
    CATEGORY_ID: "Looks like a student or account ID number",
    CATEGORY_NEVER_SEND: "On the teacher's never-send list",
}

_PLACEHOLDER_PREFIX = {
    CATEGORY_EMAIL: "EMAIL",
    CATEGORY_ADDRESS: "ADDRESS",
    CATEGORY_PHONE: "PHONE",
    CATEGORY_ID: "ID",
    CATEGORY_NEVER_SEND: "PRIVATE",
}

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# (555) 123-4567 | (555)-123-4567 | 555-123-4567 | 555.123.4567 | +1 555 123 4567
# Separators are required so plain numbers in lesson text are left alone. A
# trailing sentence period is fine; a following decimal digit is not.
PHONE_RE = re.compile(
    r"(?<![\w.])(?:\+?1[\s.-]?)?(?:\(\d{3}\)[\s-]?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\w|\.\d)"
    # 7-digit local numbers, dash only: 555-0199
    r"|(?<![\w.-])\d{3}-\d{4}(?![\w-]|\.\d)"
)

_STREET_SUFFIX = (
    r"Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|"
    r"Way|Place|Pl|Terrace|Ter|Circle|Cir|Parkway|Pkwy|Highway|Hwy|Trail|Trl"
)
_STREET_WORD = r"(?:[A-Z][a-zA-Z']+|\d{1,3}(?:st|nd|rd|th))"
ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+(?:(?:NE|NW|SE|SW|[NSEW])\.?\s+)?(?:" + _STREET_WORD + r"\s+){1,3}(?:" + _STREET_SUFFIX + r")\b\.?"
    r"(?:,?\s+(?:Apt|Apartment|Unit|Suite|Ste|#)\.?\s*[\w-]+)?"
    r"|\bP\.?\s?O\.?\s*Box\s+\d+\b"
)

# Labelled IDs of any length: "ID 4412", "student #882", "Student No. 1234"
LABELLED_ID_RE = re.compile(
    r"\b(?:student\s*(?:id|#|no\.?|number)|id\s*(?:#|no\.?|number)?|lunch\s*(?:#|number|pin)|"
    r"badge\s*(?:#|number)?)\s*[:#]?\s*(\d{3,})\b",
    re.IGNORECASE,
)
# Social Security style numbers: 123-45-6789.
SSN_RE = re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])")
# Bare runs of 7+ digits that are not part of a decimal, a comma-grouped
# number or a larger token. Dashed runs are left alone so school years
# ("2023-2024") and standard codes survive.
LONG_ID_RE = re.compile(r"(?<![\w.,])\d{7,}(?!\w|[.,]\d)")
# Letter-prefixed IDs with 6+ digits: "STU1234567", "S-445566". Standard
# codes ("MS-LS1-6", "SOL LS.4") have short digit runs and are left alone.
PREFIXED_ID_RE = re.compile(r"(?<![\w.-])[A-Za-z]{1,4}-?\d{6,}(?![\w-])")

# Placeholders this module produces. Later passes never rewrite inside them,
# and any already in the teacher's text are reserved so restore stays exact.
PLACEHOLDER_RE = re.compile(r"\[(?:EMAIL|ADDRESS|PHONE|ID|PRIVATE)-\d+\]|\bStudent [A-Z]{1,3}\b")


def _sub_outside_placeholders(pattern: re.Pattern[str], repl: Callable[[re.Match[str]], str], text: str) -> str:
    """Apply ``pattern.sub`` only to the text between existing placeholders."""
    out = []
    last = 0
    for m in PLACEHOLDER_RE.finditer(text):
        out.append(pattern.sub(repl, text[last : m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(pattern.sub(repl, text[last:]))
    return "".join(out)


@dataclass
class Redaction:
    """One value the guard removed. ``original`` never leaves this process."""

    category: str
    placeholder: str
    original: str
    restore_as: str | None = None  # what the reply gets back; defaults to original

    @property
    def reason(self) -> str:
        return CATEGORY_REASONS.get(self.category, "Private value")

    def to_public_dict(self) -> dict[str, str]:
        """Return a summary that is safe to show or store (no original text)."""
        return {"category": self.category, "placeholder": self.placeholder, "reason": self.reason}


@dataclass
class RedactionSession:
    """Placeholder mapping for one outbound request."""

    redactions: list[Redaction] = field(default_factory=list)
    unscanned_parts: int = 0
    _by_original: dict[tuple[str, str], str] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)
    _used_placeholders: set[str] = field(default_factory=set)

    def placeholder_for(
        self, category: str, original: str, key: str | None = None, restore_as: str | None = None
    ) -> str:
        """Return a stable placeholder for *original*, creating one if needed.

        *key* lets several surface forms ("Maria Lopez", "Maria") share one
        pseudonym; *restore_as* is what the reply gets back (the full name).
        """
        lookup = (category, (key or original).casefold())
        if lookup in self._by_original:
            placeholder = self._by_original[lookup]
        else:
            placeholder = self._next_placeholder(category)
            self._by_original[lookup] = placeholder
        self.redactions.append(Redaction(category, placeholder, original, restore_as))
        return placeholder

    def _next_placeholder(self, category: str) -> str:
        while True:
            n = self._counters.get(category, 0)
            self._counters[category] = n + 1
            if category == CATEGORY_ROSTER:
                candidate = f"Student {_letters(n)}"
            else:
                candidate = f"[{_PLACEHOLDER_PREFIX[category]}-{n + 1}]"
            if candidate not in self._used_placeholders:
                self._used_placeholders.add(candidate)
                return candidate

    def reserve(self, text: str) -> None:
        """Skip pseudonyms that already appear in the prompt, so restore is unambiguous."""
        for match in PLACEHOLDER_RE.finditer(text):
            self._used_placeholders.add(match.group(0))

    def restore(self, text: str, json_safe: bool = False) -> str:
        """Put the original values back into a model reply.

        Roster pseudonyms come back as the full name. With *json_safe*, each
        restored value is escaped so a JSON reply stays valid.
        """
        if not text or not self.redactions:
            return text
        mapping: dict[str, str] = {}
        for r in self.redactions:
            value = r.restore_as or r.original
            if json_safe:
                value = json.dumps(value)[1:-1]
            mapping.setdefault(r.placeholder, value)
        # Longest placeholder first so "Student AB" is not clobbered by "Student A".
        pattern = re.compile(
            "|".join(re.escape(p) + (r"\b" if p[-1].isalnum() else "") for p in sorted(mapping, key=len, reverse=True))
        )
        return pattern.sub(lambda m: mapping[m.group(0)], text)

    def summary(self) -> dict[str, Any]:
        """Glass-box summary for the prompt summary panel. Contains no originals."""
        counts: dict[str, int] = {}
        placeholders: dict[str, dict[str, str]] = {}
        for r in self.redactions:
            counts[r.category] = counts.get(r.category, 0) + 1
            placeholders.setdefault(r.placeholder, r.to_public_dict())
        return {
            "total": len(self.redactions),
            "by_category": counts,
            "placeholders": list(placeholders.values()),
            "unscanned_parts": self.unscanned_parts,
        }


def _letters(n: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA ..."""
    letters = string.ascii_uppercase
    out = ""
    n += 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = letters[rem] + out
    return out


class PrivacyGuard:
    """Deterministic redactor. Build one per request batch; it is cheap."""

    MIN_NAME_PART = 3

    def __init__(self, roster_names: Iterable[str] = (), never_send: Iterable[str] = ()):
        self.roster_names = sorted({n.strip() for n in roster_names if n and n.strip()}, key=len, reverse=True)
        self.never_send = sorted({t.strip() for t in never_send if t and t.strip()}, key=len, reverse=True)
        self._never_send_re = self._compile_terms(self.never_send, ignore_case=True)
        self._roster_re, self._roster_key = self._compile_roster(self.roster_names)

    # -- construction helpers -------------------------------------------------

    @staticmethod
    def _compile_terms(terms: list[str], ignore_case: bool) -> re.Pattern[str] | None:
        if not terms:
            return None
        flags = re.IGNORECASE if ignore_case else 0
        return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in terms) + r")(?!\w)", flags)

    def _compile_roster(self, names: list[str]) -> tuple[re.Pattern[str] | None, dict[str, str]]:
        """Match full names (any case, spaces or underscores) and name parts.

        A name part of 3+ letters is matched when capitalized ("Maria") or in
        capitals ("MARIA"); lowercase parts are left alone so ordinary words
        ("will", "grace") survive. A part that belongs to one student maps to
        that student's full name, so "Maria" and "Maria Lopez" share one
        pseudonym. A part shared by two students ("Maria" for Maria Lopez and
        Maria Chen) gets its own pseudonym, so neither student is named
        wrongly. The returned key maps a casefolded surface form to its full
        name, or to "" for a shared part.
        """
        if not names:
            return None, {}
        key: dict[str, str] = {}
        full_forms: list[str] = []
        part_forms: set[str] = set()
        part_owners: dict[str, set[str]] = {}
        for name in names:
            key[name.casefold()] = name
            full_forms.append(re.escape(name).replace(r"\ ", r"[\s_]+"))
            parts = re.split(r"[\s-]+", name)
            if len(parts) > 1:
                for part in parts:
                    clean = part.strip(".,'")
                    if len(clean) >= self.MIN_NAME_PART and clean[0].isupper():
                        part_owners.setdefault(clean.casefold(), set()).add(name)
                        part_forms.update({re.escape(clean), re.escape(clean.upper())})
        for part, owners in part_owners.items():
            if part not in key:  # a student's full name wins over someone's part
                key[part] = next(iter(owners)) if len(owners) == 1 else ""
        # Boundaries are letters and digits only, so "avery_quill" and
        # "Quill's" are still caught.
        pattern = (
            r"(?<![^\W_])(?:(?i:"
            + "|".join(full_forms)
            + r")"
            + (r"|(?:" + "|".join(sorted(part_forms, key=len, reverse=True)) + r")" if part_forms else "")
            + r")(?:'s)?(?![^\W_])"
        )
        return re.compile(pattern), key

    # -- public API -----------------------------------------------------------

    def redact_text(self, text: str, session: RedactionSession) -> str:
        """Redact one string, recording what was removed in *session*."""
        if not text:
            return text
        session.reserve(text)

        def simple(category: str) -> Callable[[re.Match[str]], str]:
            return lambda m: session.placeholder_for(category, m.group(0))

        # Order matters. Whole structures first (an email or address that
        # contains a roster name becomes one placeholder), then names, then
        # numbers. No pass rewrites inside an earlier pass's placeholder.
        passes: list[tuple[re.Pattern[str] | None, Callable[[re.Match[str]], str]]] = [
            (EMAIL_RE, simple(CATEGORY_EMAIL)),
            (self._never_send_re, simple(CATEGORY_NEVER_SEND)),
            (ADDRESS_RE, simple(CATEGORY_ADDRESS)),
            (self._roster_re, lambda m: self._roster_sub(m, session)),
            (PHONE_RE, simple(CATEGORY_PHONE)),
            (SSN_RE, simple(CATEGORY_ID)),
            (LABELLED_ID_RE, lambda m: self._labelled_id_sub(m, session)),
            (LONG_ID_RE, simple(CATEGORY_ID)),
            (PREFIXED_ID_RE, simple(CATEGORY_ID)),
        ]
        for pattern, repl in passes:
            if pattern is not None:
                text = _sub_outside_placeholders(pattern, repl, text)
        return text

    def _roster_sub(self, match: re.Match[str], session: RedactionSession) -> str:
        surface = match.group(0)
        possessive = ""
        if surface.endswith("'s"):
            surface, possessive = surface[:-2], "'s"
        normalized = re.sub(r"[\s_]+", " ", surface).casefold()
        full_name = self._roster_key.get(normalized)
        if full_name:
            # One student: share their pseudonym, and restore the full name.
            placeholder = session.placeholder_for(CATEGORY_ROSTER, surface, key=full_name, restore_as=full_name)
        else:
            # A part shared by several students: its own pseudonym, restored as written.
            placeholder = session.placeholder_for(CATEGORY_ROSTER, surface, key="part:" + normalized)
        return placeholder + possessive

    @staticmethod
    def _labelled_id_sub(match: re.Match[str], session: RedactionSession) -> str:
        number = match.group(1)
        start, end = match.span(1)
        whole = match.group(0)
        offset = match.start(0)
        placeholder = session.placeholder_for(CATEGORY_ID, number)
        return whole[: start - offset] + placeholder + whole[end - offset :]

    def redact_parts(self, prompt_parts: list[Any]) -> tuple[list[Any], RedactionSession]:
        """Redact every text part of a provider prompt.

        Non-text parts (images, uploaded-file handles) cannot be scanned and
        are counted in ``unscanned_parts`` so the summary says so plainly.
        """
        session = RedactionSession()
        # Reserve placeholders already present anywhere in the prompt before
        # assigning any, so a literal "Student B" in a later part is never reused.
        for part in prompt_parts:
            if isinstance(part, str):
                session.reserve(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                session.reserve(part["text"])
        out: list[Any] = []
        for part in prompt_parts:
            if isinstance(part, str):
                out.append(self.redact_text(part, session))
            elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                out.append({**part, "text": self.redact_text(part["text"], session)})
            else:
                session.unscanned_parts += 1
                out.append(part)
        return out, session


# --- Building a guard from stored terms ---------------------------------------


def build_guard(config: dict[str, Any] | None) -> PrivacyGuard:
    """Build the guard for *config*: patterns plus the teacher's stored terms."""
    from src.privacy_terms import load_private_terms

    roster, never = load_private_terms(config)
    return PrivacyGuard(roster_names=roster, never_send=never)


# --- Redaction log (glass box) -------------------------------------------------

_redaction_log: list[dict[str, Any]] = []
_redaction_lock = threading.Lock()


def record_redaction(provider_name: str, summary: dict[str, Any]) -> None:
    with _redaction_lock:
        _redaction_log.append({"provider": provider_name, **summary})


def get_redaction_log() -> list[dict[str, Any]]:
    with _redaction_lock:
        return list(_redaction_log)


def clear_redaction_log() -> None:
    with _redaction_lock:
        _redaction_log.clear()


def summarize_redactions(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-call summaries into one prompt-summary block."""
    by_category: dict[str, int] = {}
    placeholders: dict[str, dict[str, str]] = {}
    unscanned = 0
    calls = 0
    for e in entries:
        calls += 1
        unscanned += e.get("unscanned_parts", 0)
        for cat, n in e.get("by_category", {}).items():
            by_category[cat] = by_category.get(cat, 0) + n
        for p in e.get("placeholders", []):
            placeholders.setdefault(p["placeholder"], p)
    return {
        "guarded_calls": calls,
        "total": sum(by_category.values()),
        "by_category": by_category,
        "placeholders": list(placeholders.values()),
        "unscanned_parts": unscanned,
    }
