"""QuizWeaver's MCP server: a thin stdio adapter over the service layer (ADR 0007).

An MCP client (Claude Desktop, Claude Code, an IDE agent, ...) starts
``python main.py mcp`` and talks to it over stdin/stdout. Every tool is one
service from ``src/services/`` (ADR 0003):

* The tool list is ``EXPOSED_SERVICES``, a list of registry names. Every other
  registered service must be in ``EXCLUDED_SERVICES`` with a reason, so a new
  service is never exposed to an agent by accident (a test enforces this).
* Input and output schemas are generated from the services' request and result
  dataclasses with ``src.services.schema.json_schema``, the same generator the
  REST API's OpenAPI document uses (ADR 0006). Nothing is written by hand.
* ``reads`` services run at once. ``writes`` services return a preview unless
  the call includes ``confirm: true``, so an agent cannot generate content or
  spend model budget without an explicit second step.
* Identity is an API token (``QUIZWEAVER_MCP_TOKEN``) or a named local teacher
  (``--user``). Each call builds ``RequestContext(source="mcp")``; ownership,
  scopes, the privacy guard, the route policy and the budget are all enforced
  below this module, in the services and the gateway.
* A ``ServiceError`` becomes a tool error (``isError: true``) whose text is
  ``{"error": {"code", "message"}}``, the same body the REST API returns.

This module never calls a generator or ``get_provider``: it only calls
registered service functions (``tests/test_mcp_server.py`` checks this).
"""

from __future__ import annotations

import copy
import functools
import importlib
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _distribution_version
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.services import SERVICES, RequestContext, ServiceError, load_all
from src.services.registry import WRITES, Service, ServiceInfo

if TYPE_CHECKING:
    import mcp_types
    from mcp.server import Server, ServerRequestContext
    from sqlalchemy.orm import Session
from src.services.schema import from_dict, json_schema, to_jsonable

logger = logging.getLogger(__name__)

SERVER_NAME = "quizweaver"
_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
# The [project] table, up to the next table header. Python 3.10 has no
# tomllib, and this file's version line is plain, so a regex is enough.
_PROJECT_TABLE = re.compile(r"^\[project\][ \t]*\r?\n(.*?)(?=^\[|\Z)", re.MULTILINE | re.DOTALL)
_PROJECT_VERSION = re.compile(r"""^version\s*=\s*["']([^"']+)["']""", re.MULTILINE)


def _package_version() -> str:
    """Return QuizWeaver's release version, so MCP clients see what they talk to.

    Teachers run QuizWeaver from a source checkout, so the ``[project]``
    version in ``pyproject.toml`` comes first. Without one (an installed
    copy), the package metadata is used. ``0.0.0`` means neither was found.
    """
    try:
        text = _PYPROJECT.read_text(encoding="utf-8")
    except OSError:
        text = ""
    table = _PROJECT_TABLE.search(text)
    match = _PROJECT_VERSION.search(table.group(1)) if table else None
    if match:
        return match.group(1)
    try:
        return _distribution_version(SERVER_NAME)
    except PackageNotFoundError:
        return "0.0.0"


SERVER_VERSION = _package_version()
TOKEN_ENV = "QUIZWEAVER_MCP_TOKEN"

# Registry names (``module.function``) offered as MCP tools. Deny by default:
# a service is only reachable by an agent once it is listed here.
EXPOSED_SERVICES: tuple[str, ...] = (
    "tokens.whoami",
    "classes.list_classes",
    "classes.create_class",
    "quizzes.list_quizzes",
    "quizzes.get_quiz",
    "quizzes.generate_quiz",
    "quizzes.regenerate_question",
    "quizzes.export_quiz",
    "analysis.cognitive_distribution",
    "analysis.readability",
    "question_bank.search_question_bank",
    "standards.search_standards",
    "standards.lookup_standard",
    "privacy.preview_redaction",
)

# Registered services that are deliberately not tools, and why.
EXCLUDED_SERVICES: dict[str, str] = {
    "tokens.create_token": "An agent must not mint credentials; the service also refuses source 'mcp'.",
    "tokens.list_tokens": "Credential management stays in Settings > API tokens and the api-token command.",
    "tokens.revoke_token": "Credential management stays in Settings > API tokens and the api-token command.",
    "research.research_summary": (
        "Built from student performance data, and an assistant app may pass tool output to a cloud model; "
        "research exports stay in Settings, the CLI and the API."
    ),
    "research.export_research": (
        "Built from student performance data, and an assistant app may pass tool output to a cloud model; "
        "research exports stay in Settings, the CLI and the API."
    ),
}

# Exposed writes that change existing content in place, not just add to it. Marked
# destructiveHint so clients that ask before destructive tools ask here too.
OVERWRITES: dict[str, str] = {
    "quizzes.regenerate_question": "This replaces the question in place; its current text is not kept.",
}

SERVER_INSTRUCTIONS = (
    "QuizWeaver is a language-model-assisted teaching assistant. Tools marked read-only can be called "
    "freely. Tools that create or change something (create_class, generate_quiz, regenerate_question) "
    "first return a preview; show it to the teacher and call again with confirm: true only after they "
    "agree. Generated quizzes are drafts the teacher must review before students see them. Every model "
    "call goes through QuizWeaver's privacy guard and data-policy gateway."
)

CONFIRM_DESCRIPTION = (
    "Set to true to carry out this change. Without it the tool only returns a preview of what it would do; "
    "show the preview to the teacher and ask before confirming."
)


@dataclass
class WritePreview:
    """What a change would do. Nothing has been created or sent to a model yet."""

    tool: str
    summary: str
    arguments: dict[str, Any] = field(default_factory=dict)
    model_task: str | None = None
    model_route: str | None = None
    may_cost_money: bool | None = None
    message: str = ""


@dataclass(frozen=True)
class McpTool:
    """One MCP tool: a registered service and the schemas generated from it."""

    name: str
    service: Service[..., Any]

    @property
    def info(self) -> ServiceInfo:
        return self.service.service_info

    @property
    def is_write(self) -> bool:
        return self.info.access == WRITES

    @property
    def overwrites(self) -> str | None:
        return OVERWRITES.get(self.info.name)


def _resolve_service(registry_name: str) -> Service[..., Any]:
    module_name, _, fn_name = registry_name.partition(".")
    fn: Service[..., Any] | None = getattr(importlib.import_module(f"src.services.{module_name}"), fn_name, None)
    info = getattr(fn, "service_info", None)
    if fn is None or info is None or SERVICES.get(registry_name) is not info:
        raise RuntimeError(f"'{registry_name}' is not a registered service")
    return fn


@functools.lru_cache(maxsize=1)
def tools() -> tuple[McpTool, ...]:
    """The MCP tools, in ``EXPOSED_SERVICES`` order."""
    load_all()
    built = tuple(McpTool(name.partition(".")[2], _resolve_service(name)) for name in EXPOSED_SERVICES)
    names = [t.name for t in built]
    if len(set(names)) != len(names):
        raise RuntimeError("Two exposed services share a function name; MCP tool names must be unique")
    return built


def tools_by_name() -> dict[str, McpTool]:
    return {t.name: t for t in tools()}


# --- Schemas (generated) ----------------------------------------------------------


def input_schema(tool: McpTool) -> dict[str, Any]:
    """The tool's input schema: the request dataclass, plus ``confirm`` for writes."""
    cls = tool.info.request_type
    schema: dict[str, Any] = (
        json_schema(cls) if cls is not None else {"type": "object", "properties": {}, "additionalProperties": False}
    )
    if tool.is_write:
        schema = copy.deepcopy(schema)
        schema["properties"]["confirm"] = {"type": "boolean", "default": False, "description": CONFIRM_DESCRIPTION}
    return schema


def output_schema(tool: McpTool) -> dict[str, Any]:
    """The result dataclass; for writes, wrapped as ``{status, preview | result}``."""
    result_type = tool.info.result_type
    if result_type is None:
        raise RuntimeError(f"Service '{tool.info.name}' has no result type, so it cannot be an MCP tool")
    result = json_schema(result_type)
    if not tool.is_write:
        return result
    defs = result.pop("$defs", {})
    preview = json_schema(WritePreview)
    defs.update(preview.pop("$defs", {}))
    defs[WritePreview.__name__] = preview
    defs[result_type.__name__] = result
    return {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["preview", "done"],
                "description": "'preview': nothing happened yet, call again with confirm: true. 'done': carried out.",
            },
            "preview": {"$ref": f"#/$defs/{WritePreview.__name__}"},
            "result": {"$ref": f"#/$defs/{result_type.__name__}"},
        },
        "required": ["status"],
        "additionalProperties": False,
        "$defs": defs,
    }


def description(tool: McpTool) -> str:
    info = tool.info
    text = info.summary.rstrip(".") + "."
    if info.task:
        text += (
            f" Calls a language model (task '{info.task}'): QuizWeaver's privacy guard redacts the request, and the "
            "task's data policy and the teacher's monthly budget are enforced."
        )
    else:
        text += " Deterministic: no language model is called."
    if tool.is_write:
        text += " Returns a preview unless confirm is true."
    return text


def tool_definitions(include_writes: bool = True) -> list[mcp_types.Tool]:
    """``mcp_types.Tool`` objects for ``tools/list`` (writes left out for a read-only caller)."""
    import mcp_types as types

    defs: list[mcp_types.Tool] = []
    for tool in tools():
        if tool.is_write and not include_writes:
            continue
        info = tool.info
        defs.append(
            types.Tool(
                name=tool.name,
                title=info.summary.rstrip("."),
                description=description(tool),
                input_schema=input_schema(tool),
                output_schema=output_schema(tool),
                annotations=types.ToolAnnotations(
                    title=info.summary.rstrip("."),
                    read_only_hint=not tool.is_write,
                    destructive_hint=bool(tool.overwrites) if tool.is_write else None,
                    idempotent_hint=False if tool.is_write else None,
                    open_world_hint=info.task is not None,
                ),
                _meta={"quizweaver/access": info.access, "quizweaver/modelTask": info.task},
            )
        )
    return defs


# --- Identity -----------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """Who the MCP server acts as: an API token, or a local teacher account."""

    token: str | None = None
    username: str | None = None
    read_only: bool = False

    def __post_init__(self) -> None:
        if bool(self.token) == bool(self.username):
            raise ValueError(f"Give exactly one of an API token ({TOKEN_ENV}) or a local teacher (--user).")

    def resolve(self, session: Session) -> tuple[int, frozenset[str]]:
        """Return ``(teacher_id, scopes)``, checked on every call so a revoked token stops at once."""
        if self.token:
            from src.services.tokens import authenticate

            identity = authenticate(session, self.token)
            if identity is None:
                raise ServiceError(
                    "unauthorized", "The QuizWeaver API token is not valid. Create a new one in Settings > API tokens."
                )
            teacher_id, scopes = identity.user_id, identity.scopes
        else:
            from src.database import User

            user = session.query(User).filter_by(username=self.username).first()
            if user is None:
                raise ServiceError("unauthorized", f"No QuizWeaver teacher account named '{self.username}'.")
            teacher_id, scopes = user.id, frozenset({"read", "write"})
        if self.read_only:
            scopes = scopes & {"read"}
        return teacher_id, frozenset(scopes)


# --- Calling tools ------------------------------------------------------------------


def _error_payload(err: ServiceError) -> dict[str, Any]:
    return {"error": err.to_dict()}


def _route_note(config: dict[str, Any], arguments: dict[str, Any]) -> tuple[str | None, bool | None]:
    """The model route a write would use, for the preview. Best effort: the gateway decides for real."""
    from src.llm_provider import selected_route

    run_config = copy.deepcopy(config or {})
    provider = arguments.get("provider")
    if provider:
        run_config.setdefault("llm", {})["provider"] = provider
        run_config["llm"].pop("route", None)
    try:
        route = selected_route(run_config)
    except Exception:  # an unknown route is reported by the service, in plain language
        return None, None
    return route.name, not route.is_free


def _preview(tool: McpTool, ctx: RequestContext, request: object) -> WritePreview:
    from src.services.access import require_scope

    require_scope(ctx, "write")  # the same check the service makes; fail before the confirm round trip
    arguments = to_jsonable(request) if request is not None else {}
    route, paid = _route_note(ctx.config, arguments) if tool.info.task else (None, None)
    message = "Nothing has happened yet. Show this to the teacher, then call again with confirm: true to go ahead."
    if tool.overwrites:
        message += " " + tool.overwrites
    if paid:
        message += " This route is a paid model, so the call may cost money."
    return WritePreview(
        tool=tool.name,
        summary=tool.info.summary,
        arguments=arguments,
        model_task=tool.info.task,
        model_route=route,
        may_cost_money=paid,
        message=message,
    )


class QuizWeaverMcp:
    """Runs MCP tool calls against the database as one teacher."""

    def __init__(self, config: dict[str, Any], identity: Identity, session_factory: Callable[[], Any]) -> None:
        self.config = config
        self.identity = identity
        self.session_factory = session_factory

    def can_write(self) -> bool:
        """Whether this caller has the write scope now (decides which tools are listed)."""
        if self.identity.read_only:
            return False
        session = self.session_factory()
        try:
            return "write" in self.identity.resolve(session)[1]
        except ServiceError:
            return True  # list everything; each call then reports the identity problem
        finally:
            session.close()

    def call(self, name: str, arguments: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        """Run one tool. Returns ``(payload, is_error)``. Synchronous: run it in a worker thread."""
        tool = tools_by_name().get(name)
        if tool is None:
            return _error_payload(ServiceError("not_found", f"Unknown tool '{name}'.")), True
        args = dict(arguments or {})
        confirm = args.pop("confirm", False) if tool.is_write else False
        session = self.session_factory()
        try:
            if not isinstance(confirm, bool):
                raise ServiceError("invalid_request", "'confirm' must be true or false.")
            teacher_id, scopes = self.identity.resolve(session)
            ctx = RequestContext(
                teacher_id=teacher_id, session=session, config=self.config, source="mcp", scopes=scopes
            )
            cls = tool.info.request_type
            request: object | None
            if cls is None:
                if args:
                    raise ServiceError("invalid_request", f"'{name}' takes no arguments.")
                request = None
            else:
                try:
                    request = from_dict(cls, args)
                except (TypeError, ValueError):
                    raise ServiceError("invalid_request", f"The arguments for '{name}' are not valid.") from None
            if tool.is_write and not confirm:
                return {"status": "preview", "preview": to_jsonable(_preview(tool, ctx, request))}, False
            result = tool.service(ctx) if request is None else tool.service(ctx, request)
            data = to_jsonable(result)
            return ({"status": "done", "result": data} if tool.is_write else data), False
        except ServiceError as err:
            return _error_payload(err), True
        except Exception:
            logger.exception("MCP tool %s failed", name)
            session.rollback()
            return _error_payload(ServiceError("internal_error", "Something went wrong. See the server log.")), True
        finally:
            session.close()


def build_server(app: QuizWeaverMcp) -> Server[Any]:
    """The low-level ``mcp`` Server with QuizWeaver's tools."""
    import anyio
    import mcp_types as types
    from mcp.server import Server

    async def list_tools(
        ctx: ServerRequestContext[Any], params: mcp_types.PaginatedRequestParams | None
    ) -> mcp_types.ListToolsResult:
        include_writes = await anyio.to_thread.run_sync(app.can_write)
        return types.ListToolsResult(tools=tool_definitions(include_writes))

    async def call_tool(
        ctx: ServerRequestContext[Any], params: mcp_types.CallToolRequestParams
    ) -> mcp_types.CallToolResult:
        payload, is_error = await anyio.to_thread.run_sync(app.call, params.name, params.arguments)
        text = json.dumps(payload, ensure_ascii=False)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content=None if is_error else payload,
            is_error=is_error,
        )

    return Server(
        SERVER_NAME,
        version=SERVER_VERSION,
        title="QuizWeaver",
        instructions=SERVER_INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


# --- Entry point --------------------------------------------------------------------


def identity_from(args_user: str | None, read_only: bool = False, environ: Mapping[str, str] | None = None) -> Identity:
    environ = os.environ if environ is None else environ
    token = (environ.get(TOKEN_ENV) or "").strip() or None
    if token and args_user:
        raise ValueError(f"Use either {TOKEN_ENV} or --user, not both.")
    return Identity(token=token, username=(args_user or "").strip() or None, read_only=read_only)


def serve_stdio(config: dict[str, Any], identity: Identity) -> None:
    """Serve MCP over stdin/stdout until the client disconnects.

    stdout carries the protocol, so anything printed during start-up goes to
    stderr; once the transport is open the SDK diverts stray prints itself.
    """
    import contextlib
    import sys

    import anyio
    from mcp.server.stdio import stdio_server

    from src.database import get_engine, get_session, init_db
    from src.migrations import run_migrations

    with contextlib.redirect_stdout(sys.stderr):
        database_url = os.environ.get("DATABASE_URL")
        db_path = config.get("paths", {}).get("database_file", "quiz_warehouse.db")
        run_migrations(db_path, verbose=False)  # same start-up as the web app; skipped for PostgreSQL
        engine = get_engine(url=database_url) if database_url else get_engine(db_path)
        init_db(engine)
    server = build_server(QuizWeaverMcp(config, identity, lambda: get_session(engine)))

    async def run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    try:
        anyio.run(run)
    finally:
        engine.dispose()
