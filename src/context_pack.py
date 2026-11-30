"""Context packs: the classroom context a model receives, as pieces a teacher can see and edit.

A language model only knows what it is told. A *context pack* is the
classroom context for one class section, split into named pieces:

- grade and subject,
- the standards being targeted, with their actual text from the standards database,
- what the class has been taught (lesson log topics and assumed knowledge depth),
- class needs, described for the class as a whole (never per student),
- the teacher's own notes.

Each piece says why the model needs it and what it costs in tokens and money
on the route the class would use. The teacher can include or exclude pieces,
edit the text, see the assembled section exactly as it will be sent (after the
privacy guard), and save the pack to reuse for quizzes, retakes and lesson
plans. Design notes: ``docs/adr/0004-context-builder.md``.

A pack is a plain dataclass that round-trips through ``to_dict`` /
``from_dict``, so the same pack can be stored, sent to several models for
comparison, or exported.

Packs are stored and reused, so saving refuses text that holds roster names,
never-send terms, contact details, ID numbers, or per-student detail in the
class-needs piece. The privacy guard still runs on every request regardless.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from src.cost_tracking import estimate_cost, estimate_tokens
from src.database import Class, ContextPackRecord, NeverSendTerm, RosterEntry

SCHEMA_VERSION = 1

PIECE_GRADE = "grade"
PIECE_STANDARDS = "standards"
PIECE_TAUGHT = "taught"
PIECE_NEEDS = "class_needs"
PIECE_NOTES = "teacher_notes"

PIECE_ORDER = (PIECE_GRADE, PIECE_STANDARDS, PIECE_TAUGHT, PIECE_NEEDS, PIECE_NOTES)

PIECE_INFO: dict[str, dict[str, str]] = {
    PIECE_GRADE: {
        "label": "Grade and subject",
        "why": "Sets the vocabulary, reading level and difficulty the model aims for.",
    },
    PIECE_STANDARDS: {
        "label": "Standards",
        "why": "The standard's own wording tells the model what students must know and do; a code alone makes it guess.",
    },
    PIECE_TAUGHT: {
        "label": "What was taught",
        "why": "Keeps questions to material this class has covered, at the depth it was covered.",
    },
    PIECE_NEEDS: {
        "label": "Class needs (whole class)",
        "why": "Lets the model adjust language, scaffolds and format for the class as a group.",
    },
    PIECE_NOTES: {
        "label": "Teacher notes",
        "why": "Your priorities: misconceptions to probe, vocabulary to use, things to avoid.",
    },
}

PIECE_SOURCES = {
    PIECE_GRADE: "Class settings",
    PIECE_STANDARDS: "Standards database",
    PIECE_TAUGHT: "Lesson log and assumed knowledge",
    PIECE_NEEDS: "Written by the teacher (whole class only)",
    PIECE_NOTES: "Written by the teacher",
}

MAX_NAME_CHARS = 120
MAX_PIECE_CHARS = 6000
MAX_STANDARDS = 12
MAX_CODE_CHARS = 40
RECENT_LESSON_DAYS = 30
DEPTH_LABELS = {1: "introduced", 2: "reinforced", 3: "practiced", 4: "mastered", 5: "expert"}

# --- Per-student detail in the class-needs piece ------------------------------
# Deterministic, best-effort checks. They catch the usual ways a single student
# gets described; roster names are caught separately by the privacy guard's
# own matcher. Anything they miss is still redacted by the guard on send if it
# matches a roster name or a pattern.

_PER_STUDENT_RULES: list[tuple[re.Pattern, str]] = [
    (
        re.compile(
            # Up to two describing words in between: "one dyslexic student", "a new ELL learner".
            r"\b(?:a|an|one|1|this|that|the|my|another|single|certain)\s+(?:[\w-]+\s+){0,2}?"
            r"(?:student|kid|child|learner|pupil|boy|girl)\b(?!s)",
            re.IGNORECASE,
        ),
        "describes a single student",
    ),
    (re.compile(r"\b(?:named|called)\b", re.IGNORECASE), "names someone"),
    (
        re.compile(r"\b(?:he|she|him|his|her|hers|himself|herself)\b", re.IGNORECASE),
        "uses he/she pronouns, which point to one person",
    ),
    (re.compile(r"\b[Ss]tudent\s+(?:#?\d+|[A-Z]{1,2})\b"), "labels an individual student"),
]

# What a guard category means, as a noun for "remove ... before saving".
_FOUND_NOUNS = {
    "roster_name": "student names from a class roster",
    "email": "email addresses",
    "address": "street addresses",
    "phone": "phone numbers",
    "id_number": "ID numbers",
    "never_send": "terms on your never-send list",
}

AGGREGATE_HINT = (
    'Describe the class as a group, e.g. "About a third are English learners" or "Several students use read-aloud".'
)


class ContextPackError(ValueError):
    """A pack could not be saved or used. ``problems`` are teacher-facing sentences."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# --- The pack ------------------------------------------------------------------


@dataclass
class ContextPiece:
    """One named piece of classroom context."""

    kind: str
    text: str = ""
    included: bool = True
    source: str = ""

    def __post_init__(self):
        if self.kind not in PIECE_INFO:
            raise ContextPackError([f"Unknown context piece '{self.kind}'."])
        if not self.source:
            self.source = PIECE_SOURCES[self.kind]

    @property
    def label(self) -> str:
        return PIECE_INFO[self.kind]["label"]

    @property
    def why(self) -> str:
        return PIECE_INFO[self.kind]["why"]

    @property
    def is_sent(self) -> bool:
        """True when this piece will appear in the prompt."""
        return self.included and bool(self.text.strip())

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "text": self.text, "included": self.included, "source": self.source}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContextPiece:
        return cls(
            kind=str(data.get("kind", "")),
            text=str(data.get("text") or ""),
            included=bool(data.get("included", True)),
            source=str(data.get("source") or ""),
        )


@dataclass
class ContextPack:
    """The classroom context for one class section, as reviewable pieces.

    Serializable with ``to_dict``/``from_dict``; holds no database objects.
    """

    name: str
    class_id: int | None = None
    pieces: list[ContextPiece] = field(default_factory=list)
    standard_codes: list[str] = field(default_factory=list)
    id: int | None = None
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self):
        # Always hold exactly one piece of each kind, in display order.
        by_kind = {p.kind: p for p in self.pieces}
        self.pieces = [by_kind.get(kind) or ContextPiece(kind=kind) for kind in PIECE_ORDER]

    def piece(self, kind: str) -> ContextPiece:
        for p in self.pieces:
            if p.kind == kind:
                return p
        raise KeyError(kind)

    def sent_pieces(self) -> list[ContextPiece]:
        return [p for p in self.pieces if p.is_sent]

    def render(self) -> str:
        """The prompt section exactly as it is handed to the model (before the privacy guard)."""
        sent = self.sent_pieces()
        if not sent:
            return ""
        lines = ["**Class Context Pack** (chosen and reviewed by the teacher; use it as background for this class):"]
        for p in sent:
            lines.append("")
            lines.append(f"**{p.label}:**")
            lines.append(p.text.strip())
        return "\n".join(lines)

    def summary(self) -> dict[str, Any]:
        """Glass Box summary: which pieces were used. Holds labels and sizes, not text."""
        return {
            "id": self.id,
            "name": self.name,
            "used": [{"kind": p.kind, "label": p.label, "tokens": estimate_tokens(p.text)} for p in self.sent_pieces()],
            "excluded": [p.label for p in self.pieces if not p.is_sent],
            "standards": list(self.standard_codes),
            "total_tokens": estimate_tokens(self.render()),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "class_id": self.class_id,
            "name": self.name,
            "standard_codes": list(self.standard_codes),
            "pieces": [p.to_dict() for p in self.pieces],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContextPack:
        return cls(
            name=str(data.get("name") or ""),
            class_id=data.get("class_id"),
            # Unknown kinds (from a newer schema) are skipped so one stored pack never breaks a list.
            pieces=[ContextPiece.from_dict(p) for p in data.get("pieces") or [] if p.get("kind") in PIECE_INFO],
            standard_codes=[str(c) for c in data.get("standard_codes") or []],
            id=data.get("id"),
            schema_version=int(data.get("schema_version") or SCHEMA_VERSION),
        )


# --- Drafting a pack from what QuizWeaver already knows ------------------------


def parse_codes(raw: str | list[str] | None) -> list[str]:
    """Split a comma- or newline-separated list of standard codes, keeping order."""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else re.split(r"[,\n]", raw)
    seen: list[str] = []
    for item in items:
        code = str(item).strip()[:MAX_CODE_CHARS]
        if code and code not in seen:
            seen.append(code)
    return seen[:MAX_STANDARDS]


def _class_standard_codes(class_obj: Class) -> list[str]:
    value = class_obj.standards
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            value = [value]
    return parse_codes(value if isinstance(value, list) else [])


def describe_grade(class_obj: Class) -> str:
    lines = []
    if class_obj.grade_level:
        lines.append(f"Grade: {class_obj.grade_level}")
    if class_obj.subject:
        lines.append(f"Subject: {class_obj.subject}")
    return "\n".join(lines)


def describe_standards(session: Session, codes: list[str]) -> str:
    """The text of each standard, read from the standards database."""
    from src.standards import get_standard_by_code

    blocks = []
    for code in codes:
        std = get_standard_by_code(session, code)
        if std is None:
            blocks.append(f"{code} (not in the standards database; only the code is known)")
            continue
        block = f"{std.code}: {std.description.strip()}"
        full = (std.full_text or "").strip()
        if full and full != std.description.strip():
            block += f"\n{full}"
        knowledge = (std.essential_knowledge or "").strip()
        if knowledge:
            block += f"\nEssential knowledge: {knowledge}"
        blocks.append(block)
    return "\n\n".join(blocks)


def describe_taught(session: Session, class_id: int, days: int = RECENT_LESSON_DAYS) -> str:
    """Recent lesson topics and assumed knowledge depth.

    Lesson *notes* are left out on purpose: they are free-text observations
    that can mention individual students.
    """
    from src.lesson_tracker import get_assumed_knowledge, get_recent_lessons

    lines = []
    recent = get_recent_lessons(session, class_id, days=days)
    if recent:
        lines.append(f"Lessons in the last {days} days:")
        for log in recent[:15]:
            topics = log.topics or []
            if isinstance(topics, str):
                try:
                    topics = json.loads(topics)
                except (json.JSONDecodeError, ValueError):
                    topics = [topics]
            if not isinstance(topics, list):
                topics = []
            topics = [str(t) for t in topics]
            lines.append(f"- {log.date}: {', '.join(topics) if topics else 'general'}")
    knowledge = get_assumed_knowledge(session, class_id)
    if knowledge:
        if lines:
            lines.append("")
        lines.append("Assumed knowledge (depth 1-5):")
        for topic, data in knowledge.items():
            depth = data.get("depth", 1) if isinstance(data, dict) else 1
            lines.append(f"- {topic}: {depth} ({DEPTH_LABELS.get(depth, 'unknown')})")
    return "\n".join(lines)


def draft_pack(
    session: Session,
    class_id: int,
    standard_codes: list[str] | None = None,
    name: str | None = None,
) -> ContextPack:
    """Build a pack for *class_id* from class settings, standards and lesson tracking.

    Class needs and teacher notes start empty: only the teacher can write them.
    """
    class_obj = session.query(Class).filter_by(id=class_id).first()
    if class_obj is None:
        raise ContextPackError(["Class not found."])
    codes = parse_codes(standard_codes) if standard_codes is not None else _class_standard_codes(class_obj)
    return ContextPack(
        name=name or f"{class_obj.name} context",
        class_id=class_id,
        standard_codes=codes,
        pieces=[
            ContextPiece(PIECE_GRADE, describe_grade(class_obj)),
            ContextPiece(PIECE_STANDARDS, describe_standards(session, codes)),
            ContextPiece(PIECE_TAUGHT, describe_taught(session, class_id)),
            ContextPiece(PIECE_NEEDS, ""),
            ContextPiece(PIECE_NOTES, ""),
        ],
    )


# --- Token and cost meter -------------------------------------------------------


def meter_route(config: dict | None):
    """The route a request from this config would use, or None if it cannot be resolved."""
    from src.llm_provider import selected_route

    try:
        return selected_route(config or {})
    except Exception:
        return None


def _input_cost(route, tokens: int) -> float:
    if route is None or route.is_free or tokens <= 0:
        return 0.0
    return estimate_cost(route.model.split("/", 1)[-1], tokens, 0)


def meter(pack: ContextPack, config: dict | None) -> dict[str, Any]:
    """Tokens and input cost per piece and in total, for the class's selected route.

    Tokens use ``estimate_tokens`` (about four characters per token). Cost is
    the input price of one request on the selected route; Mock and local
    routes cost $0. Quiz generation sends the context to the generator and
    the critic, so a quiz usually pays for it two or more times.
    """
    route = meter_route(config)
    rows = []
    for p in pack.pieces:
        tokens = estimate_tokens(p.text)
        rows.append(
            {
                "kind": p.kind,
                "label": p.label,
                "why": p.why,
                "tokens": tokens,
                "cost": _input_cost(route, tokens) if p.is_sent else 0.0,
                "included": p.included,
                "sent": p.is_sent,
            }
        )
    total_tokens = estimate_tokens(pack.render())
    return {
        "pieces": rows,
        "total_tokens": total_tokens,
        "total_cost": _input_cost(route, total_tokens),
        "route": None
        if route is None
        else {
            "name": route.name,
            "label": route.label or route.name,
            "model": route.model,
            "policy": route.policy,
            "free": route.is_free,
        },
    }


# --- Privacy checks ---------------------------------------------------------------


def _stored_terms(session: Session) -> tuple[list[str], list[str]]:
    roster = [row[0] for row in session.query(RosterEntry.display_name).all()]
    never = [row[0] for row in session.query(NeverSendTerm.term).all()]
    return roster, never


def check_pack(pack: ContextPack, session: Session) -> list[str]:
    """Return teacher-facing problems that stop *pack* from being saved; empty if fine.

    Problems never quote the private value they found, only its category.
    """
    from src.privacy_guard import PrivacyGuard, RedactionSession

    problems = []
    name = pack.name.strip()
    if not name:
        problems.append("Give the pack a name.")
    elif len(name) > MAX_NAME_CHARS:
        problems.append(f"Keep the pack name under {MAX_NAME_CHARS} characters.")

    roster, never = _stored_terms(session)
    guard = PrivacyGuard(roster_names=roster, never_send=never)
    found = RedactionSession()
    guard.redact_text(name, found)
    if found.redactions:
        problems.append("Pack name: use a name without student names, contact details or ID numbers.")
    # Codes are sent too (as quiz targets), so they get the same check.
    found = RedactionSession()
    guard.redact_text("\n".join(pack.standard_codes), found)
    if found.redactions:
        problems.append("Standard codes: use codes only, without names, contact details or ID numbers.")
    for p in pack.pieces:
        if len(p.text) > MAX_PIECE_CHARS:
            problems.append(f"{p.label}: keep this under {MAX_PIECE_CHARS:,} characters.")
        found = RedactionSession()
        guard.redact_text(p.text, found)
        if found.redactions:
            reasons = sorted({_FOUND_NOUNS.get(r.category, "sensitive values") for r in found.redactions})
            problems.append(
                f"{p.label}: remove {', '.join(reasons)} before saving. Packs are stored and reused, "
                "so they must not hold names, contact details or ID numbers."
            )
    needs = pack.piece(PIECE_NEEDS).text
    for pattern, reason in _PER_STUDENT_RULES:
        if pattern.search(needs):
            problems.append(f"Class needs: this text {reason}. {AGGREGATE_HINT}")
    return problems


def preview(pack: ContextPack, config: dict | None) -> dict[str, Any]:
    """What the model would actually receive for this pack, after the privacy guard."""
    from src.privacy_guard import build_guard

    text = pack.render()
    guard = build_guard(config)
    parts, found = guard.redact_parts([text])
    return {"original": text, "sent": parts[0], "redactions": found.summary()}


# --- Storage ------------------------------------------------------------------------


def _to_pack(record: ContextPackRecord) -> ContextPack:
    data = json.loads(record.data or "{}")
    data["id"] = record.id
    data["class_id"] = record.class_id
    data["name"] = record.name
    return ContextPack.from_dict(data)


def list_packs(session: Session, class_id: int) -> list[ContextPack]:
    records = (
        session.query(ContextPackRecord)
        .filter_by(class_id=class_id)
        .order_by(ContextPackRecord.updated_at.desc(), ContextPackRecord.id.desc())
        .all()
    )
    return [_to_pack(r) for r in records]


def get_pack(session: Session, pack_id: int, class_id: int) -> ContextPack | None:
    """Load a saved pack, only if it belongs to *class_id* (class sections never share packs)."""
    record = session.query(ContextPackRecord).filter_by(id=pack_id, class_id=class_id).first()
    return _to_pack(record) if record else None


def save_pack(session: Session, pack: ContextPack) -> ContextPack:
    """Validate and store *pack* (insert, or update when ``pack.id`` is set).

    Raises:
        ContextPackError: the pack holds private or per-student detail, or is invalid.
    """
    if pack.class_id is None or session.query(Class).filter_by(id=pack.class_id).first() is None:
        raise ContextPackError(["Class not found."])
    problems = check_pack(pack, session)
    name = pack.name.strip()
    clash = session.query(ContextPackRecord).filter_by(class_id=pack.class_id, name=name)
    if pack.id is not None:
        clash = clash.filter(ContextPackRecord.id != pack.id)
    if name and clash.first() is not None:
        problems.append("This class already has a pack with that name.")
    if problems:
        raise ContextPackError(problems)

    if pack.id is not None:
        record = session.query(ContextPackRecord).filter_by(id=pack.id, class_id=pack.class_id).first()
        if record is None:
            raise ContextPackError(["Context pack not found for this class."])
    else:
        record = ContextPackRecord(class_id=pack.class_id)
        session.add(record)
    data = pack.to_dict()
    data.pop("id", None)
    record.name = name
    record.data = json.dumps(data)
    record.updated_at = datetime.utcnow()
    session.commit()
    return _to_pack(record)


def delete_pack(session: Session, pack_id: int, class_id: int) -> bool:
    record = session.query(ContextPackRecord).filter_by(id=pack_id, class_id=class_id).first()
    if record is None:
        return False
    session.delete(record)
    session.commit()
    return True


def pack_from_form(form, class_id: int, pack_id: int | None = None) -> ContextPack:
    """Build a pack from editor fields: ``name``, ``standard_codes``, ``text_<kind>``, ``include_<kind>``."""
    return ContextPack(
        name=(form.get("name") or "").strip(),
        class_id=class_id,
        id=pack_id,
        standard_codes=parse_codes(form.get("standard_codes") or ""),
        pieces=[
            ContextPiece(
                kind, (form.get(f"text_{kind}") or "").replace("\r\n", "\n"), bool(form.get(f"include_{kind}"))
            )
            for kind in PIECE_ORDER
        ],
    )
