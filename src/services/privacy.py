"""Privacy preview: what the guard would send for some text. No model is called."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.privacy_guard import build_guard
from src.privacy_terms import PrivateTermsUnavailableError
from src.services.context import RequestContext
from src.services.errors import ServiceError
from src.services.registry import READS, service
from src.services.schema import meta


@dataclass
class RedactionPreviewRequest:
    """Text to check."""

    text: str = field(metadata=meta("Text to check; it is not sent anywhere", max_length=5000))


@dataclass
class Placeholder:
    """One replaced value: its placeholder and why. Never the original."""

    placeholder: str
    category: str
    reason: str


@dataclass
class RedactionPreview:
    """The text as a model would see it, and a summary of what was replaced."""

    text: str
    total: int
    by_category: dict[str, int]
    placeholders: list[Placeholder]


@service(READS, request=RedactionPreviewRequest, result=RedactionPreview)
def preview_redaction(ctx: RequestContext, req: RedactionPreviewRequest) -> RedactionPreview:
    """Show what the privacy guard would send for a piece of text."""
    try:
        guard = build_guard(ctx.config)
    except PrivateTermsUnavailableError as exc:
        raise ServiceError("provider_error", exc.user_message, 503) from exc
    parts, redaction = guard.redact_parts([req.text or ""])
    summary = redaction.summary()
    return RedactionPreview(
        text=parts[0],
        total=summary["total"],
        by_category=dict(summary["by_category"]),
        placeholders=[Placeholder(p["placeholder"], p["category"], p["reason"]) for p in summary["placeholders"]],
    )
