"""The ``@service`` marker: reads or writes, and the fixed model task (ADR 0003, rules 3 and 5)."""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Concatenate, Generic, ParamSpec, Protocol, TypeVar, cast

from src.model_gateway import TASK_POLICIES

if TYPE_CHECKING:
    from src.services.context import RequestContext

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

P = ParamSpec("P")
R = TypeVar("R")
R_co = TypeVar("R_co", covariant=True)


class Service(Protocol, Generic[P, R_co]):
    """A function marked with ``@service``: callable as before, plus ``service_info``."""

    service_info: ServiceInfo
    __name__: str

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R_co: ...


def service(
    access: str, *, task: str | None = None, request: type | None = None, result: type | None = None
) -> Callable[[Callable[Concatenate[RequestContext, P], R]], Service[Concatenate[RequestContext, P], R]]:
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

    def decorate(fn: Callable[Concatenate[RequestContext, P], R]) -> Service[Concatenate[RequestContext, P], R]:
        name = f"{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}"
        summary = (fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else name
        info = ServiceInfo(name, access, task, request, result, summary)
        SERVICES[name] = info

        @functools.wraps(fn)
        def wrapper(ctx: RequestContext, *args: P.args, **kwargs: P.kwargs) -> R:
            from src.services.access import require_scope

            require_scope(ctx, "write" if access == WRITES else "read")
            with ctx.bind_teacher():
                return fn(ctx, *args, **kwargs)

        marked = cast("Service[Concatenate[RequestContext, P], R]", wrapper)
        marked.service_info = info
        return marked

    return decorate
