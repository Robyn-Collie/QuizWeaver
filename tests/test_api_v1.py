"""Tests for the REST API /api/v1 (ADR 0006): auth, scopes, ownership, CSRF, errors, OpenAPI."""

import json
import os

import pytest

from src.database import Class, Question, Quiz, User, get_engine, get_session
from src.services import RequestContext
from src.services import tokens as token_services

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def api(make_flask_app):
    """App with two teachers, a class and quiz each, and read/write tokens."""
    ids = {}

    def seed(session):
        alice = User(username="alice", password_hash="x")
        bob = User(username="bob", password_hash="x")
        session.add_all([alice, bob])
        session.commit()
        a_class = Class(name="Alice P1", grade_level="8th Grade", standards="[]", config="{}", owner_id=alice.id)
        b_class = Class(name="Bob P2", grade_level="7th Grade", standards="[]", config="{}", owner_id=bob.id)
        session.add_all([a_class, b_class])
        session.commit()
        b_quiz = Quiz(title="Bob quiz", class_id=b_class.id, status="generated", style_profile="{}")
        a_quiz = Quiz(title="Alice quiz", class_id=a_class.id, status="generated", style_profile="{}")
        session.add_all([a_quiz, b_quiz])
        session.commit()
        session.add(Question(quiz_id=a_quiz.id, question_type="mc", text="Q?", points=1, data={"type": "mc"}))
        session.commit()
        ctx = RequestContext(teacher_id=alice.id, session=session, config={}, source="web")
        ids.update(
            alice=alice.id,
            bob=bob.id,
            a_class=a_class.id,
            b_class=b_class.id,
            a_quiz=a_quiz.id,
            b_quiz=b_quiz.id,
            read=token_services.create_token(ctx, token_services.CreateTokenRequest(name="r", scope="read")).token,
            write=token_services.create_token(ctx, token_services.CreateTokenRequest(name="w", scope="write")).token,
        )

    app = make_flask_app(seed_fn=seed)
    app.config["WTF_CSRF_ENABLED"] = True  # the real setting: prove token requests do not need it
    return app, ids


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class TestAuth:
    def test_no_credentials_is_401(self, api):
        app, _ = api
        resp = app.test_client().get("/api/v1/quizzes")
        assert resp.status_code == 401
        assert resp.get_json()["error"]["code"] == "unauthorized"
        assert resp.headers["WWW-Authenticate"].startswith("Bearer")

    @pytest.mark.parametrize("header", ["Bearer qw_nope", "Basic abc", "Bearer", "qw_raw"])
    def test_bad_token_is_401(self, api, header):
        app, _ = api
        resp = app.test_client().get("/api/v1/me", headers={"Authorization": header})
        assert resp.status_code == 401

    def test_bad_token_does_not_fall_back_to_session(self, api):
        app, _ = api
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = 1
        assert client.get("/api/v1/me", headers=bearer("qw_wrong")).status_code == 401

    def test_token_identifies_teacher(self, api):
        app, ids = api
        body = app.test_client().get("/api/v1/me", headers=bearer(ids["read"])).get_json()
        assert body == {
            "user_id": ids["alice"],
            "username": "alice",
            "display_name": None,
            "scopes": ["read"],
            "source": "api",
        }

    def test_revoked_token_stops_working(self, api):
        app, ids = api
        client = app.test_client()
        assert client.get("/api/v1/me", headers=bearer(ids["write"])).status_code == 200
        engine = get_engine(app.config["APP_CONFIG"]["paths"]["database_file"])
        session = get_session(engine)
        ctx = RequestContext(teacher_id=ids["alice"], session=session, config={}, source="web")
        token_id = token_services.authenticate(session, ids["write"]).token_id
        token_services.revoke_token(ctx, token_services.RevokeTokenRequest(token_id=token_id))
        session.close()
        engine.dispose()
        assert client.get("/api/v1/me", headers=bearer(ids["write"])).status_code == 401

    def test_openapi_is_public(self, api):
        app, _ = api
        resp = app.test_client().get("/api/v1/openapi.json")
        assert resp.status_code == 200
        assert resp.get_json()["openapi"] == "3.1.0"


class TestScopesAndCsrf:
    def test_read_token_can_read_but_not_write(self, api):
        app, ids = api
        client = app.test_client()
        assert client.get("/api/v1/quizzes", headers=bearer(ids["read"])).status_code == 200
        resp = client.post("/api/v1/classes", json={"name": "X"}, headers=bearer(ids["read"]))
        assert resp.status_code == 403
        assert resp.get_json()["error"]["code"] == "forbidden"

    def test_read_scope_post_of_a_reads_service_is_allowed(self, api):
        app, ids = api
        resp = app.test_client().post(
            "/api/v1/tools/readability", json={"text": "Short text here."}, headers=bearer(ids["read"])
        )
        assert resp.status_code == 200

    def test_write_token_post_needs_no_csrf(self, api):
        app, ids = api
        resp = app.test_client().post("/api/v1/classes", json={"name": "Period 9"}, headers=bearer(ids["write"]))
        assert resp.status_code == 201
        assert resp.get_json()["owned"] is True

    def test_session_post_without_csrf_is_refused(self, api):
        app, ids = api
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = ids["alice"]
        assert client.get("/api/v1/me").status_code == 200  # GET is fine
        resp = client.post("/api/v1/classes", json={"name": "Sneaky"})
        assert resp.status_code == 403
        assert "CSRF" in resp.get_json()["error"]["message"]

    def test_session_post_with_csrf_header_works(self, api):
        app, ids = api
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = ids["alice"]
        # Fetch a page that renders the token, then send it back as the header.
        page = client.get("/classes/new").get_data(as_text=True)
        import re

        token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
        resp = client.post("/api/v1/classes", json={"name": "With CSRF"}, headers={"X-CSRFToken": token})
        assert resp.status_code == 201

    def test_web_forms_still_need_csrf(self, api):
        app, ids = api
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = ids["alice"]
        assert client.post("/classes/new", data={"name": "No token"}).status_code == 400

    def test_bearer_header_does_not_exempt_web_forms(self, api):
        app, ids = api
        resp = app.test_client().post("/classes/new", data={"name": "x"}, headers=bearer(ids["write"]))
        assert resp.status_code in (303, 400)  # signed-out redirect or CSRF failure, never a created class


class TestOwnershipOverApi:
    def test_other_teachers_quiz_is_404(self, api):
        app, ids = api
        resp = app.test_client().get(f"/api/v1/quizzes/{ids['b_quiz']}", headers=bearer(ids["read"]))
        assert resp.status_code == 404
        assert resp.get_json()["error"]["code"] == "not_found"

    def test_list_only_own(self, api):
        app, ids = api
        body = app.test_client().get("/api/v1/quizzes", headers=bearer(ids["read"])).get_json()
        assert [q["title"] for q in body["items"]] == ["Alice quiz"]

    def test_generate_into_other_teachers_class_is_404(self, api):
        app, ids = api
        resp = app.test_client().post(
            "/api/v1/quizzes", json={"class_id": ids["b_class"]}, headers=bearer(ids["write"])
        )
        assert resp.status_code == 404

    def test_export_other_teachers_quiz_is_404(self, api):
        app, ids = api
        resp = app.test_client().get(f"/api/v1/quizzes/{ids['b_quiz']}/export?format=csv", headers=bearer(ids["read"]))
        assert resp.status_code == 404


class TestEndpoints:
    def test_generate_with_mock(self, api):
        app, ids = api
        resp = app.test_client().post(
            "/api/v1/quizzes",
            json={"class_id": ids["a_class"], "num_questions": 3, "topics": "photosynthesis"},
            headers=bearer(ids["write"]),
        )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["class_name"] == "Alice P1"
        assert body["questions"]
        assert body["generation_metadata"]["provider"] == "mock"

    def test_get_quiz(self, api):
        app, ids = api
        body = app.test_client().get(f"/api/v1/quizzes/{ids['a_quiz']}", headers=bearer(ids["read"])).get_json()
        assert body["title"] == "Alice quiz" and body["questions"][0]["text"] == "Q?"

    def test_export_returns_file(self, api):
        app, ids = api
        resp = app.test_client().get(
            f"/api/v1/quizzes/{ids['a_quiz']}/export?format=gift&student_mode=false", headers=bearer(ids["read"])
        )
        assert resp.status_code == 200
        assert resp.mimetype == "text/plain"
        assert "Alice_quiz.gift.txt" in resp.headers["Content-Disposition"]

    def test_cognitive_distribution(self, api):
        app, ids = api
        body = (
            app.test_client()
            .get(f"/api/v1/quizzes/{ids['a_quiz']}/cognitive-distribution", headers=bearer(ids["read"]))
            .get_json()
        )
        assert body["total_questions"] == 1 and body["unclassified"] == 1

    def test_regenerate_question(self, api):
        app, ids = api
        engine = get_engine(app.config["APP_CONFIG"]["paths"]["database_file"])
        session = get_session(engine)
        qid = session.query(Question).filter_by(quiz_id=ids["a_quiz"]).first().id
        session.close()
        engine.dispose()
        resp = app.test_client().post(
            f"/api/v1/questions/{qid}/regenerate", json={"teacher_notes": "harder"}, headers=bearer(ids["write"])
        )
        assert resp.status_code == 200
        assert resp.get_json()["id"] == qid

    def test_path_id_in_body_rejected(self, api):
        app, ids = api
        resp = app.test_client().post(
            "/api/v1/questions/1/regenerate", json={"question_id": 2}, headers=bearer(ids["write"])
        )
        assert resp.status_code == 400

    def test_privacy_preview(self, api):
        app, ids = api
        body = (
            app.test_client()
            .post("/api/v1/privacy/preview", json={"text": "Call 555-123-4567"}, headers=bearer(ids["read"]))
            .get_json()
        )
        assert "555-123-4567" not in json.dumps(body)
        assert body["total"] == 1

    def test_standards_search_requires_q(self, api):
        app, ids = api
        assert app.test_client().get("/api/v1/standards/search", headers=bearer(ids["read"])).status_code == 400

    def test_question_bank(self, api):
        app, ids = api
        body = app.test_client().get("/api/v1/question-bank?q=Q", headers=bearer(ids["read"])).get_json()
        assert body == {"items": [], "total": 0}

    @pytest.mark.parametrize(
        "method,url,kwargs",
        [
            ("get", "/api/v1/quizzes?page=abc", {}),
            ("get", "/api/v1/quizzes?bogus=1", {}),
            ("post", "/api/v1/quizzes", {"json": {"class_id": "1"}}),
            ("post", "/api/v1/quizzes", {"json": [1, 2]}),
            ("post", "/api/v1/quizzes", {"data": "class_id=1", "content_type": "application/x-www-form-urlencoded"}),
            ("post", "/api/v1/quizzes", {"json": {"class_id": 1, "num_questions": 1000}}),
        ],
    )
    def test_invalid_input_is_400_json(self, api, method, url, kwargs):
        app, ids = api
        resp = getattr(app.test_client(), method)(url, headers=bearer(ids["write"]), **kwargs)
        assert resp.status_code == 400
        assert resp.get_json()["error"]["code"] == "invalid_request"

    def test_wrong_method_is_json(self, api):
        app, ids = api
        resp = app.test_client().delete("/api/v1/quizzes", headers=bearer(ids["write"]))
        assert resp.status_code == 405


class TestGuardAndPolicyOnApiPath:
    """Every API model call goes through the privacy guard and the route policy."""

    @pytest.fixture
    def cloud_api(self, api, monkeypatch, fake_litellm):
        app, ids = api
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        app.config["APP_CONFIG"]["llm"] = {"provider": "gemini", "mode": "production"}
        fake_litellm.reply = "[]"
        engine = get_engine(app.config["APP_CONFIG"]["paths"]["database_file"])
        session = get_session(engine)
        from src.privacy_terms import set_roster

        set_roster(session, ids["a_class"], ["Avery Quillfeather"])
        session.close()
        engine.dispose()
        return app, ids, fake_litellm

    def test_roster_names_and_emails_redacted_before_sending(self, cloud_api):
        app, ids, fake = cloud_api
        app.test_client().post(
            "/api/v1/quizzes",
            json={
                "class_id": ids["a_class"],
                "num_questions": 2,
                "content_text": "Avery Quillfeather (avery.q@example.org) asked about osmosis.",
            },
            headers=bearer(ids["write"]),
        )
        assert fake.calls, "the cloud route should have been called through LiteLLM"
        sent = json.dumps([c.get("messages") for c in fake.calls])
        assert "Quillfeather" not in sent
        assert "avery.q@example.org" not in sent

    def test_route_policy_refuses_before_sending(self, cloud_api):
        app, ids, fake = cloud_api
        app.config["APP_CONFIG"]["gateway"] = {"task_policies": {"quiz_generation": "local"}}
        resp = app.test_client().post(
            "/api/v1/quizzes", json={"class_id": ids["a_class"], "num_questions": 2}, headers=bearer(ids["write"])
        )
        assert resp.status_code == 403
        assert resp.get_json()["error"]["code"] == "route_policy"
        assert fake.calls == []


class TestOpenApi:
    def test_committed_spec_is_current(self, api):
        from src.web.api_spec import build_openapi

        with open(os.path.join(ROOT, "docs", "api", "openapi.json"), encoding="utf-8") as f:
            committed = json.load(f)
        assert committed == json.loads(json.dumps(build_openapi())), (
            "docs/api/openapi.json is stale: run python scripts/export_openapi.py"
        )

    def test_every_route_is_in_the_spec(self, api):
        app, _ = api
        spec = app.test_client().get("/api/v1/openapi.json").get_json()
        rules = {
            (r.rule.replace("<int:", "{").replace(">", "}"), m)
            for r in app.url_map.iter_rules()
            if r.rule.startswith("/api/v1/") and r.endpoint != "api_v1.openapi"
            for m in r.methods - {"HEAD", "OPTIONS"}
        }
        documented = {(path, m.upper()) for path, ops in spec["paths"].items() for m in ops}
        assert rules == documented

    def test_write_operations_need_write_scope(self, api):
        from src.web.api_spec import build_openapi

        for path, ops in build_openapi()["paths"].items():
            for method, op in ops.items():
                expected = "write" if op["x-quizweaver-access"] == "writes" else "read"
                assert op["x-required-scope"] == expected, (path, method)
                if method == "get":
                    assert op["x-quizweaver-access"] == "reads", path

    def test_model_operations_document_their_task(self, api):
        from src.web.api_spec import build_openapi

        ops = {op["operationId"]: op for p in build_openapi()["paths"].values() for op in p.values()}
        assert ops["generateQuiz"]["x-model-task"] == "quiz_generation"
        assert ops["regenerateQuestion"]["x-model-task"] == "question_regen"
        assert "x-model-task" not in ops["readability"]
