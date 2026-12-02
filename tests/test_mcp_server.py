"""Tests for the MCP server (ADR 0007): generated schemas, confirmation, identity, ownership, errors, policy.

Tool calls go through the official SDK's in-process client (``mcp.Client`` with
a ``Server`` instance), so they exercise the real protocol handling. One test
also runs the server over real stdio in a subprocess.
"""

import ast
import dataclasses
import json
import os
import sys
import typing

import anyio
import pytest
from mcp import Client

from src import mcp_server
from src.database import Class, Question, Quiz, User, get_engine, get_session, init_db
from src.mcp_server import (
    EXCLUDED_SERVICES,
    EXPOSED_SERVICES,
    Identity,
    QuizWeaverMcp,
    build_server,
    identity_from,
    input_schema,
    output_schema,
    tools,
)
from src.migrations import run_migrations
from src.services import SERVICES, RequestContext, load_all
from src.services import tokens as token_services
from src.services.registry import READS, WRITES
from src.services.schema import json_schema

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --- Fixtures -----------------------------------------------------------------------


@pytest.fixture
def world(db_path):
    """Two teachers, a class and a quiz each, read and write tokens for Alice."""
    run_migrations(db_path, verbose=False)
    engine = get_engine(db_path)
    init_db(engine)
    session = get_session(engine)
    alice = User(username="alice", password_hash="x")
    bob = User(username="bob", password_hash="x")
    session.add_all([alice, bob])
    session.commit()
    a_class = Class(name="Alice P1", grade_level="8th Grade", standards="[]", config="{}", owner_id=alice.id)
    b_class = Class(name="Bob P2", grade_level="7th Grade", standards="[]", config="{}", owner_id=bob.id)
    session.add_all([a_class, b_class])
    session.commit()
    a_quiz = Quiz(title="Alice quiz", class_id=a_class.id, status="generated", style_profile="{}")
    b_quiz = Quiz(title="Bob quiz", class_id=b_class.id, status="generated", style_profile="{}")
    session.add_all([a_quiz, b_quiz])
    session.commit()
    session.add(Question(quiz_id=a_quiz.id, question_type="mc", text="Q?", points=1, data={"type": "mc"}))
    session.commit()
    web = RequestContext(teacher_id=alice.id, session=session, config={}, source="web")
    ids = dict(
        alice=alice.id,
        bob=bob.id,
        a_class=a_class.id,
        b_class=b_class.id,
        a_quiz=a_quiz.id,
        b_quiz=b_quiz.id,
        read=token_services.create_token(web, token_services.CreateTokenRequest(name="r", scope="read")).token,
        write=token_services.create_token(web, token_services.CreateTokenRequest(name="w", scope="write")).token,
    )
    session.close()
    config = {"llm": {"provider": "mock"}, "paths": {"database_file": db_path}}
    yield engine, config, ids
    engine.dispose()


def make_server(world, **identity):
    engine, config, _ = world
    identity = identity or {"username": "alice"}
    return build_server(QuizWeaverMcp(config, Identity(**identity), lambda: get_session(engine)))


def call(server, name, arguments=None):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments or {})

    return anyio.run(run)


def list_tools(server):
    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return anyio.run(run)


def error_of(result):
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def count(world, model):
    engine = world[0]
    session = get_session(engine)
    try:
        return session.query(model).count()
    finally:
        session.close()


# --- Schemas come from the registry -------------------------------------------------


class TestSchemas:
    def test_every_registered_service_is_exposed_or_excluded(self):
        registered = set(load_all())
        exposed, excluded = set(EXPOSED_SERVICES), set(EXCLUDED_SERVICES)
        assert not exposed & excluded
        assert registered == exposed | excluded, (
            f"A service is neither exposed to MCP nor excluded with a reason: {sorted(registered - exposed - excluded)}"
        )
        assert all(reason.strip() for reason in EXCLUDED_SERVICES.values())

    def test_tools_are_the_registered_service_functions(self):
        for tool in tools():
            info = tool.service.service_info
            assert SERVICES[info.name] is info
            assert tool.name == info.name.split(".", 1)[1]

    def test_listed_tools_match_registry_schemas(self, world):
        listed = {t.name: t for t in list_tools(make_server(world))}
        assert set(listed) == {t.name for t in tools()}
        for tool in tools():
            info = tool.info
            t = listed[tool.name]
            expected_in = (
                json_schema(info.request_type)
                if info.request_type
                else {"type": "object", "properties": {}, "additionalProperties": False}
            )
            got_in = json.loads(json.dumps(t.input_schema))
            if info.access == WRITES:
                assert got_in["properties"].pop("confirm")["type"] == "boolean"
            assert got_in == expected_in, tool.name
            got_out = json.loads(json.dumps(t.output_schema))
            result_schema = json_schema(info.result_type)
            if info.access == READS:
                assert got_out == result_schema, tool.name
            else:
                assert got_out["properties"]["result"] == {"$ref": f"#/$defs/{info.result_type.__name__}"}
                body = dict(result_schema)
                body.pop("$defs", None)
                assert got_out["$defs"][info.result_type.__name__] == body
            assert t.annotations.read_only_hint is (info.access == READS)
            assert t.meta["quizweaver/access"] == info.access
            assert t.meta.get("quizweaver/modelTask") == info.task

    def test_schema_changes_follow_the_dataclass(self, monkeypatch):
        """Schemas are computed from the dataclasses, so a new field shows up with no other edit."""
        from src.services import analysis

        @dataclasses.dataclass
        class Wider(analysis.ReadabilityRequest):
            audience: str = dataclasses.field(default="", metadata={"description": "new field"})

        tool = next(t for t in tools() if t.name == "readability")
        info = dataclasses.replace(tool.info, request_type=Wider)
        monkeypatch.setattr(tool.service, "service_info", info)
        assert "audience" in input_schema(tool)["properties"]

    def test_output_schemas_are_objects(self):
        for tool in tools():
            assert output_schema(tool)["type"] == "object"
            assert input_schema(tool)["type"] == "object"


# --- Reads and writes ---------------------------------------------------------------


class TestConfirmation:
    def test_reads_run_without_confirmation(self, world):
        result = call(make_server(world), "list_classes")
        assert not result.is_error
        names = [c["name"] for c in result.structured_content["items"]]
        assert "Alice P1" in names
        assert "Bob P2" not in names

    def test_write_without_confirm_returns_preview_and_changes_nothing(self, world):
        before = count(world, Class)
        result = call(make_server(world), "create_class", {"name": "Period 4"})
        assert not result.is_error
        assert result.structured_content["status"] == "preview"
        preview = result.structured_content["preview"]
        assert preview["arguments"]["name"] == "Period 4"
        assert "confirm: true" in preview["message"]
        assert count(world, Class) == before

    def test_confirm_false_is_a_preview(self, world):
        result = call(make_server(world), "create_class", {"name": "Period 4", "confirm": False})
        assert result.structured_content["status"] == "preview"

    def test_write_with_confirm_runs_and_is_owned_by_the_teacher(self, world):
        result = call(make_server(world), "create_class", {"name": "Period 4", "confirm": True})
        assert not result.is_error
        assert result.structured_content["status"] == "done"
        assert result.structured_content["result"]["owned"] is True

    def test_model_write_preview_names_task_and_route_without_calling_a_model(self, world, fake_litellm):
        _, _, ids = world
        before = count(world, Quiz)
        result = call(make_server(world), "generate_quiz", {"class_id": ids["a_class"], "num_questions": 2})
        preview = result.structured_content["preview"]
        assert preview["model_task"] == "quiz_generation"
        assert preview["model_route"] == "mock"
        assert preview["may_cost_money"] is False
        assert count(world, Quiz) == before
        assert fake_litellm.calls == []

    def test_generate_quiz_with_confirm_creates_a_draft(self, world):
        _, _, ids = world
        result = call(
            make_server(world), "generate_quiz", {"class_id": ids["a_class"], "num_questions": 2, "confirm": True}
        )
        assert not result.is_error, result.content[0].text
        assert result.structured_content["result"]["class_id"] == ids["a_class"]
        assert result.structured_content["result"]["status"] in ("needs_review", "generated")

    def test_confirm_must_be_boolean(self, world):
        result = call(make_server(world), "create_class", {"name": "P5", "confirm": "yes"})
        assert error_of(result)["code"] == "invalid_request"

    def test_reads_refuse_confirm_field(self, world):
        result = call(make_server(world), "list_quizzes", {"confirm": True})
        assert error_of(result)["code"] == "invalid_request"

    def test_preview_validates_arguments(self, world):
        result = call(make_server(world), "generate_quiz", {"class_id": 1, "num_questions": 0})
        assert error_of(result)["code"] == "invalid_request"


# --- Identity, ownership and scopes -------------------------------------------------


class TestIdentityAndOwnership:
    def test_whoami_reports_source_mcp(self, world):
        result = call(make_server(world), "whoami")
        assert result.structured_content["username"] == "alice"
        assert result.structured_content["source"] == "mcp"

    def test_other_teachers_quiz_is_not_found(self, world):
        _, _, ids = world
        result = call(make_server(world), "get_quiz", {"quiz_id": ids["b_quiz"]})
        assert error_of(result) == {"code": "not_found", "message": "Quiz not found."}

    def test_other_teachers_quiz_is_not_listed(self, world):
        result = call(make_server(world), "list_quizzes")
        assert [q["title"] for q in result.structured_content["items"]] == ["Alice quiz"]

    def test_confirmed_write_on_other_teachers_class_is_refused(self, world):
        _, _, ids = world
        before = count(world, Quiz)
        result = call(
            make_server(world), "generate_quiz", {"class_id": ids["b_class"], "num_questions": 2, "confirm": True}
        )
        assert error_of(result)["code"] == "not_found"
        assert count(world, Quiz) == before

    def test_token_identity(self, world):
        _, _, ids = world
        result = call(make_server(world, token=ids["write"]), "whoami")
        assert result.structured_content["user_id"] == ids["alice"]
        assert result.structured_content["scopes"] == ["read", "write"]

    def test_read_token_cannot_write_even_a_preview(self, world):
        _, _, ids = world
        result = call(make_server(world, token=ids["read"]), "create_class", {"name": "P6"})
        assert error_of(result)["code"] == "forbidden"

    def test_read_only_flag_drops_write_scope(self, world):
        result = call(make_server(world, username="alice", read_only=True), "create_class", {"name": "P6"})
        assert error_of(result)["code"] == "forbidden"

    def test_revoked_token_stops_at_once(self, world):
        engine, _, ids = world
        server = make_server(world, token=ids["write"])
        assert not call(server, "whoami").is_error
        session = get_session(engine)
        ctx = RequestContext(teacher_id=ids["alice"], session=session, config={}, source="web")
        for t in token_services.list_tokens(ctx).items:
            token_services.revoke_token(ctx, token_services.RevokeTokenRequest(token_id=t.id))
        session.close()
        assert error_of(call(server, "whoami"))["code"] == "unauthorized"

    def test_unknown_user_is_unauthorized(self, world):
        assert error_of(call(make_server(world, username="nobody"), "whoami"))["code"] == "unauthorized"

    def test_identity_needs_exactly_one_source(self, monkeypatch):
        with pytest.raises(ValueError):
            Identity()
        with pytest.raises(ValueError):
            Identity(token="qw_x", username="alice")
        assert identity_from("alice", environ={}).username == "alice"
        assert identity_from(None, environ={mcp_server.TOKEN_ENV: " qw_abc "}).token == "qw_abc"
        with pytest.raises(ValueError):
            identity_from("alice", environ={mcp_server.TOKEN_ENV: "qw_abc"})

    def test_mcp_cannot_mint_tokens(self, world):
        result = call(make_server(world), "create_token", {"name": "x", "confirm": True})
        assert error_of(result)["code"] == "not_found"  # not a tool at all


# --- Error mapping ------------------------------------------------------------------


class TestErrors:
    def test_service_error_becomes_tool_error(self, world):
        result = call(make_server(world), "get_quiz", {"quiz_id": 99999})
        assert result.structured_content is None
        assert error_of(result) == {"code": "not_found", "message": "Quiz not found."}

    def test_unknown_field_is_invalid_request(self, world):
        result = call(make_server(world), "readability", {"text": "Hi.", "colour": "red"})
        err = error_of(result)
        assert err["code"] == "invalid_request"
        assert "colour" in err["message"]

    def test_missing_required_field(self, world):
        assert error_of(call(make_server(world), "get_quiz"))["code"] == "invalid_request"

    def test_unknown_tool(self, world):
        assert error_of(call(make_server(world), "drop_tables"))["code"] == "not_found"

    def test_unexpected_exception_is_generic(self, world, monkeypatch):
        from src.services import classes

        def boom(*a, **k):
            raise RuntimeError("C:/secret/path.db is locked")

        monkeypatch.setattr(classes, "accessible_class_filter", boom)
        err = error_of(call(make_server(world), "list_classes"))
        assert err["code"] == "internal_error"
        assert "secret" not in err["message"]

    def test_route_policy_refusal_is_mapped_and_nothing_is_sent(self, world, monkeypatch, fake_litellm):
        engine, config, ids = world
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        config["llm"] = {"provider": "gemini", "mode": "production"}
        config["gateway"] = {"task_policies": {"quiz_generation": "local"}}
        result = call(
            make_server(world), "generate_quiz", {"class_id": ids["a_class"], "num_questions": 2, "confirm": True}
        )
        assert error_of(result)["code"] == "route_policy"
        assert fake_litellm.calls == []

    def test_paid_route_preview_warns_about_cost(self, world, monkeypatch, fake_litellm):
        _, config, ids = world
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        config["llm"] = {"provider": "gemini", "mode": "production"}
        preview = call(make_server(world), "generate_quiz", {"class_id": ids["a_class"]}).structured_content
        assert preview["preview"]["may_cost_money"] is True
        assert "cost money" in preview["preview"]["message"]
        assert fake_litellm.calls == []


# --- Privacy and policy -------------------------------------------------------------


class TestPolicy:
    def test_roster_names_redacted_before_sending(self, world, monkeypatch, fake_litellm):
        engine, config, ids = world
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        config["llm"] = {"provider": "gemini", "mode": "production"}
        fake_litellm.reply = "[]"
        from src.privacy_terms import set_roster

        session = get_session(engine)
        set_roster(session, ids["a_class"], ["Avery Quillfeather"])
        session.close()
        call(
            make_server(world),
            "generate_quiz",
            {
                "class_id": ids["a_class"],
                "num_questions": 2,
                "content_text": "Avery Quillfeather (avery.q@example.org) asked about osmosis.",
                "confirm": True,
            },
        )
        assert fake_litellm.calls, "the cloud route should have been called through LiteLLM"
        sent = json.dumps([c.get("messages") for c in fake_litellm.calls])
        assert "Quillfeather" not in sent
        assert "avery.q@example.org" not in sent

    def test_generators_are_reached_only_through_a_service(self, world, monkeypatch):
        """At run time: the generator's caller is the registered service, not this adapter."""
        import inspect

        from src import quiz_generator

        callers = []

        def spy(*args, **kwargs):
            callers.extend(f.filename.replace("\\", "/") for f in inspect.stack()[1:4])
            return None

        monkeypatch.setattr(quiz_generator, "generate_quiz", spy)
        _, _, ids = world
        call(make_server(world), "generate_quiz", {"class_id": ids["a_class"], "confirm": True})
        assert callers and callers[0].endswith("src/services/quizzes.py")

    def test_adapter_source_never_imports_generators_or_the_gateway(self):
        """Statically: the adapter imports only the service layer and plumbing."""
        path = os.path.join(ROOT, "src", "mcp_server.py")
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        forbidden_modules = ("src.agents", "src.model_gateway", "litellm", "src.privacy_guard")
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [(a.name, None) for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported += [(node.module, a.name) for a in node.names]
        for module, name in imported:
            assert not module.startswith(forbidden_modules), module
            assert not module.endswith(("_generator", "_regenerator")), module
            if module.startswith("src.") and not module.startswith("src.services"):
                assert (module, name) in {
                    ("src.llm_provider", "selected_route"),
                    ("src.database", "User"),
                    ("src.database", "get_engine"),
                    ("src.database", "get_session"),
                    ("src.database", "init_db"),
                    ("src.migrations", "run_migrations"),
                }, (module, name)
        calls = {
            n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
        }
        assert not calls & {"get_provider", "generate", "_generate", "completion"}

    def test_no_tool_returns_student_performance_rows(self):
        """Result types are checked field by field: no per-student or score data reaches an agent."""
        forbidden = {
            "student",
            "students",
            "student_id",
            "student_name",
            "score",
            "scores",
            "performance",
            "submission",
            "submissions",
            "responses",
            "answers_given",
            "grade_book",
            "roster",
        }

        def walk(cls, seen):
            if cls in seen:
                return
            seen.add(cls)
            hints = typing.get_type_hints(cls)
            for f in dataclasses.fields(cls):
                assert f.name.lower() not in forbidden, f"{cls.__name__}.{f.name}"
                for tp in [hints[f.name], *typing.get_args(hints[f.name])]:
                    for inner in [tp, *typing.get_args(tp)]:
                        if dataclasses.is_dataclass(inner):
                            walk(inner, seen)

        for tool in tools():
            walk(tool.info.result_type, set())
            assert not tool.info.name.startswith(("analytics.", "performance.", "reteach.")), tool.info.name


# --- Real stdio transport -----------------------------------------------------------


def test_stdio_round_trip(world, tmp_path):
    """Spawn the server as an MCP client would and call a tool over stdin/stdout."""
    from mcp import StdioServerParameters

    _, config, _ = world
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    script = (
        "import json, sys; from src.mcp_server import Identity, serve_stdio; "
        "serve_stdio(json.load(open(sys.argv[1])), Identity(username='alice'))"
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-c", script, str(config_path)], cwd=ROOT, env={**os.environ, "PYTHONPATH": ROOT}
    )

    async def run():
        async with Client(params) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            result = await client.call_tool("readability", {"text": "The cat sat on the mat."})
            return names, result

    names, result = anyio.run(run)
    assert "generate_quiz" in names
    assert not result.is_error
    assert result.structured_content["total_words"] == 6
