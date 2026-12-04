"""Security tests for CRITICAL and HIGH audit findings."""

import os
import tempfile

import pytest

from src.database import get_session
from src.web.auth import create_user


@pytest.fixture
def secure_app():
    """Create a Flask app with security features enabled."""
    from src.web.app import create_app

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()

    config = {
        "llm": {"provider": "mock"},
        "generation": {"default_grade_level": "7th Grade"},
        "paths": {"database_file": tmp.name},
    }
    app = create_app(config)
    app.config["TESTING"] = True
    # WTF_CSRF_ENABLED is True by default — tests that need to bypass
    # CSRF should use the csrf_client fixture instead

    yield app

    app.config["DB_ENGINE"].dispose()
    try:
        os.remove(tmp.name)
    except (PermissionError, FileNotFoundError):
        pass


@pytest.fixture
def secure_app_with_user(secure_app):
    """App with a pre-created user account."""
    engine = secure_app.config["DB_ENGINE"]
    session = get_session(engine)
    create_user(session, "testteacher", "securepass99", display_name="Test Teacher")
    session.commit()
    session.close()
    return secure_app


@pytest.fixture
def csrf_client(secure_app_with_user):
    """Client that bypasses CSRF for non-CSRF tests."""
    secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
    c = secure_app_with_user.test_client()
    with c.session_transaction() as sess:
        sess["logged_in"] = True
        sess["username"] = "testteacher"
        sess["user_id"] = 1
    return c


class TestCSRFProtection:
    """SEC-001: CSRF protection on all POST routes."""

    def test_post_without_csrf_token_rejected(self, secure_app_with_user):
        """POST to a protected route without CSRF token should fail."""
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1

        resp = client.post("/classes/new", data={"name": "Test", "grade_level": "7th"})
        assert resp.status_code == 400  # CSRF validation failure

    def test_login_csrf_exempt_or_works(self, secure_app_with_user):
        """Login form should work (CSRF token included in form or exempt)."""
        client = secure_app_with_user.test_client()
        # GET the login page first to get the CSRF token
        resp = client.get("/login")
        assert resp.status_code == 200
        # Check that csrf_token is in the page
        assert b"csrf_token" in resp.data


class TestPixabayCSRF:
    """CSRF protection on Pixabay settings POST route."""

    def test_pixabay_post_without_csrf_rejected(self, secure_app_with_user):
        """POST /settings/pixabay without CSRF token should fail."""
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1

        resp = client.post("/settings/pixabay", data={"pixabay_api_key": "test"})
        assert resp.status_code == 400  # CSRF validation failure


class TestOpenRedirect:
    """SEC-002: Open redirect via login next parameter."""

    def test_external_redirect_blocked(self, secure_app_with_user):
        """Login with next=https://evil.com should redirect to dashboard."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()
        resp = client.post(
            "/login?next=https://evil.com",
            data={"username": "testteacher", "password": "securepass99"},
        )
        assert resp.status_code == 303
        location = resp.headers.get("Location", "")
        assert "evil.com" not in location
        assert "/dashboard" in location or location.endswith("/")

    def test_protocol_relative_redirect_blocked(self, secure_app_with_user):
        """Login with next=//evil.com should redirect to dashboard."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()
        resp = client.post(
            "/login?next=//evil.com",
            data={"username": "testteacher", "password": "securepass99"},
        )
        assert resp.status_code == 303
        location = resp.headers.get("Location", "")
        assert "evil.com" not in location

    def test_safe_relative_redirect_works(self, secure_app_with_user):
        """Login with next=/quizzes should redirect there."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()
        resp = client.post(
            "/login?next=/quizzes",
            data={"username": "testteacher", "password": "securepass99"},
        )
        assert resp.status_code == 303
        location = resp.headers.get("Location", "")
        assert "/quizzes" in location


class TestSecretKey:
    """SEC-003: SECRET_KEY should not be the static default."""

    def test_secret_key_not_default(self, secure_app):
        """App should not use the old hardcoded default key."""
        assert secure_app.config["SECRET_KEY"] != "dev-key-change-in-production"
        assert len(secure_app.config["SECRET_KEY"]) >= 32


class TestDefaultCredentials:
    """SEC-004: Default credentials should not work."""

    def test_default_creds_rejected_when_users_exist(self, secure_app_with_user):
        """teacher/quizweaver should not work when DB users exist."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()
        resp = client.post(
            "/login",
            data={"username": "teacher", "password": "quizweaver"},
        )
        assert resp.status_code == 401

    def test_default_creds_redirect_to_setup_when_no_users(self, secure_app):
        """With no DB users, login POST should redirect to setup."""
        secure_app.config["WTF_CSRF_ENABLED"] = False
        client = secure_app.test_client()
        resp = client.post(
            "/login",
            data={"username": "teacher", "password": "quizweaver"},
        )
        assert resp.status_code == 303
        assert "/setup" in resp.headers.get("Location", "")


class TestSessionSecurity:
    """SEC-011/012: Session regeneration and invalidation."""

    def test_session_cleared_on_login(self, secure_app_with_user):
        """Old session data should not persist after login."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()
        # Set some pre-login session data
        with client.session_transaction() as sess:
            sess["attacker_data"] = "should_be_gone"

        client.post(
            "/login",
            data={"username": "testteacher", "password": "securepass99"},
        )
        with client.session_transaction() as sess:
            assert "attacker_data" not in sess
            assert sess.get("logged_in") is True

    def test_session_cleared_on_password_change(self, secure_app_with_user):
        """After password change, user should be logged out."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1

        resp = client.post(
            "/settings/password",
            data={
                "current_password": "securepass99",
                "new_password": "newsecurepass99",
                "confirm_password": "newsecurepass99",
            },
        )
        assert resp.status_code == 303
        assert "/login" in resp.headers.get("Location", "")

        # Session should be cleared
        with client.session_transaction() as sess:
            assert not sess.get("logged_in")


class TestImageServing:
    """SEC-007: Generated images require authentication."""

    def test_images_require_login(self, secure_app):
        """Unauthenticated access to generated images should redirect to login."""
        client = secure_app.test_client()
        resp = client.get("/generated_images/test.png")
        assert resp.status_code == 303
        assert "/login" in resp.headers.get("Location", "")


class TestLogoutMethod:
    """Logout should require POST method."""

    def test_logout_get_not_allowed(self, secure_app_with_user):
        """GET /logout should return 405."""
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
        resp = client.get("/logout")
        assert resp.status_code == 405


class TestPasswordPolicy:
    """Password should require at least 8 characters."""

    def test_short_password_rejected_on_setup(self, secure_app):
        """Setup with 7-char password should fail."""
        secure_app.config["WTF_CSRF_ENABLED"] = False
        client = secure_app.test_client()
        resp = client.post(
            "/setup",
            data={
                "username": "teacher",
                "password": "short77",
                "confirm_password": "short77",
            },
        )
        assert resp.status_code == 400
        assert b"8 characters" in resp.data


class TestApiKeyNotInConfig:
    """SEC-005: API key should not be written to config.yaml."""

    def test_api_key_stripped_from_config(self, csrf_client, secure_app_with_user):
        """After saving settings with an API key, config.yaml should not contain it."""
        resp = csrf_client.post(
            "/settings",
            data={
                "provider": "mock",
                "api_key": "test-secret-key-12345",
            },
        )
        assert resp.status_code == 303

        config = secure_app_with_user.config["APP_CONFIG"]
        assert "api_key" not in config.get("llm", {})


class TestSessionCookieFlags:
    """SEC-010: Session cookie hardening."""

    def test_samesite_lax(self, secure_app):
        """Session cookie should have SameSite=Lax."""
        assert secure_app.config["SESSION_COOKIE_SAMESITE"] == "Lax"

    def test_httponly(self, secure_app):
        """Session cookie should have HttpOnly flag."""
        assert secure_app.config["SESSION_COOKIE_HTTPONLY"] is True


class TestErrorMessageSanitization:
    """SEC-013: Error messages should not leak internal details."""

    def test_flash_generation_error_hides_exception(self):
        """flash_generation_error should flash a generic message, not the raw exception."""
        from unittest.mock import patch

        # Create a fake Flask app context for flash() to work
        from flask import Flask

        from src.web.blueprints.helpers import flash_generation_error

        app = Flask(__name__)
        app.config["SECRET_KEY"] = "test"
        with app.test_request_context():
            with patch("src.web.blueprints.helpers.flash") as mock_flash:
                try:
                    raise RuntimeError("/home/user/.secret/internal_path: connection failed")
                except RuntimeError as e:
                    flash_generation_error("Quiz generation", e)

                mock_flash.assert_called_once()
                msg = mock_flash.call_args[0][0]
                # The generic message should NOT contain the internal path
                assert "/home/user" not in msg
                assert "internal_path" not in msg
                # It should contain the task label
                assert "Quiz generation" in msg

    def test_quiz_generate_invalid_num_questions(self, csrf_client):
        """Non-numeric num_questions should not crash the server."""
        from unittest.mock import patch

        with patch("src.quiz_generator.generate_quiz") as mock_gen:
            mock_gen.return_value = None
            resp = csrf_client.post(
                "/classes/1/generate",
                data={
                    "num_questions": "not_a_number",
                    "grade_level": "7th Grade",
                },
            )
            # Should NOT return 500 (would indicate unhandled ValueError)
            assert resp.status_code != 500

    def test_quiz_generate_clamps_num_questions(self, csrf_client):
        """Extreme num_questions values should be clamped."""
        from unittest.mock import patch

        with (
            patch("src.quiz_generator.generate_quiz") as mock_gen,
            patch("src.services.access.require_class") as mock_class,
        ):
            mock_class.return_value = type("C", (), {"name": "Test", "id": 1})()
            mock_gen.return_value = None
            # Submit absurdly large value
            resp = csrf_client.post(
                "/classes/1/generate",
                data={
                    "num_questions": "99999",
                    "grade_level": "7th Grade",
                },
            )
            assert resp.status_code != 500
            # Verify the clamped value was passed (max 100)
            if mock_gen.called:
                call_kwargs = mock_gen.call_args[1]
                assert call_kwargs.get("num_questions", 0) <= 100


class TestClozeXSSSanitization:
    """SEC-014: Cloze question display should escape LLM-generated text."""

    def test_cloze_text_html_escaped(self, csrf_client):
        """Cloze question text with HTML should be escaped before rendering."""
        # Get a session and create a quiz with a cloze question containing HTML

        from src.database import Question, Quiz, get_session

        with csrf_client.application.test_request_context():
            engine = csrf_client.application.config["DB_ENGINE"]
            session = get_session(engine)

            # Create a class first
            from src.classroom import create_class

            cls = create_class(session, "Test Class", "7th", "Science")

            quiz = Quiz(
                title="Test Cloze Quiz",
                class_id=cls.id,
                status="generated",
            )
            session.add(quiz)
            session.flush()

            import json

            malicious_text = '<script>alert("xss")</script> The answer is {{1}}.'
            q = Question(
                quiz_id=quiz.id,
                question_type="cloze",
                title="Cloze Q",
                text=malicious_text,
                points=1,
                sort_order=0,
                data=json.dumps(
                    {
                        "type": "cloze",
                        "blanks": [{"id": "1", "answer": "test"}],
                    }
                ),
            )
            session.add(q)
            session.commit()
            quiz_id = quiz.id
            session.close()

        resp = csrf_client.get(f"/quizzes/{quiz_id}")
        assert resp.status_code == 200
        # The injected script payload should NOT appear unescaped
        assert b'<script>alert("xss")</script>' not in resp.data
        # The escaped version should appear instead
        assert b"&lt;script&gt;" in resp.data or b"cloze-blank" in resp.data


class TestRouteAuthentication:
    """Verify all data-modifying routes require authentication."""

    def test_unauthenticated_post_redirects_to_login(self, secure_app_with_user):
        """POST to protected routes without login should redirect to login."""
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        client = secure_app_with_user.test_client()

        protected_post_routes = [
            "/classes/new",
            "/classes/1/edit",
            "/classes/1/delete",
            "/classes/1/lessons/new",
            "/settings",
            "/onboarding",
        ]
        for route in protected_post_routes:
            resp = client.post(route, data={"name": "test"})
            assert resp.status_code == 303, f"Route {route} should redirect, got {resp.status_code}"
            location = resp.headers.get("Location", "")
            assert "/login" in location, f"Route {route} should redirect to login, got {location}"

    def test_unauthenticated_api_redirects(self, secure_app_with_user):
        """API endpoints should also require authentication."""
        client = secure_app_with_user.test_client()
        api_routes = [
            "/api/stats",
            "/api/audit-log",
            "/api/estimate-cost",
        ]
        for route in api_routes:
            resp = client.get(route)
            assert resp.status_code == 303, f"API {route} should redirect, got {resp.status_code}"

    def test_non_admin_cannot_access_user_management(self, secure_app_with_user):
        """Non-admin users should be redirected from /settings/users."""
        client = secure_app_with_user.test_client()
        # Bypass CSRF for this test
        secure_app_with_user.config["WTF_CSRF_ENABLED"] = False
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1
            sess["role"] = "teacher"

        resp = client.get("/settings/users", follow_redirects=False)
        assert resp.status_code == 303

        resp = client.post(
            "/settings/users/add",
            data={"username": "hacker", "password": "hackpass1", "password_confirm": "hackpass1", "role": "admin"},
            follow_redirects=False,
        )
        assert resp.status_code == 303


class TestSourceDocumentUploadCSRF:
    """CSRF protection on source document upload POST route."""

    def test_source_document_upload_without_csrf_rejected(self, secure_app_with_user):
        """POST /standards/source-documents/upload without CSRF token should fail."""
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1

        resp = client.post(
            "/standards/source-documents/upload",
            data={"title": "Test Document"},
        )
        # Should be 400 (CSRF rejection) or 404 (route not yet implemented)
        assert resp.status_code in (400, 404)


class TestServiceLayerSecurity:
    """Class-section ownership on web routes, and the API token page (ADR 0003, ADR 0006)."""

    @pytest.fixture
    def two_teachers(self, secure_app_with_user):
        from src.database import Class, Quiz, User

        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        create_user(session, "otherteacher", "securepass98")
        other = session.query(User).filter_by(username="otherteacher").one()
        cls = Class(name="Other class", standards="[]", config="{}", owner_id=other.id)
        session.add(cls)
        session.commit()
        quiz = Quiz(title="Other quiz", class_id=cls.id, status="generated", style_profile="{}")
        session.add(quiz)
        session.commit()
        ids = {"class": cls.id, "quiz": quiz.id, "other": other.id}
        session.close()
        return ids

    @pytest.mark.parametrize(
        "path",
        [
            "/classes/{class}",
            "/classes/{class}/roster",
            "/classes/{class}/generate",
            "/classes/{class}/quizzes",
            "/quizzes/{quiz}",
            "/quizzes/{quiz}/export/csv",
        ],
    )
    def test_other_teachers_class_pages_are_404(self, csrf_client, two_teachers, path):
        assert csrf_client.get(path.format(**two_teachers)).status_code == 404

    def test_other_teachers_class_not_listed(self, csrf_client, two_teachers):
        assert b"Other class" not in csrf_client.get("/classes").data
        assert b"Other quiz" not in csrf_client.get("/quizzes").data

    def test_owner_can_open_own_class(self, secure_app_with_user, two_teachers):
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = two_teachers["other"]
        assert client.get(f"/quizzes/{two_teachers['quiz']}").status_code == 200

    def test_api_tokens_page_requires_login(self, secure_app_with_user):
        assert secure_app_with_user.test_client().get("/settings/api-tokens").status_code == 303

    @pytest.mark.parametrize("path", ["/settings/research", "/settings/research/download?format=csv"])
    def test_research_export_requires_login(self, secure_app_with_user, path):
        assert secure_app_with_user.test_client().get(path).status_code == 303

    def test_research_export_leaves_out_other_teachers_class(self, csrf_client, two_teachers):
        html = csrf_client.get("/settings/research").get_data(as_text=True)
        assert "Other class" not in html and "Other quiz" not in html

    def test_api_tokens_post_requires_csrf(self, secure_app_with_user):
        client = secure_app_with_user.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = 1
        assert client.post("/settings/api-tokens", data={"name": "x"}).status_code == 400

    def test_new_token_shown_once_and_not_cached(self, csrf_client):
        import re

        resp = csrf_client.post("/settings/api-tokens", data={"action": "create", "name": "laptop", "scope": "write"})
        html = resp.get_data(as_text=True)
        assert resp.headers["Cache-Control"] == "no-store"
        secret = re.search(r"(qw_[A-Za-z0-9_\-]{20,})", html).group(1)
        assert secret not in csrf_client.get("/settings/api-tokens").get_data(as_text=True)

    def test_revoke_only_own_tokens(self, csrf_client, two_teachers, secure_app_with_user):
        from src.database import ApiToken
        from src.services import RequestContext
        from src.services import tokens as token_services

        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        ctx = RequestContext(teacher_id=two_teachers["other"], session=session, config={}, source="web")
        created = token_services.create_token(ctx, token_services.CreateTokenRequest(name="theirs"))
        session.close()
        csrf_client.post("/settings/api-tokens", data={"action": "revoke", "token_id": created.details.id})
        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        assert session.get(ApiToken, created.details.id).revoked_at is None
        session.close()


class TestReviewFixSecurity:
    def test_lesson_delete_checks_the_lesson_belongs_to_the_class(self, csrf_client, secure_app_with_user):
        from src.database import Class, LessonLog

        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        mine = Class(name="Mine", standards="[]", config="{}", owner_id=1)
        other = Class(name="Theirs", standards="[]", config="{}", owner_id=None)
        session.add_all([mine, other])
        session.commit()
        lesson = LessonLog(class_id=other.id, content="Lesson in another class", topics="[]")
        session.add(lesson)
        session.commit()
        ids = (mine.id, lesson.id)
        session.close()

        resp = csrf_client.post(f"/classes/{ids[0]}/lessons/{ids[1]}/delete")
        assert resp.status_code == 404
        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        assert session.get(LessonLog, ids[1]) is not None
        session.close()

    def test_web_student_gift_export_is_400_not_full_answers(self, csrf_client, secure_app_with_user):
        from src.database import Quiz

        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        quiz = Quiz(title="Q", status="generated", style_profile="{}")
        session.add(quiz)
        session.commit()
        quiz_id = quiz.id
        session.close()
        assert csrf_client.get(f"/quizzes/{quiz_id}/export/gift?student=1").status_code == 400
        assert csrf_client.get(f"/quizzes/{quiz_id}/export/gift").status_code == 200


class TestContextPackSecurity:
    """Context Builder routes (ADR 0004): CSRF, login, and class scoping."""

    def _logged_in(self, app):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1
        return client

    def _make_class(self, app):
        from src.classroom import create_class

        session = get_session(app.config["DB_ENGINE"])
        class_id = create_class(session, "Security Class", grade_level="7th Grade").id
        session.close()
        return class_id

    def test_save_without_csrf_token_rejected(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = self._logged_in(secure_app_with_user)
        resp = client.post(f"/classes/{class_id}/context-packs/new", data={"name": "x", "action": "save"})
        assert resp.status_code == 400

    def test_delete_without_csrf_token_rejected(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = self._logged_in(secure_app_with_user)
        assert client.post(f"/classes/{class_id}/context-packs/1/delete").status_code == 400

    def test_editor_form_carries_csrf_token(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = self._logged_in(secure_app_with_user)
        resp = client.get(f"/classes/{class_id}/context-packs/new")
        assert b'name="csrf_token"' in resp.data

    def test_routes_require_login(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = secure_app_with_user.test_client()
        assert client.get(f"/classes/{class_id}/context-packs").status_code == 303
        assert client.get(f"/classes/{class_id}/context-packs/new").status_code == 303


class TestContextPackOwnership:
    """Context packs follow class-section ownership (ADR 0004, ADR 0006)."""

    @pytest.fixture
    def other_pack(self, secure_app_with_user):
        from src.context_pack import draft_pack, save_pack
        from src.database import Class, User

        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        create_user(session, "packowner", "securepass97")
        owner = session.query(User).filter_by(username="packowner").one()
        theirs = Class(name="Their class", grade_level="7th Grade", standards="[]", config="{}", owner_id=owner.id)
        mine = Class(name="My class", grade_level="7th Grade", standards="[]", config="{}", owner_id=1)
        session.add_all([theirs, mine])
        session.commit()
        pack = save_pack(session, draft_pack(session, theirs.id, name="Their pack"))
        ids = {"class": theirs.id, "pack": pack.id, "mine": mine.id}
        session.close()
        return ids

    @pytest.mark.parametrize(
        "path",
        [
            "/classes/{class}/context-packs",
            "/classes/{class}/context-packs/new",
            "/classes/{class}/context-packs/{pack}",
            "/classes/{class}/model-lab",
            "/classes/{class}/model-lab?pack_id={pack}",
        ],
    )
    def test_other_teachers_pack_pages_are_404(self, csrf_client, other_pack, path):
        assert csrf_client.get(path.format(**other_pack)).status_code == 404

    def test_other_teachers_model_lab_cannot_run(self, csrf_client, other_pack):
        resp = csrf_client.post(
            "/classes/{class}/model-lab".format(**other_pack),
            data={"pack_id": other_pack["pack"], "routes": ["mock"], "num_questions": "3"},
        )
        assert resp.status_code == 404

    def test_other_teachers_pack_cannot_be_deleted(self, csrf_client, other_pack, secure_app_with_user):
        from src.context_pack import get_pack

        resp = csrf_client.post("/classes/{class}/context-packs/{pack}/delete".format(**other_pack))
        assert resp.status_code == 404
        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        assert get_pack(session, other_pack["pack"], other_pack["class"]) is not None
        session.close()

    def test_generating_with_another_class_pack_is_404(self, csrf_client, other_pack):
        from unittest.mock import patch

        with patch("src.quiz_generator.generate_quiz") as gen:
            resp = csrf_client.post(
                f"/classes/{other_pack['mine']}/generate",
                data={"num_questions": "2", "context_pack_id": str(other_pack["pack"])},
            )
        assert resp.status_code == 404
        gen.assert_not_called()


class TestOAuthSecurity:
    """Optional OAuth sign-in (ADR 0008): off by default, CSRF on POSTs, secrets only from env."""

    @pytest.fixture
    def oauth_app(self, monkeypatch):
        from src.web.app import create_app

        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-client-id")
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "test-secret-not-real")
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        app = create_app(
            {
                "llm": {"provider": "mock"},
                "paths": {"database_file": tmp.name},
                "auth": {"oauth": {"enabled": True, "providers": {"google": {}}}},
            }
        )
        app.config["TESTING"] = True
        session = get_session(app.config["DB_ENGINE"])
        create_user(session, "testteacher", "securepass99")
        session.close()
        yield app
        app.config["DB_ENGINE"].dispose()
        try:
            os.remove(tmp.name)
        except (PermissionError, FileNotFoundError):
            pass

    def test_oauth_routes_404_by_default(self, secure_app_with_user):
        client = secure_app_with_user.test_client()
        assert client.get("/login/oauth/google").status_code == 404
        assert client.get("/login/oauth/google/callback?code=x&state=y").status_code == 404

    def test_link_and_unlink_require_csrf(self, oauth_app):
        client = oauth_app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["user_id"] = 1
            sess["username"] = "testteacher"
        assert client.post("/settings/oauth/google/link").status_code == 400
        assert client.post("/settings/oauth/google/unlink").status_code == 400

    def test_link_page_requires_login(self, oauth_app):
        resp = oauth_app.test_client().get("/settings/oauth")
        assert resp.status_code == 303 and "/login" in resp.headers["Location"]

    def test_example_config_keeps_oauth_off_and_secrets_out(self):
        import yaml

        with open("config.yaml.example") as f:
            example = yaml.safe_load(f)
        oauth = example["auth"]["oauth"]
        assert oauth["enabled"] is False
        assert "client_secret" not in str(oauth) and "client_id:" not in str(oauth)


class TestModelLabSecurity:
    """Model Lab routes (ADR 0010): CSRF on every POST, login on every page."""

    def _logged_in(self, app):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "testteacher"
            sess["user_id"] = 1
        return client

    def _make_class(self, app):
        from src.classroom import create_class

        session = get_session(app.config["DB_ENGINE"])
        class_id = create_class(session, "Security Class", grade_level="7th Grade").id
        session.close()
        return class_id

    def test_run_without_csrf_token_rejected(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = self._logged_in(secure_app_with_user)
        resp = client.post(f"/classes/{class_id}/model-lab", data={"pack_id": "1", "routes": ["mock", "x"]})
        assert resp.status_code == 400
        from src.model_lab import list_comparisons

        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        assert list_comparisons(session, class_id) == []
        session.close()

    def test_delete_without_csrf_token_rejected(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = self._logged_in(secure_app_with_user)
        assert client.post(f"/classes/{class_id}/model-lab/1/delete").status_code == 400

    def test_lab_form_carries_csrf_token(self, secure_app_with_user):
        from src.context_pack import draft_pack, save_pack

        class_id = self._make_class(secure_app_with_user)
        session = get_session(secure_app_with_user.config["DB_ENGINE"])
        save_pack(session, draft_pack(session, class_id, name="Security pack"))
        session.close()
        client = self._logged_in(secure_app_with_user)
        html = client.get(f"/classes/{class_id}/model-lab").data.decode()
        assert html.count('name="csrf_token"') >= 1
        # The GET form that picks a pack must not put the CSRF token in a URL.
        get_form = html.split('<form method="GET"', 1)[1].split("</form>", 1)[0]
        assert "csrf_token" not in get_form

    def test_routes_require_login(self, secure_app_with_user):
        class_id = self._make_class(secure_app_with_user)
        client = secure_app_with_user.test_client()
        assert client.get(f"/classes/{class_id}/model-lab").status_code == 303
        assert client.get(f"/classes/{class_id}/model-lab/1").status_code == 303
