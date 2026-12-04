"""Tests for the service layer (ADR 0003): context, errors, ownership, schemas, services."""

import json
from unittest.mock import patch

import pytest

from src.database import ApiToken, Class, Question, Quiz, User
from src.llm_provider import BudgetExceededError, ProviderError, RoutePolicyError
from src.model_gateway import TASK_POLICIES, Route, get_current_teacher
from src.services import (
    READS,
    SERVICES,
    WRITES,
    RequestContext,
    ServiceError,
    analysis,
    classes,
    load_all,
    privacy,
    question_bank,
    quizzes,
    standards,
    tokens,
)
from src.services.errors import from_provider_error
from src.services.schema import from_dict, json_schema, to_jsonable

# ---------------------------------------------------------------------------
# Fixtures: two teachers, each with a class and a quiz, plus a shared class
# ---------------------------------------------------------------------------


@pytest.fixture
def world(db_session):
    session, _ = db_session
    alice = User(username="alice", password_hash="x")
    bob = User(username="bob", password_hash="x")
    session.add_all([alice, bob])
    session.commit()

    def make_class(name, owner):
        c = Class(name=name, grade_level="8th Grade", standards="[]", config="{}", owner_id=owner)
        session.add(c)
        session.commit()
        return c

    def make_quiz(c, title):
        q = Quiz(title=title, class_id=c.id, status="generated", style_profile=json.dumps({"provider": "mock"}))
        session.add(q)
        session.commit()
        data = {
            "type": "mc",
            "text": f"{title} question",
            "options": ["A", "B"],
            "correct_index": 0,
            "cognitive_framework": "blooms",
            "cognitive_level": "Apply",
            "cognitive_level_number": 3,
        }
        question = Question(quiz_id=q.id, question_type="mc", text=data["text"], points=1, data=data, saved_to_bank=1)
        session.add(question)
        session.commit()
        return q, question

    a_class = make_class("Alice Period 1", alice.id)
    b_class = make_class("Bob Period 2", bob.id)
    shared = make_class("Shared class", None)
    a_quiz, a_question = make_quiz(a_class, "Alice quiz")
    b_quiz, b_question = make_quiz(b_class, "Bob quiz")
    s_quiz, _ = make_quiz(shared, "Shared quiz")
    return {
        "session": session,
        "alice": alice,
        "bob": bob,
        "a_class": a_class,
        "b_class": b_class,
        "shared": shared,
        "a_quiz": a_quiz,
        "b_quiz": b_quiz,
        "s_quiz": s_quiz,
        "a_question": a_question,
        "b_question": b_question,
    }


def ctx_for(world, user, source="web", scopes=("read", "write"), config=None):
    return RequestContext(
        teacher_id=world[user].id if user else None,
        session=world["session"],
        config=config or {"llm": {"provider": "mock"}, "paths": {}},
        source=source,
        scopes=frozenset(scopes),
    )


# ---------------------------------------------------------------------------
# Context, errors, registry
# ---------------------------------------------------------------------------


class TestContextAndErrors:
    def test_unknown_source_rejected(self):
        with pytest.raises(ValueError):
            RequestContext(teacher_id=1, session=None, config={}, source="email")

    def test_cli_without_teacher_is_local_operator(self):
        assert RequestContext(None, None, {}, source="cli").is_local_operator
        assert not RequestContext(1, None, {}, source="cli").is_local_operator
        assert not RequestContext(None, None, {}, source="web").is_local_operator
        assert not RequestContext(None, None, {}, source="api").is_local_operator

    def test_route_policy_error_maps_to_403(self):
        route = Route(name="gemini", model="gemini/gemini-2.5-flash", policy="standard", label="Gemini")
        err = from_provider_error(RoutePolicyError(route, "student_work", "local"))
        assert (err.code, err.http_status) == ("route_policy", 403)
        assert "local" in err.user_message

    def test_budget_error_maps_to_429(self):
        err = from_provider_error(BudgetExceededError(5.0, 5.0))
        assert (err.code, err.http_status) == ("budget_exceeded", 429)

    def test_provider_error_maps_to_502_keeping_message(self):
        err = from_provider_error(ProviderError("Plain message", "gemini"))
        assert (err.code, err.http_status, err.user_message) == ("provider_error", 502, "Plain message")

    def test_unknown_error_code_rejected(self):
        with pytest.raises(ValueError):
            ServiceError("oops", "x")


class TestRegistry:
    def test_every_service_is_marked(self):
        load_all()
        assert SERVICES
        for info in SERVICES.values():
            assert info.access in (READS, WRITES), info.name
            assert info.task is None or info.task in TASK_POLICIES, info.name

    def test_model_services_fix_their_task(self):
        load_all()
        assert SERVICES["quizzes.generate_quiz"].task == "quiz_generation"
        assert SERVICES["quizzes.regenerate_question"].task == "question_regen"
        for name in ("standards.search_standards", "analysis.readability", "privacy.preview_redaction"):
            assert SERVICES[name].task is None

    def test_unknown_task_refused(self):
        from src.services.registry import service

        with pytest.raises(ValueError):
            service(READS, task="not_a_task")

    def test_read_scope_cannot_call_writes(self, world):
        ctx = ctx_for(world, "alice", source="api", scopes=("read",))
        with pytest.raises(ServiceError) as exc:
            classes.create_class(ctx, classes.CreateClassRequest(name="New"))
        assert exc.value.code == "forbidden"
        # reads still work
        assert classes.list_classes(ctx).items

    def test_service_binds_teacher_for_gateway(self, world):
        seen = {}

        def fake_generate(session, **kwargs):
            seen["teacher"] = get_current_teacher()
            return world["a_quiz"]

        with patch("src.quiz_generator.generate_quiz", side_effect=fake_generate):
            quizzes.generate_quiz(
                ctx_for(world, "alice", source="api"), quizzes.GenerateQuizRequest(class_id=world["a_class"].id)
            )
        assert seen["teacher"] == world["alice"].id
        assert get_current_teacher() is None  # reset afterwards


# ---------------------------------------------------------------------------
# Ownership: a teacher may only act on their own class sections
# ---------------------------------------------------------------------------


class TestOwnership:
    def test_list_quizzes_shows_own_and_shared_only(self, world):
        titles = {q.title for q in quizzes.list_quizzes(ctx_for(world, "alice"), quizzes.ListQuizzesRequest()).items}
        assert titles == {"Alice quiz", "Shared quiz"}

    def test_list_classes_shows_own_and_shared_only(self, world):
        items = classes.list_classes(ctx_for(world, "bob")).items
        names = {c.name for c in items}
        assert {"Bob Period 2", "Shared class"} <= names
        assert "Alice Period 1" not in names
        assert {c.name for c in items if c.owned} == {"Bob Period 2"}

    def test_get_other_teachers_quiz_is_not_found(self, world):
        with pytest.raises(ServiceError) as exc:
            quizzes.get_quiz(ctx_for(world, "alice"), quizzes.GetQuizRequest(quiz_id=world["b_quiz"].id))
        assert (exc.value.code, exc.value.http_status) == ("not_found", 404)

    def test_export_other_teachers_quiz_is_not_found(self, world):
        with pytest.raises(ServiceError):
            quizzes.export_quiz(ctx_for(world, "alice"), quizzes.ExportQuizRequest(quiz_id=world["b_quiz"].id))

    def test_generate_into_other_teachers_class_refused_before_any_model_call(self, world):
        with patch("src.quiz_generator.generate_quiz") as gen:
            with pytest.raises(ServiceError) as exc:
                quizzes.generate_quiz(
                    ctx_for(world, "alice"), quizzes.GenerateQuizRequest(class_id=world["b_class"].id)
                )
        assert exc.value.code == "not_found"
        gen.assert_not_called()

    def test_regenerate_other_teachers_question_refused(self, world):
        with patch("src.question_regenerator.regenerate_question") as regen:
            with pytest.raises(ServiceError):
                quizzes.regenerate_question(
                    ctx_for(world, "alice"),
                    quizzes.RegenerateQuestionRequest(question_id=world["b_question"].id),
                )
        regen.assert_not_called()

    def test_cognitive_distribution_of_other_teachers_quiz_refused(self, world):
        with pytest.raises(ServiceError):
            analysis.cognitive_distribution(
                ctx_for(world, "alice"), analysis.CognitiveDistributionRequest(quiz_id=world["b_quiz"].id)
            )

    def test_question_bank_filters_by_owner(self, world):
        result = question_bank.search_question_bank(ctx_for(world, "alice"), question_bank.QuestionBankSearchRequest())
        texts = {i.question.text for i in result.items}
        assert "Bob quiz question" not in texts
        assert {"Alice quiz question", "Shared quiz question"} <= texts

    def test_shared_class_usable_by_both(self, world):
        for user in ("alice", "bob"):
            detail = quizzes.get_quiz(ctx_for(world, user), quizzes.GetQuizRequest(quiz_id=world["s_quiz"].id))
            assert detail.title == "Shared quiz"

    def test_signed_in_without_account_sees_shared_only(self, world):
        titles = {q.title for q in quizzes.list_quizzes(ctx_for(world, None), quizzes.ListQuizzesRequest()).items}
        assert titles == {"Shared quiz"}

    def test_cli_local_operator_sees_everything(self, world):
        ctx = ctx_for(world, None, source="cli")
        titles = {q.title for q in quizzes.list_quizzes(ctx, quizzes.ListQuizzesRequest()).items}
        assert titles == {"Alice quiz", "Bob quiz", "Shared quiz"}

    def test_create_class_sets_owner(self, world):
        out = classes.create_class(ctx_for(world, "bob"), classes.CreateClassRequest(name="  Period 7 "))
        assert out.owned and out.name == "Period 7"
        assert world["session"].get(Class, out.id).owner_id == world["bob"].id


# ---------------------------------------------------------------------------
# Quiz services
# ---------------------------------------------------------------------------


class TestQuizServices:
    def test_generate_with_mock_returns_draft(self, world):
        detail = quizzes.generate_quiz(
            ctx_for(world, "alice", config={"llm": {"provider": "mock"}, "generation": {"quiz_title": "Mock quiz"}}),
            quizzes.GenerateQuizRequest(class_id=world["a_class"].id, num_questions=3, topics="cells"),
        )
        assert detail.title == "Mock quiz"
        assert detail.questions
        assert detail.status in ("generated", "needs_review")

    def test_generate_returning_none_is_generation_failed(self, world):
        with patch("src.quiz_generator.generate_quiz", return_value=None):
            with pytest.raises(ServiceError) as exc:
                quizzes.generate_quiz(
                    ctx_for(world, "alice"), quizzes.GenerateQuizRequest(class_id=world["a_class"].id)
                )
        assert (exc.value.code, exc.value.http_status) == ("generation_failed", 500)

    def test_generate_crash_gives_generic_message(self, world):
        with patch("src.quiz_generator.generate_quiz", side_effect=RuntimeError("C:/secret/path.db")):
            with pytest.raises(ServiceError) as exc:
                quizzes.generate_quiz(
                    ctx_for(world, "alice"), quizzes.GenerateQuizRequest(class_id=world["a_class"].id)
                )
        assert "secret" not in exc.value.user_message

    def test_generate_provider_error_keeps_message(self, world):
        with patch("src.quiz_generator.generate_quiz", side_effect=BudgetExceededError(1.0, 1.0)):
            with pytest.raises(ServiceError) as exc:
                quizzes.generate_quiz(
                    ctx_for(world, "alice"), quizzes.GenerateQuizRequest(class_id=world["a_class"].id)
                )
        assert exc.value.code == "budget_exceeded"
        assert "budget" in exc.value.user_message

    def test_generate_unknown_provider_rejected(self, world):
        with pytest.raises(ServiceError) as exc:
            quizzes.generate_quiz(
                ctx_for(world, "alice"),
                quizzes.GenerateQuizRequest(class_id=world["a_class"].id, provider="made-up"),
            )
        assert exc.value.code == "invalid_request"

    def test_regenerate_provider_error_surfaces(self, world):
        route = Route(name="gemini", model="gemini/gemini-2.5-flash", policy="standard", label="Gemini")
        with patch(
            "src.question_regenerator.get_provider", side_effect=RoutePolicyError(route, "question_regen", "local")
        ):
            with pytest.raises(ServiceError) as exc:
                quizzes.regenerate_question(
                    ctx_for(world, "alice"), quizzes.RegenerateQuestionRequest(question_id=world["a_question"].id)
                )
        assert exc.value.code == "route_policy"

    def test_regenerate_with_mock(self, world):
        out = quizzes.regenerate_question(
            ctx_for(world, "alice"),
            quizzes.RegenerateQuestionRequest(question_id=world["a_question"].id, teacher_notes="harder"),
        )
        assert out.id == world["a_question"].id
        assert out.text and out.type

    @pytest.mark.parametrize("fmt", ["csv", "docx", "gift", "pdf", "qti", "quizizz"])
    def test_export_formats(self, world, fmt):
        result = quizzes.export_quiz(
            ctx_for(world, "alice"), quizzes.ExportQuizRequest(quiz_id=world["a_quiz"].id, format=fmt)
        )
        assert result.content
        assert result.filename.startswith("Alice_quiz")
        assert result.question_count == 1

    def test_export_unknown_format(self, world):
        with pytest.raises(ServiceError):
            quizzes.export_quiz(
                ctx_for(world, "alice"), quizzes.ExportQuizRequest(quiz_id=world["a_quiz"].id, format="exe")
            )

    def test_list_paginates(self, world):
        page = quizzes.list_quizzes(ctx_for(world, None, source="cli"), quizzes.ListQuizzesRequest(per_page=2))
        assert (page.total, page.total_pages, len(page.items)) == (3, 2, 2)
        last = quizzes.list_quizzes(ctx_for(world, None, source="cli"), quizzes.ListQuizzesRequest(per_page=2, page=9))
        assert last.page == 2 and len(last.items) == 1


# ---------------------------------------------------------------------------
# Deterministic services
# ---------------------------------------------------------------------------


class TestDeterministicServices:
    def test_cognitive_distribution_counts_levels(self, world):
        dist = analysis.cognitive_distribution(
            ctx_for(world, "alice"), analysis.CognitiveDistributionRequest(quiz_id=world["a_quiz"].id)
        )
        apply_level = next(lvl for lvl in dist.blooms if lvl.name == "Apply")
        assert (dist.total_questions, apply_level.count, apply_level.percent, dist.unclassified) == (1, 1, 100.0, 0)
        assert sum(lvl.count for lvl in dist.dok) == 0

    def test_readability(self, world):
        r = analysis.readability(
            ctx_for(world, "alice"),
            analysis.ReadabilityRequest(text="Plants make food. They use light from the sun.", grade_level="8th Grade"),
        )
        assert r.total_sentences == 2
        assert (r.target_lexile_min, r.target_lexile_max) == (1010, 1185)

    def test_readability_empty_text_invalid(self, world):
        with pytest.raises(ServiceError) as exc:
            analysis.readability(ctx_for(world, "alice"), analysis.ReadabilityRequest(text="   "))
        assert exc.value.code == "invalid_request"

    def test_privacy_preview_never_returns_originals(self, world):
        out = privacy.preview_redaction(
            ctx_for(world, "alice"), privacy.RedactionPreviewRequest(text="Write to sam.lee@example.org today")
        )
        assert "sam.lee@example.org" not in json.dumps(to_jsonable(out))
        assert out.total == 1 and out.by_category == {"email": 1}

    def test_standards_search_and_lookup(self, world):
        found = standards.search_standards(ctx_for(world, "alice"), standards.StandardSearchRequest(q="SOL", limit=3))
        assert found.total >= len(found.results) and len(found.results) <= 3
        if found.results:
            one = standards.lookup_standard(
                ctx_for(world, "alice"), standards.StandardLookupRequest(code=found.results[0].code)
            )
            assert one.code == found.results[0].code

    def test_standards_lookup_missing(self, world):
        with pytest.raises(ServiceError) as exc:
            standards.lookup_standard(ctx_for(world, "alice"), standards.StandardLookupRequest(code="NOPE 0.0"))
        assert exc.value.code == "not_found"


# ---------------------------------------------------------------------------
# API tokens
# ---------------------------------------------------------------------------


class TestTokens:
    def test_create_stores_only_hash(self, world):
        created = tokens.create_token(ctx_for(world, "alice"), tokens.CreateTokenRequest(name="laptop", scope="write"))
        assert created.token.startswith("qw_") and len(created.token) > 40
        row = world["session"].get(ApiToken, created.details.id)
        assert row.token_hash == tokens.hash_token(created.token)
        assert created.token not in (row.token_hash, row.token_prefix)

    def test_authenticate_and_revoke(self, world):
        created = tokens.create_token(ctx_for(world, "alice"), tokens.CreateTokenRequest(name="x", scope="read"))
        ident = tokens.authenticate(world["session"], created.token)
        assert ident.user_id == world["alice"].id and ident.scopes == frozenset({"read"})
        assert world["session"].get(ApiToken, created.details.id).last_used_at is not None
        tokens.revoke_token(ctx_for(world, "alice"), tokens.RevokeTokenRequest(token_id=created.details.id))
        assert tokens.authenticate(world["session"], created.token) is None

    def test_cannot_revoke_someone_elses_token(self, world):
        created = tokens.create_token(ctx_for(world, "alice"), tokens.CreateTokenRequest(name="x"))
        with pytest.raises(ServiceError):
            tokens.revoke_token(ctx_for(world, "bob"), tokens.RevokeTokenRequest(token_id=created.details.id))

    @pytest.mark.parametrize("bad", [None, "", "qw_wrong", "Bearer qw_x", "x" * 500])
    def test_bad_tokens_rejected(self, world, bad):
        assert tokens.authenticate(world["session"], bad) is None

    def test_api_cannot_mint_tokens(self, world):
        with pytest.raises(ServiceError) as exc:
            tokens.create_token(ctx_for(world, "alice", source="api"), tokens.CreateTokenRequest(name="x"))
        assert exc.value.code == "forbidden"

    def test_tokens_need_a_teacher(self, world):
        with pytest.raises(ServiceError):
            tokens.create_token(ctx_for(world, None, source="cli"), tokens.CreateTokenRequest(name="x"))


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------


class TestSchema:
    def test_from_dict_valid(self):
        req = from_dict(quizzes.GenerateQuizRequest, {"class_id": 1, "num_questions": 5, "question_types": ["mc"]})
        assert (req.class_id, req.num_questions, req.question_types, req.difficulty) == (1, 5, ["mc"], 3)

    @pytest.mark.parametrize(
        "body,fragment",
        [
            ({}, "'class_id' is required"),
            ({"class_id": "1"}, "whole number"),
            ({"class_id": True}, "whole number"),
            ({"class_id": 1, "num_questions": 0}, "at least 1"),
            ({"class_id": 1, "num_questions": 101}, "at most 100"),
            ({"class_id": 1, "cognitive_framework": "sat"}, "one of"),
            ({"class_id": 1, "question_types": "mc"}, "must be a list"),
            ({"class_id": 1, "content_text": "x" * 20001}, "at most 20000"),
            ({"class_id": 1, "extra": 1}, "Unknown field"),
        ],
    )
    def test_from_dict_rejects(self, body, fragment):
        with pytest.raises(ServiceError) as exc:
            from_dict(quizzes.GenerateQuizRequest, body)
        assert exc.value.code == "invalid_request"
        assert fragment in exc.value.user_message

    def test_json_schema_has_constraints(self):
        schema = json_schema(quizzes.GenerateQuizRequest)
        props = schema["properties"]
        assert schema["required"] == ["class_id"]
        assert (props["num_questions"]["minimum"], props["num_questions"]["maximum"]) == (1, 100)
        assert props["cognitive_framework"]["anyOf"][0]["enum"] == ["blooms", "dok"]
        assert schema["additionalProperties"] is False

    def test_json_schema_nested_uses_defs(self):
        schema = json_schema(quizzes.QuizDetail)
        assert "QuestionOut" in schema["$defs"]
        assert "#/$defs/QuestionOut" in json.dumps(schema)


# ---------------------------------------------------------------------------
# Fixes from the cross-vendor review
# ---------------------------------------------------------------------------


class TestReviewFixes:
    def test_mcp_cannot_mint_tokens(self, world):
        with pytest.raises(ServiceError) as exc:
            tokens.create_token(ctx_for(world, "alice", source="mcp"), tokens.CreateTokenRequest(name="x"))
        assert exc.value.code == "forbidden"

    def test_last_used_written_at_most_once_a_minute(self, world):
        created = tokens.create_token(ctx_for(world, "alice"), tokens.CreateTokenRequest(name="x"))
        tokens.authenticate(world["session"], created.token)
        first = world["session"].get(ApiToken, created.details.id).last_used_at
        tokens.authenticate(world["session"], created.token)
        assert world["session"].get(ApiToken, created.details.id).last_used_at == first

    @pytest.mark.parametrize("fmt", ["gift", "qti", "quizizz"])
    def test_student_copy_refused_for_formats_that_always_include_answers(self, world, fmt):
        with pytest.raises(ServiceError) as exc:
            quizzes.export_quiz(
                ctx_for(world, "alice"),
                quizzes.ExportQuizRequest(quiz_id=world["a_quiz"].id, format=fmt, student_mode=True),
            )
        assert exc.value.code == "invalid_request"

    def test_bytes_become_base64(self):
        assert to_jsonable(quizzes.ExportResult("a.csv", "text/csv", b"hi"))["content"] == "aGk="

    def test_non_finite_numbers_refused(self):
        from dataclasses import dataclass

        @dataclass
        class Body:
            x: float

        for bad in (float("nan"), float("inf")):
            with pytest.raises(ServiceError):
                from_dict(Body, {"x": bad})

    def test_class_id_zero_filters_to_nothing(self, world):
        page = quizzes.list_quizzes(ctx_for(world, None, source="cli"), quizzes.ListQuizzesRequest(class_id=0))
        assert page.total == 0

    def test_bank_quiz_without_title(self, world):
        world["a_quiz"].title = None
        world["session"].commit()
        result = question_bank.search_question_bank(ctx_for(world, "alice"), question_bank.QuestionBankSearchRequest())
        assert "Untitled" in {i.quiz_title for i in result.items}

    def test_owner_fk_does_not_turn_classes_shared(self):
        from src.database import Class as ClassModel

        fk = next(iter(ClassModel.__table__.c.owner_id.foreign_keys))
        assert fk.ondelete is None
        with open("migrations/017_add_api_tokens_and_class_owner.sql", encoding="utf-8") as f:
            assert "SET NULL" not in f.read().split("ALTER TABLE classes")[1]


class TestContextPackThroughService:
    def test_pack_of_own_class_is_passed_to_the_generator(self, world):
        from src.context_pack import draft_pack, save_pack

        pack = save_pack(world["session"], draft_pack(world["session"], world["a_class"].id, name="Unit"))
        with patch("src.quiz_generator.generate_quiz", return_value=world["a_quiz"]) as gen:
            quizzes.generate_quiz(
                ctx_for(world, "alice"),
                quizzes.GenerateQuizRequest(class_id=world["a_class"].id, context_pack_id=pack.id),
            )
        assert gen.call_args.kwargs["context_pack_id"] == pack.id

    def test_pack_of_another_class_is_not_found(self, world):
        from src.context_pack import draft_pack, save_pack

        pack = save_pack(world["session"], draft_pack(world["session"], world["shared"].id, name="Shared unit"))
        with patch("src.quiz_generator.generate_quiz") as gen:
            with pytest.raises(ServiceError) as exc:
                quizzes.generate_quiz(
                    ctx_for(world, "alice"),
                    quizzes.GenerateQuizRequest(class_id=world["a_class"].id, context_pack_id=pack.id),
                )
        assert exc.value.code == "not_found"
        gen.assert_not_called()

    def test_api_schema_documents_context_pack_id(self):
        props = json_schema(quizzes.GenerateQuizRequest)["properties"]
        assert props["context_pack_id"]["anyOf"][0]["minimum"] == 1
