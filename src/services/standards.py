"""Standards services: deterministic lookup and search. No model is called."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from src import standards as _standards
from src.database import Standard
from src.services.context import RequestContext
from src.services.errors import invalid, not_found
from src.services.registry import READS, service
from src.services.schema import meta


@dataclass
class StandardOut:
    """One educational standard."""

    id: int
    code: str
    description: str
    subject: str | None = None
    grade_band: str | None = None
    strand: str | None = None
    standard_set: str = "sol"
    source: str | None = None
    full_text: str | None = None
    essential_knowledge: list[str] = field(default_factory=list)
    essential_understandings: list[str] = field(default_factory=list)
    essential_skills: list[str] = field(default_factory=list)


@dataclass
class StandardSearchRequest:
    """Search text and optional filters."""

    q: str = field(
        metadata=meta("Matched against code, description, full text and strand", min_length=1, max_length=200)
    )
    subject: str | None = field(default=None, metadata=meta(max_length=100))
    grade_band: str | None = field(default=None, metadata=meta(max_length=20))
    standard_set: str | None = field(default=None, metadata=meta("e.g. 'sol', 'ccss_ela', 'ngss'", max_length=40))
    limit: int = field(default=50, metadata=meta("Most results to return", minimum=1, maximum=200))


@dataclass
class StandardSearchResult:
    """Matching standards (full text left out; use lookup for one standard)."""

    results: list[StandardOut]
    total: int
    truncated: bool


@dataclass
class StandardLookupRequest:
    """A standard code, e.g. 'SOL 8.3'."""

    code: str = field(metadata=meta(min_length=1, max_length=100))


def _list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def standard_out(std: Standard, full: bool = False) -> StandardOut:
    out = StandardOut(
        id=std.id,
        code=std.code,
        description=std.description,
        subject=std.subject,
        grade_band=std.grade_band,
        strand=std.strand,
        standard_set=std.standard_set or "sol",
        source=std.source,
    )
    if full:
        out.full_text = std.full_text
        out.essential_knowledge = _list(std.essential_knowledge)
        out.essential_understandings = _list(std.essential_understandings)
        out.essential_skills = _list(std.essential_skills)
    return out


def _ensure_loaded(ctx: RequestContext) -> None:
    """Load the configured standard set on first use, as the web search did."""
    if _standards.standards_count(ctx.session) == 0:
        _standards.ensure_standard_set_loaded(ctx.session, ctx.config.get("standard_set", "sol"))


@service(READS, request=StandardSearchRequest, result=StandardSearchResult)
def search_standards(ctx: RequestContext, req: StandardSearchRequest) -> StandardSearchResult:
    """Search standards by code, description or text."""
    text = (req.q or "").strip()
    if not text:
        raise invalid("Search text is required.")
    _ensure_loaded(ctx)
    found = _standards.search_standards(
        ctx.session,
        text,
        subject=req.subject or None,
        grade_band=req.grade_band or None,
        standard_set=req.standard_set or None,
    )
    limit = max(1, min(req.limit, 200))
    return StandardSearchResult(
        results=[standard_out(s) for s in found[:limit]], total=len(found), truncated=len(found) > limit
    )


@service(READS, request=StandardLookupRequest, result=StandardOut)
def lookup_standard(ctx: RequestContext, req: StandardLookupRequest) -> StandardOut:
    """Look up one standard by its code, with its full text."""
    _ensure_loaded(ctx)
    std = _standards.get_standard_by_code(ctx.session, (req.code or "").strip())
    if std is None:
        raise not_found("Standard")
    return standard_out(std, full=True)
