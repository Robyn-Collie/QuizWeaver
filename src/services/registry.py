"""The ``@service`` marker: reads or writes, and the fixed model task (ADR 0003, rules 3 and 5)."""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass

from src.model_gateway import TASK_POLICIES

READS = "reads"
WRITES = "writes"


@dataclass(frozen=True)
class ServiceInfo:
    name: str
    access: str  # READS or WRITES
    task: str | None  # model task this service always uses, or None if it calls no model
    request_type: type | None
    result_type: type | None
    summary: str


SERVICES: dict[str, ServiceInfo] = {}


def service(access: str, *, task: str | None = None, request=None, result=None):
    """Mark a service function.

    ``access`` is READS or WRITES: the MCP server asks for confirmation before
    a ``writes`` call, and API tokens need the ``write`` scope for one.
    ``task`` is the model task the service passes to ``get_provider``; it is
    fixed here so no front end can choose a looser data policy. The task must
    exist in ``TASK_POLICIES``.
    """
    if access not in (READS, WRITES):
        raise ValueError(f"access must be '{READS}' or '{WRITES}'")
    if task is not None and task not in TASK_POLICIES:
        raise ValueError(f"Unknown model task '{task}'; add it to TASK_POLICIES first")

    def decorate(fn: Callable) -> Callable:
        name = f"{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}"
        summary = (fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else name
        info = ServiceInfo(name, access, task, request, result, summary)
        SERVICES[name] = info

        @functools.wraps(fn)
        def wrapper(ctx, *args, **kwargs):
            from src.services.access import require_scope

            require_scope(ctx, "write" if access == WRITES else "read")
            with ctx.bind_teacher():
                return fn(ctx, *args, **kwargs)

        wrapper.service_info = info
        return wrapper

    return decorate
