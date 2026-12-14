"""Web tests for the Model Lab routes (classes blueprint, ADR 0010).

Seed data comes from the ``flask_app`` fixture: "Test Class" (id 1) and
"Empty Class" (id 2). Mock routes only; all data is synthetic.
"""

import pytest

from src.context_pack import draft_pack, save_pack
from src.model_lab import get_comparison, list_comparisons


def _session(app):
    from src.web.blueprints.helpers import _get_session

    return _get_session()


@pytest.fixture
def pack_id(flask_app):
    with flask_app.app_context():
        session = _session(flask_app)
        return save_pack(session, draft_pack(session, 1, name="Lab pack")).id


@pytest.fixture
def other_pack_id(flask_app):
    with flask_app.app_context():
        session = _session(flask_app)
        return save_pack(session, draft_pack(session, 2, name="Other class pack")).id


@pytest.fixture
def lab_app(flask_app):
    """Add a second free route so two Mock-safe routes exist, and keep Ollama out of reach."""
    flask_app.config["APP_CONFIG"]["llm"]["routes"] = {
        "local-test": {"model": "ollama_chat/qwen-test", "policy": "local", "api_base": "http://localhost:11434"},
        "cloud-test": {"model": "openai/gpt-4o-mini", "policy": "standard", "api_key": "test-key-not-real"},
    }
    return flask_app


def _run(client, pack, routes=("mock", "cloud-test"), **extra):
    data = {"pack_id": str(pack), "routes": list(routes), "num_questions": "3", "question_types": ["mc", "tf"]}
    data.update(extra)
    return client.post("/classes/1/model-lab", data=data)


class TestPages:
    def test_lab_page_lists_routes_with_policy_and_estimate(self, flask_client, lab_app, pack_id):
        html = flask_client.get("/classes/1/model-lab").data.decode()
        assert "Model Lab for Test Class" in html
        assert "Lab pack" in html
        assert "cloud-test" in html and "local-test" in html and "mock" in html
        assert "policy-standard" in html and "policy-local" in html
        assert "$0 (free)" in html
        assert "Estimated cost per run" in html

    def test_other_class_pack_id_in_query_falls_back(self, flask_client, lab_app, pack_id, other_pack_id):
        resp = flask_client.get(f"/classes/1/model-lab?pack_id={other_pack_id}")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "Lab pack" in html
        assert "Other class pack" not in html

    def test_page_without_packs_explains(self, flask_client):
        html = flask_client.get("/classes/1/model-lab").data.decode()
        assert "no saved context packs yet" in html

    def test_refused_route_shown_disabled(self, flask_client, lab_app, pack_id):
        lab_app.config["APP_CONFIG"]["gateway"] = {"task_policies": {"quiz_generation": "local"}}
        html = flask_client.get("/classes/1/model-lab").data.decode()
        assert "Refused by data policy." in html
        import re

        checkbox = re.search(r'<input type="checkbox" name="routes" value="cloud-test"[^>]*>', html).group(0)
        assert "disabled" in checkbox
        local = re.search(r'<input type="checkbox" name="routes" value="local-test"[^>]*>', html).group(0)
        assert "disabled" not in local

    def test_route_without_key_disabled(self, flask_client, lab_app, pack_id, monkeypatch):
        import re

        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        html = flask_client.get("/classes/1/model-lab").data.decode()
        box = re.search(r'<input type="checkbox" name="routes" value="cloud-gemini-flash"[^>]*>', html).group(0)
        assert "disabled" in box
        assert "Not set up" in html

    def test_local_model_not_pulled_shown_disabled_and_not_preselected(
        self, flask_client, lab_app, pack_id, monkeypatch
    ):
        import re

        from src.model_gateway import local_model_problem

        def fake_problem(route, cache=None):
            # Ollama answers, but only local-test's model is pulled (no real HTTP call).
            if route.prefix not in ("ollama", "ollama_chat"):
                return None
            return None if route.name == "local-test" else "Not installed: run `ollama pull llama3.1:8b`."

        assert local_model_problem  # the real check exists; its HTTP side is tested in test_model_lab.py
        monkeypatch.setattr("src.model_gateway.local_model_problem", fake_problem)
        html = flask_client.get("/classes/1/model-lab").data.decode()
        missing = re.search(r'<input type="checkbox" name="routes" value="local-ollama"[^>]*>', html).group(0)
        assert "disabled" in missing and "checked" not in missing
        assert "Not installed: run" in html
        pulled = re.search(r'<input type="checkbox" name="routes" value="local-test"[^>]*>', html).group(0)
        # Free routes are preselected first, so the default comparison is Mock + local-test.
        assert "disabled" not in pulled and "checked" in pulled
        cloud = re.search(r'<input type="checkbox" name="routes" value="cloud-test"[^>]*>', html).group(0)
        assert "checked" not in cloud

    def test_estimates_follow_question_count(self, flask_client, lab_app, pack_id):
        html = flask_client.get(f"/classes/1/model-lab?pack_id={pack_id}&num_questions=12&critic=1").data.decode()
        assert "12 questions per model, Critic on" in html
        assert 'name="num_questions" value="12"' in html

    def test_class_detail_links_to_lab(self, flask_client):
        assert b"/classes/1/model-lab" in flask_client.get("/classes/1").data

    def test_unknown_class_404(self, flask_client):
        assert flask_client.get("/classes/999/model-lab").status_code == 404
        assert flask_client.get("/classes/999/model-lab/1").status_code == 404

    @pytest.mark.parametrize("url", ["/classes/1/model-lab", "/classes/1/model-lab/1"])
    def test_login_required(self, anon_flask_client, url):
        assert anon_flask_client.get(url).status_code == 303

    def test_login_required_for_run_and_delete(self, anon_flask_client):
        assert anon_flask_client.post("/classes/1/model-lab", data={}).status_code == 303
        assert anon_flask_client.post("/classes/1/model-lab/1/delete").status_code == 303


class TestRun:
    def test_run_saves_and_shows_comparison(self, flask_client, lab_app, pack_id, fake_litellm):
        fake_litellm.reply = '[{"type": "mc", "text": "Which part of a cell holds DNA?", "options": ["Nucleus", "Wall", "Membrane", "Vacuole"], "correct_index": 0, "points": 1}]'
        resp = _run(flask_client, pack_id)
        assert resp.status_code == 303
        location = resp.headers["Location"]
        assert "/classes/1/model-lab/" in location
        html = flask_client.get(location).data.decode()
        assert "Why the outputs differ" in html
        assert "Which part of a cell holds DNA?" in html
        assert "Route A: Mock" in html and "Route B: cloud-test" in html
        assert "These are rule-based checks" in html
        with lab_app.app_context():
            rows = list_comparisons(_session(lab_app), 1)
        assert len(rows) == 1 and rows[0]["pack_name"] == "Lab pack"

    def test_refused_route_shown_as_refused_in_result(self, flask_client, lab_app, pack_id, fake_litellm):
        lab_app.config["APP_CONFIG"]["gateway"] = {"task_policies": {"quiz_generation": "local"}}
        resp = _run(flask_client, pack_id)
        html = flask_client.get(resp.headers["Location"]).data.decode()
        assert "Refused by data policy" in html
        assert "was not run" in html
        assert fake_litellm.calls == []

    def test_one_route_rejected(self, flask_client, lab_app, pack_id):
        resp = _run(flask_client, pack_id, routes=("mock",))
        assert resp.status_code == 400
        assert b"Pick 2 or 3 routes" in resp.data

    def test_missing_pack_rejected(self, flask_client, lab_app):
        resp = flask_client.post("/classes/1/model-lab", data={"routes": ["mock", "local-test"]})
        assert resp.status_code == 400
        assert b"Choose a saved context pack" in resp.data

    def test_bad_question_count_rejected(self, flask_client, lab_app, pack_id):
        resp = _run(flask_client, pack_id, num_questions="99")
        assert resp.status_code == 400
        assert b"between 1 and 20" in resp.data


class TestOwnershipAndIsolation:
    def test_pack_from_other_class_refused(self, flask_client, lab_app, other_pack_id, fake_litellm):
        resp = _run(flask_client, other_pack_id)
        assert resp.status_code == 400
        assert fake_litellm.calls == []
        with lab_app.app_context():
            assert list_comparisons(_session(lab_app), 1) == []
            assert list_comparisons(_session(lab_app), 2) == []

    def test_comparison_not_reachable_through_other_class(self, flask_client, lab_app, pack_id, fake_litellm):
        location = _run(flask_client, pack_id).headers["Location"]
        cid = int(location.rstrip("/").rsplit("/", 1)[-1])
        assert flask_client.get(f"/classes/2/model-lab/{cid}").status_code == 404
        assert flask_client.post(f"/classes/2/model-lab/{cid}/delete").status_code == 404
        with lab_app.app_context():
            assert get_comparison(_session(lab_app), cid, 1) is not None
        assert b"No saved comparisons yet." in flask_client.get("/classes/2/model-lab").data

    def test_delete(self, flask_client, lab_app, pack_id, fake_litellm):
        location = _run(flask_client, pack_id).headers["Location"]
        cid = int(location.rstrip("/").rsplit("/", 1)[-1])
        resp = flask_client.post(f"/classes/1/model-lab/{cid}/delete")
        assert resp.status_code == 303
        assert flask_client.get(f"/classes/1/model-lab/{cid}").status_code == 404

    def test_records_the_teacher(self, flask_app, lab_app, pack_id, fake_litellm):
        from src.database import ModelLabComparison

        with flask_app.test_client() as client:
            with client.session_transaction() as sess:
                sess["logged_in"] = True
                sess["username"] = "teacher"
                sess["user_id"] = 42
            _run(client, pack_id)
        with lab_app.app_context():
            assert _session(lab_app).query(ModelLabComparison).one().user_id == 42
