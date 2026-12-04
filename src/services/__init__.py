"""QuizWeaver's service layer (ADR 0003).

One function per capability, shared by the web UI, the CLI, the REST API
(``/api/v1``, ADR 0006) and the MCP server. Every service:

* takes a ``RequestContext`` first (who, from where, which session/config);
* takes and returns dataclasses, never ORM objects or Flask requests;
* is marked ``reads`` or ``writes`` with ``@service`` and, if it calls a
  model, fixes the model task so no front end can loosen the data policy;
* raises only ``ServiceError`` (code, user_message, http_status);
* checks ownership: a teacher may only act on their own class sections.
"""

from src.services.context import RequestContext
from src.services.errors import ServiceError
from src.services.registry import READS, SERVICES, WRITES, ServiceInfo, service

__all__ = ["READS", "SERVICES", "WRITES", "RequestContext", "ServiceError", "service", "load_all"]


def load_all() -> dict[str, ServiceInfo]:
    """Import every service module so ``SERVICES`` is complete."""
    from src.services import analysis, classes, privacy, question_bank, quizzes, research, standards, tokens  # noqa: F401

    return SERVICES
