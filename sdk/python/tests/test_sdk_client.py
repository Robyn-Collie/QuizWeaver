"""SDK tests: the client against QuizWeaver's Flask app in-process (Mock provider, temp database)."""

import os
import sys
import tempfile
import typing
from urllib.parse import urlsplit

import pytest

SDK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(SDK_DIR))
for path in (SDK_DIR, REPO_ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

from quizweaver_client import QuizWeaverClient, QuizWeaverError, Response  # noqa: E402
from quizweaver_client import types as sdk_types  # noqa: E402


def flask_transport(test_client):
    """Send SDK requests to a Flask test client instead of the network."""

    def send(method, url, headers, body):
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        resp = test_client.open(path, method=method, headers=headers, data=body)
        return Response(resp.status_code, dict(resp.headers), resp.get_data())

    return send


@pytest.fixture
def server():
    from src.database import User, get_session
    from src.services import RequestContext
    from src.services import tokens as token_services
    from src.web.app import create_app

    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "sdk.db")
    app = create_app(
        {
            "llm": {"provider": "mock"},
            "paths": {"database_file": db},
            "generation": {"quiz_title": "SDK quiz", "default_grade_level": "8th Grade"},
        }
    )
    app.config["TESTING"] = True
    session = get_session(app.config["DB_ENGINE"])
    user = User(username="sdk_teacher", password_hash="x")
    session.add(user)
    session.commit()
    ctx = RequestContext(teacher_id=user.id, session=session, config={}, source="web")
    write = token_services.create_token(ctx, token_services.CreateTokenRequest(name="w", scope="write")).token
    read = token_services.create_token(ctx, token_services.CreateTokenRequest(name="r", scope="read")).token
    session.close()
    client = app.test_client()
    yield {
        "write": QuizWeaverClient("http://testserver", write, transport=flask_transport(client)),
        "read": QuizWeaverClient("http://testserver", read, transport=flask_transport(client)),
        "bad": QuizWeaverClient("http://testserver", "qw_not_a_token", transport=flask_transport(client)),
    }
    app.config["DB_ENGINE"].dispose()


def test_token_required():
    with pytest.raises(ValueError):
        QuizWeaverClient("http://x", "")


def test_repr_hides_token():
    assert "qw_secret" not in repr(QuizWeaverClient("http://x", "qw_secret"))


def test_me(server):
    me = server["read"].me()
    assert me["username"] == "sdk_teacher" and me["scopes"] == ["read"]


def test_bad_token_raises(server):
    with pytest.raises(QuizWeaverError) as exc:
        server["bad"].me()
    assert (exc.value.status, exc.value.code) == (401, "unauthorized")


def test_full_flow_with_mock(server):
    qw = server["write"]
    cls = qw.create_class("Period 3", grade_level="8th Grade", subject="Science")
    assert cls["owned"] is True
    assert any(c["id"] == cls["id"] for c in qw.list_classes()["items"])

    quiz = qw.generate_quiz(cls["id"], num_questions=3, topics="photosynthesis")
    assert quiz["title"] == "SDK quiz" and quiz["questions"]
    assert quiz["generation_metadata"]["provider"] == "mock"

    assert qw.get_quiz(quiz["id"])["id"] == quiz["id"]
    assert qw.list_quizzes(class_id=cls["id"])["total"] == 1

    filename, content = qw.export_quiz(quiz["id"], "csv", student_mode=True)
    assert filename.endswith("_student.csv") and content

    dist = qw.cognitive_distribution(quiz["id"])
    assert dist["total_questions"] == len(quiz["questions"])

    question_id = quiz["questions"][0]["id"]
    assert qw.regenerate_question(question_id, "make it harder")["id"] == question_id


def test_read_token_cannot_generate(server):
    cls = server["write"].create_class("Period 4")
    with pytest.raises(QuizWeaverError) as exc:
        server["read"].generate_quiz(cls["id"], num_questions=2)
    assert (exc.value.status, exc.value.code) == (403, "forbidden")


def test_validation_error(server):
    with pytest.raises(QuizWeaverError) as exc:
        server["write"].generate_quiz(1, num_questions=500)
    assert exc.value.code == "invalid_request"


def test_not_found(server):
    with pytest.raises(QuizWeaverError) as exc:
        server["read"].get_quiz(9999)
    assert exc.value.status == 404


def test_tools(server):
    qw = server["read"]
    r = qw.readability("Plants make food. They need light.", grade_level="6th Grade")
    assert r["target_label"] == "Grade 6"
    preview = qw.preview_redaction("Email jo@example.org")
    assert "jo@example.org" not in preview["text"] and preview["total"] == 1
    assert qw.search_question_bank()["total"] == 0
    found = qw.search_standards("SOL", limit=2)
    assert len(found["results"]) <= 2
    if found["results"]:
        assert qw.lookup_standard(found["results"][0]["code"])["code"] == found["results"][0]["code"]


def test_sdk_types_match_openapi():
    """Every TypedDict has the same fields as the OpenAPI schema of the same name."""
    from src.web.api_spec import build_openapi

    schemas = build_openapi()["components"]["schemas"]
    for name in dir(sdk_types):
        td = getattr(sdk_types, name)
        if isinstance(td, type) and issubclass(td, dict) and hasattr(td, "__annotations__") and name in schemas:
            assert set(typing.get_type_hints(td)) == set(schemas[name]["properties"]), name
    for name in ("QuizDetail", "QuizList", "ClassSummary", "StandardOut", "RedactionPreview", "Me"):
        assert name in schemas
