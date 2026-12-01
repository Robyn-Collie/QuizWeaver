"""Web tests for the Context Builder routes (classes blueprint, ADR 0004).

Seed data comes from the ``flask_app`` fixture: "Test Class" (id 1) and
"Empty Class" (id 2). All data is synthetic.
"""

import json

import pytest

from src.context_pack import PIECE_ORDER, draft_pack, get_pack, list_packs, save_pack
from src.database import LessonPlan, Quiz
from src.privacy_terms import set_roster


def _session(app):
    from src.web.blueprints.helpers import _get_session

    return _get_session()


def _form(name="Cells unit", needs="About a third are English learners.", action="save", **extra):
    data = {"name": name, "standard_codes": "SOL 7.1", "action": action}
    for kind in PIECE_ORDER:
        data[f"text_{kind}"] = ""
        data[f"include_{kind}"] = "1"
    data["text_grade"] = "Grade: 7th Grade\nSubject: Science"
    data["text_class_needs"] = needs
    data.update(extra)
    return data


@pytest.fixture
def saved_pack(flask_app):
    """A pack saved for class 1."""
    with flask_app.app_context():
        session = _session(flask_app)
        return save_pack(session, draft_pack(session, 1, name="Class one pack")).id


class TestPages:
    def test_list_page(self, flask_client, saved_pack):
        resp = flask_client.get("/classes/1/context-packs")
        assert resp.status_code == 200
        assert b"Class one pack" in resp.data

    def test_new_page_drafts_from_class_data(self, flask_client):
        resp = flask_client.get("/classes/1/context-packs/new")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "Why the model needs this" in html
        assert "SOL 7.1" in html
        assert "tokens" in html
        assert "Exactly what the model receives" in html

    def test_mock_meter_shows_zero_cost(self, flask_client):
        html = flask_client.get("/classes/1/context-packs/new").data.decode()
        assert "$0.00000 per request" in html

    def test_class_detail_links_to_packs(self, flask_client):
        assert b"/classes/1/context-packs" in flask_client.get("/classes/1").data

    def test_unknown_class_404(self, flask_client):
        assert flask_client.get("/classes/999/context-packs").status_code == 404
        assert flask_client.get("/classes/999/context-packs/new").status_code == 404

    @pytest.mark.parametrize(
        "url",
        ["/classes/1/context-packs", "/classes/1/context-packs/new", "/classes/1/context-packs/1"],
    )
    def test_login_required(self, anon_flask_client, url):
        assert anon_flask_client.get(url).status_code == 303


class TestSaveAndPreview:
    def test_save_creates_pack(self, flask_client, flask_app):
        resp = flask_client.post("/classes/1/context-packs/new", data=_form())
        assert resp.status_code == 303
        with flask_app.app_context():
            packs = list_packs(_session(flask_app), 1)
        assert [p.name for p in packs] == ["Cells unit"]
        assert packs[0].standard_codes == ["SOL 7.1"]

    def test_preview_does_not_save(self, flask_client, flask_app):
        resp = flask_client.post("/classes/1/context-packs/new", data=_form(action="preview"))
        assert resp.status_code == 200
        with flask_app.app_context():
            assert list_packs(_session(flask_app), 1) == []

    def test_preview_shows_redacted_text(self, flask_client, flask_app):
        with flask_app.app_context():
            set_roster(_session(flask_app), 1, ["Avery Quill"])
        resp = flask_client.post(
            "/classes/1/context-packs/new", data=_form(action="preview", text_teacher_notes="Avery Quill leads")
        )
        html = resp.data.decode()
        assert "Student A leads" in html
        assert "can&#39;t be saved yet" in html or "can't be saved yet" in html

    def test_per_student_needs_refused(self, flask_client, flask_app):
        resp = flask_client.post("/classes/1/context-packs/new", data=_form(needs="One student needs a scribe."))
        assert resp.status_code == 400
        assert b"describes a single student" in resp.data
        with flask_app.app_context():
            assert list_packs(_session(flask_app), 1) == []

    def test_roster_name_refused_and_not_echoed_in_problems(self, flask_client, flask_app):
        with flask_app.app_context():
            set_roster(_session(flask_app), 1, ["Avery Quill"])
        resp = flask_client.post(
            "/classes/1/context-packs/new", data=_form(text_teacher_notes="Seat Avery Quill up front")
        )
        assert resp.status_code == 400
        problems = resp.data.decode().split('id="pack-problems"')[1].split("</div>")[0]
        assert "Avery" not in problems

    def test_excluded_piece_saved_as_excluded(self, flask_client, flask_app):
        data = _form(text_teacher_notes="Keep this out")
        del data["include_teacher_notes"]
        flask_client.post("/classes/1/context-packs/new", data=data)
        with flask_app.app_context():
            pack = list_packs(_session(flask_app), 1)[0]
        assert pack.piece("teacher_notes").included is False
        assert "Keep this out" not in pack.render()

    def test_refresh_reloads_class_data_keeps_teacher_text(self, flask_client):
        data = _form(action="refresh", text_teacher_notes="Mine")
        html = flask_client.post("/classes/1/context-packs/new", data=data).data.decode()
        assert "Mine" in html
        assert "SOL 7.1" in html

    def test_edit_existing(self, flask_client, flask_app, saved_pack):
        resp = flask_client.post(f"/classes/1/context-packs/{saved_pack}", data=_form(name="Renamed"))
        assert resp.status_code == 303
        with flask_app.app_context():
            assert get_pack(_session(flask_app), saved_pack, 1).name == "Renamed"

    def test_delete(self, flask_client, flask_app, saved_pack):
        resp = flask_client.post(f"/classes/1/context-packs/{saved_pack}/delete")
        assert resp.status_code == 303
        with flask_app.app_context():
            assert list_packs(_session(flask_app), 1) == []


class TestClassIsolation:
    def test_pack_not_reachable_through_other_class(self, flask_client, saved_pack):
        assert flask_client.get(f"/classes/2/context-packs/{saved_pack}").status_code == 404

    def test_cannot_edit_through_other_class(self, flask_client, flask_app, saved_pack):
        resp = flask_client.post(f"/classes/2/context-packs/{saved_pack}", data=_form(name="Hijacked"))
        assert resp.status_code == 404
        with flask_app.app_context():
            assert get_pack(_session(flask_app), saved_pack, 1).name == "Class one pack"

    def test_cannot_delete_through_other_class(self, flask_client, flask_app, saved_pack):
        assert flask_client.post(f"/classes/2/context-packs/{saved_pack}/delete").status_code == 404
        with flask_app.app_context():
            assert get_pack(_session(flask_app), saved_pack, 1) is not None

    def test_other_class_list_is_empty(self, flask_client, saved_pack):
        assert b"Class one pack" not in flask_client.get("/classes/2/context-packs").data

    def test_quiz_form_lists_only_this_class_packs(self, flask_client, saved_pack):
        assert b"Class one pack" in flask_client.get("/classes/1/generate").data
        assert b"Class one pack" not in flask_client.get("/classes/2/generate").data

    def test_quiz_generation_with_other_class_pack_refused(self, flask_client, flask_app, saved_pack):
        before = None
        with flask_app.app_context():
            before = _session(flask_app).query(Quiz).count()
        resp = flask_client.post("/classes/2/generate", data={"num_questions": "2", "context_pack_id": str(saved_pack)})
        assert resp.status_code == 404
        with flask_app.app_context():
            assert _session(flask_app).query(Quiz).count() == before

    def test_lesson_plan_with_other_class_pack_refused(self, flask_client, saved_pack):
        resp = flask_client.post(
            "/lesson-plans/generate", data={"class_id": "2", "topics": "cells", "context_pack_id": str(saved_pack)}
        )
        assert resp.status_code == 400
        assert b"not found for this class" in resp.data


class TestGenerationWithPack:
    def test_quiz_generation_uses_pack_and_shows_glass_box(self, flask_client, flask_app, saved_pack):
        resp = flask_client.post(
            "/classes/1/generate",
            data={"num_questions": "2", "context_pack_id": str(saved_pack), "question_types": ["mc"]},
        )
        assert resp.status_code == 303
        detail = flask_client.get(resp.headers["Location"]).data.decode()
        assert 'id="context-pack-used"' in detail
        assert "Class one pack" in detail
        with flask_app.app_context():
            quiz = _session(flask_app).query(Quiz).order_by(Quiz.id.desc()).first()
            assert json.loads(quiz.generation_metadata)["prompt_summary"]["context_pack"]["id"] == saved_pack

    def test_quiz_generation_without_pack_unchanged(self, flask_client):
        resp = flask_client.post("/classes/1/generate", data={"num_questions": "2"})
        assert resp.status_code == 303
        assert b'id="context-pack-used"' not in flask_client.get(resp.headers["Location"]).data

    def test_lesson_plan_generation_uses_pack(self, flask_client, flask_app, saved_pack):
        resp = flask_client.post(
            "/lesson-plans/generate", data={"class_id": "1", "topics": "cells", "context_pack_id": str(saved_pack)}
        )
        assert resp.status_code == 303
        detail = flask_client.get(resp.headers["Location"]).data.decode()
        assert 'id="context-pack-used"' in detail
        with flask_app.app_context():
            plan = _session(flask_app).query(LessonPlan).order_by(LessonPlan.id.desc()).first()
            assert json.loads(plan.generation_metadata)["context_pack"]["name"] == "Class one pack"

    def test_lesson_plan_form_lists_packs(self, flask_client, saved_pack):
        assert b"Test Class: Class one pack" in flask_client.get("/lesson-plans/generate").data


class TestMalformedPackId:
    def test_non_numeric_pack_id_refused_for_quiz(self, flask_client):
        resp = flask_client.post("/classes/1/generate", data={"num_questions": "2", "context_pack_id": "abc"})
        assert resp.status_code == 404

    def test_non_numeric_pack_id_refused_for_lesson_plan(self, flask_client):
        resp = flask_client.post(
            "/lesson-plans/generate", data={"class_id": "1", "topics": "cells", "context_pack_id": "abc"}
        )
        assert resp.status_code == 400
