"""The one error type services raise (ADR 0003, rule 4)."""

from __future__ import annotations

from src.llm_provider import BudgetExceededError, ProviderError, RoutePolicyError

# code -> suggested HTTP status
ERROR_STATUS = {
    "invalid_request": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "route_policy": 403,
    "not_found": 404,
    "budget_exceeded": 429,
    "generation_failed": 500,
    "internal_error": 500,
    "provider_error": 502,
}


class ServiceError(Exception):
    """A failure with a message safe to show a teacher.

    Blueprints flash ``user_message``, the CLI prints it, the REST API returns
    it as JSON with ``http_status``, and the MCP server returns it as a tool
    error. Internal details (paths, SQL, tracebacks) never go in the message;
    log them instead.
    """

    def __init__(self, code: str, user_message: str, http_status: int | None = None):
        if code not in ERROR_STATUS:
            raise ValueError(f"Unknown service error code '{code}'")
        super().__init__(user_message)
        self.code = code
        self.user_message = user_message
        self.http_status = http_status or ERROR_STATUS[code]

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.user_message}


def not_found(what: str = "Item") -> ServiceError:
    return ServiceError("not_found", f"{what} not found.")


def forbidden(message: str) -> ServiceError:
    return ServiceError("forbidden", message)


def invalid(message: str) -> ServiceError:
    return ServiceError("invalid_request", message)


def from_provider_error(exc: ProviderError) -> ServiceError:
    """Wrap a gateway or provider error, keeping its teacher-facing message."""
    if isinstance(exc, RoutePolicyError):
        code = "route_policy"
    elif isinstance(exc, BudgetExceededError):
        code = "budget_exceeded"
    else:
        code = "provider_error"
    err = ServiceError(code, exc.user_message)
    err.__cause__ = exc
    return err
