"""Tests for the Model Lab (src/model_lab.py, ADR 0010).

Every model call is Mock or the ``fake_litellm`` fixture; nothing reaches a
real model. All classroom content is synthetic.
"""

import json
from types import SimpleNamespace

import pytest

from src.context_pack import ContextPack, ContextPiece, save_pack
from src.database import Class, GatewayUsage
from src.evaluation.checks import score_quiz
from src.model_gateway import local_model_problem as real_local_model_problem
from src.model_lab import (
    STATUS_BUDGET,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_REFUSED,
    STATUS_UNAVAILABLE,
    LabSettings,
    ModelLabError,
    check_request,
    delete_comparison,
    estimate,
    expectations,
    explain_differences,
    get_comparison,
    lab_routes,
    list_comparisons,
    plan,
    run_comparison,
    save_comparison,
    standard_keywords,
)

CLOUD = "cloud-test"
LOCAL = "local-test"

STANDARDS_TEXT = (
    "SCI.7.1: Cells are the basic unit of structure and function in living organisms.\n\n"
    "SCI.7.2: Photosynthesis converts light energy into chemical energy stored in glucose.\n\n"
    "SCI.7.9 (not in the standards database; only the code is known)"
)

QUESTIONS = [
    {
        "type": "mc",
        "text": "Which structure is the basic unit of living organisms?",
        "options": ["Cell", "Atom", "Organ", "Tissue"],
        "correct_index": 0,
        "points": 1,
        "cognitive_level": "Remember",
        "cognitive_framework": "blooms",
        "cognitive_level_number": 1,
    },
    {
        "type": "tf",
        "text": "Cells carry out the functions of living organisms.",
        "options": ["True", "False"],
        "correct_index": 0,
        "correct_answer": "True",
        "is_true": True,
        "points": 1,
        "cognitive_level": "Understand",
        "cognitive_framework": "blooms",
        "cognitive_level_number": 2,
    },
]


def _pack(class_id=None):
    return ContextPack(
        name="Cells unit",
        class_id=class_id,
        standard_codes=["SCI.7.1", "SCI.7.2", "SCI.7.9"],
        pieces=[
            ContextPiece("grade", "Grade: 7th Grade\nSubject: Science"),
            ContextPiece("standards", STANDARDS_TEXT),
            ContextPiece("taught", "Lessons in the last 30 days:\n- 2026-11-02: cell structure, organelles"),
            ContextPiece("class_needs", "About a third are English learners."),
            ContextPiece("teacher_notes", "Use the words cell membrane and nucleus."),
        ],
    )


def _config(db_path=None, **extra):
    cfg = {
        "llm": {
            "provider": "mock",
            "routes": {
                CLOUD: {"model": "openai/gpt-4o-mini", "policy": "standard", "api_key": "test-key-not-real"},
                LOCAL: {"model": "ollama_chat/qwen-test", "policy": "local", "api_base": "http://localhost:11434"},
            },
        },
    }
    if db_path:
        cfg["paths"] = {"database_file": db_path}
    cfg.update(extra)
    return cfg


def _reply(fake, questions=None, prompt_tokens=1000, completion_tokens=200):
    fake.reply = json.dumps(questions if questions is not None else QUESTIONS)
    fake.usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)


def _settings(**kw):
    base = {"num_questions": 2, "question_types": ["mc", "tf"], "cognitive_framework": "blooms"}
    base.update(kw)
    return LabSettings(**base)


# --- Routes and plan ---------------------------------------------------------------


class TestRoutes:
    def test_mock_first_and_config_routes_listed(self):
        rows = lab_routes(_config())
        names = [r["name"] for r in rows]
        assert names[0] == "mock"
        assert CLOUD in names and LOCAL in names
        assert all(r["allowed"] for r in rows)

    def test_refused_route_is_listed_not_hidden(self):
        cfg = _config(gateway={"task_policies": {"quiz_generation": "local"}})
        rows = {r["name"]: r for r in lab_routes(cfg)}
        assert CLOUD in rows
        assert rows[CLOUD]["allowed"] is False
        assert "may only use a local model" in rows[CLOUD]["refusal"]
        assert rows[LOCAL]["allowed"] is True
        assert rows["mock"]["allowed"] is True

    def test_route_missing_key_flagged(self, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        rows = {r["name"]: r for r in lab_routes(_config())}
        assert rows["cloud-gemini-flash"]["needs_key"] is True
        assert rows["cloud-gemini-flash"]["key_env"] == "GEMINI_API_KEY"

    def test_plan_shows_policy_and_estimates(self):
        result = plan(_config(), _pack(), _settings())
        rows = {r["name"]: r for r in result["routes"]}
        assert result["required_policy"] == "standard"
        assert rows["mock"]["estimate"]["cost_usd"] == 0.0
        assert rows[LOCAL]["estimate"]["cost_usd"] == 0.0
        assert rows[CLOUD]["estimate"]["cost_usd"] > 0
        assert rows[CLOUD]["policy"] == "standard"

    def test_critic_raises_estimate(self):
        row = next(r for r in lab_routes(_config()) if r["name"] == CLOUD)
        plain = estimate(_config(), _pack(), _settings(), row)
        with_critic = estimate(_config(), _pack(), _settings(critic=True), row)
        assert with_critic["cost_usd"] > plain["cost_usd"]

    def test_plan_without_pack(self):
        assert all(r["estimate"] is None for r in plan(_config(), None, _settings())["routes"])


class TestLocalAvailability:
    """Local Ollama routes are checked against /api/tags (mocked here; nothing is sent)."""

    @pytest.fixture
    def ollama(self, monkeypatch):
        """Restore the real check and answer /api/tags from ``state``."""
        import urllib.error

        state = {"models": ["qwen-test:latest"], "down": False, "calls": []}

        class _Resp:
            def __init__(self, body):
                self.body = body

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(url, timeout=None):
            state["calls"].append((url, timeout))
            if state["down"]:
                raise urllib.error.URLError("connection refused")
            return _Resp(json.dumps({"models": [{"name": n, "model": n} for n in state["models"]]}).encode())

        monkeypatch.setattr("src.model_gateway.local_model_problem", real_local_model_problem)
        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        return state

    def test_pulled_model_is_available(self, ollama):
        rows = {r["name"]: r for r in lab_routes(_config())}
        # "ollama_chat/qwen-test" has no tag, so it means qwen-test:latest, as in Ollama.
        assert rows[LOCAL]["local_problem"] is None
        assert ollama["calls"][0][0] == "http://localhost:11434/api/tags"
        assert ollama["calls"][0][1] <= 2

    def test_model_not_pulled_is_flagged(self, ollama):
        ollama["models"] = ["ornith-1.5-64k:latest"]
        rows = {r["name"]: r for r in lab_routes(_config())}
        assert rows[LOCAL]["local_problem"].startswith("Not installed")
        assert "ollama pull qwen-test" in rows[LOCAL]["local_problem"]
        # The tracked local-ollama route (llama3.1:8b) is not pulled either.
        assert rows["local-ollama"]["local_problem"].startswith("Not installed")
        assert rows["mock"]["local_problem"] is None
        assert rows[CLOUD]["local_problem"] is None

    def test_server_down_is_flagged(self, ollama):
        ollama["down"] = True
        rows = {r["name"]: r for r in lab_routes(_config())}
        assert rows[LOCAL]["local_problem"].startswith("Not running")
        assert "http://localhost:11434" in rows[LOCAL]["local_problem"]

    def test_each_server_asked_once_per_request(self, ollama):
        cache = {}
        plan(_config(), _pack(), _settings(), probe_cache=cache)
        check_request(_config(), ["mock", LOCAL], _settings(), cache)
        lab_routes(_config(), cache)
        # LOCAL and the tracked local-ollama route share one server: one call in all.
        assert len(ollama["calls"]) == 1

    def test_refused_local_route_is_not_probed(self, ollama):
        cfg = _config()
        cfg["llm"]["routes"] = {CLOUD: cfg["llm"]["routes"][CLOUD]}
        cfg["gateway"] = {"task_policies": {"quiz_generation": "local"}}
        lab_routes(cfg)
        assert len(ollama["calls"]) == 1  # only the tracked local-ollama route, which is allowed

    def test_not_installed_route_is_not_run(self, ollama, fake_litellm):
        ollama["models"] = []
        result = run_comparison(_config(), _pack(), ["mock", LOCAL], _settings())
        local = result["routes"][1]
        assert local["status"] == STATUS_UNAVAILABLE
        assert local["message"].startswith("Not installed")
        assert fake_litellm.calls == []
        assert len(ollama["calls"]) == 1


class TestRequestValidation:
    @pytest.mark.parametrize(
        "routes, expected",
        [
            (["mock"], "Pick 2 or 3 routes"),
            (["mock", LOCAL, CLOUD, "local-ollama"], "Pick 2 or 3 routes"),
            (["mock", "mock"], "only once"),
            (["mock", "nope"], "Unknown route"),
        ],
    )
    def test_bad_routes(self, routes, expected):
        assert any(expected in p for p in check_request(_config(), routes, _settings()))

    @pytest.mark.parametrize(
        "kw, expected",
        [
            ({"num_questions": 0}, "between 1 and 20"),
            ({"num_questions": 21}, "between 1 and 20"),
            ({"question_types": []}, "at least one question type"),
            ({"question_types": ["haiku"]}, "Unknown question type"),
            ({"cognitive_framework": "vibes"}, "Cognitive framework"),
            ({"difficulty": 9}, "Difficulty"),
        ],
    )
    def test_bad_settings(self, kw, expected):
        assert any(expected in p for p in _settings(**kw).problems())

    def test_run_refuses_invalid_request(self):
        with pytest.raises(ModelLabError):
            run_comparison(_config(), _pack(), ["mock"], _settings())


# --- Expectations ------------------------------------------------------------------


class TestExpectations:
    def test_keywords_come_from_standard_text(self):
        keywords, unchecked = standard_keywords(_pack())
        assert "cells" in keywords["SCI.7.1"]
        assert "photo" in keywords["SCI.7.2"]
        assert unchecked == ["SCI.7.9"]

    def test_code_prefix_does_not_match_longer_code(self):
        pack = _pack()
        pack.standard_codes = ["SCI.7.1", "SCI.7.10"]
        pack.piece("standards").text = "SCI.7.10: Volcanoes erupt magma.\n\nSCI.7.1: Cells are living units."
        keywords, _ = standard_keywords(pack)
        assert "volca" in keywords["SCI.7.10"]
        assert "volca" not in keywords["SCI.7.1"]
        assert "cells" in keywords["SCI.7.1"]

    def test_excluded_standards_piece_unchecked(self):
        pack = _pack()
        pack.piece("standards").included = False
        keywords, unchecked = standard_keywords(pack)
        assert keywords == {}
        assert unchecked == ["SCI.7.1", "SCI.7.2", "SCI.7.9"]

    def test_grounding_passage_is_the_pack(self):
        pack = _pack()
        exp = expectations(pack, _settings(), "7th Grade")
        assert exp["passage"] == pack.render()
        assert exp["standards"] == ["SCI.7.1", "SCI.7.2"]
        assert exp["grade_band"] == "7th Grade"


# --- Running ---------------------------------------------------------------------


class TestRunComparison:
    def test_metrics_match_harness(self, fake_litellm):
        _reply(fake_litellm)
        pack = _pack()
        settings = _settings()
        result = run_comparison(_config(), pack, [LOCAL, CLOUD], settings, grade_level="7th Grade")
        for route in result["routes"]:
            assert route["status"] == STATUS_OK
            # The harness scores the generator's normalized questions, exactly as the lab stores them.
            expected = score_quiz(route["questions"], **expectations(pack, settings, "7th Grade"))
            assert route["metrics"] == expected.metrics
            assert route["details"]["reading_grade"] == expected.details["reading_grade"]
            assert route["details"]["standards_covered"] == expected.details["standards_covered"]
        assert result["routes"][0]["details"]["standards_covered"] == {"SCI.7.1": True, "SCI.7.2": False}
        assert result["routes"][0]["metrics"]["answer_key_valid_rate"] == 1.0
        assert result["routes"][0]["metrics"]["standard_coverage"] == 0.5

    def test_every_call_goes_through_gateway_with_quiz_task(self, fake_litellm, monkeypatch):
        import src.llm_provider as llm

        tasks = []
        real = llm.get_provider

        def spy(config, web_mode=False, task="general", teacher_id=None):
            tasks.append(task)
            return real(config, web_mode=web_mode, task=task, teacher_id=teacher_id)

        monkeypatch.setattr(llm, "get_provider", spy)
        _reply(fake_litellm)
        run_comparison(_config(), _pack(), ["mock", CLOUD], _settings())
        assert tasks == ["quiz_generation", "quiz_generation"]
        assert len(fake_litellm.calls) == 1
        assert fake_litellm.last["model"] == "openai/gpt-4o-mini"

    def test_privacy_guard_runs_on_lab_requests(self, fake_litellm, db_session):
        from src.privacy_terms import add_never_send

        session, db_path = db_session
        add_never_send(session, "Lantern Hollow")
        pack = _pack()
        pack.piece("teacher_notes").text = "We visited Lantern Hollow on the field trip."
        _reply(fake_litellm)
        result = run_comparison(_config(db_path), pack, ["mock", CLOUD], _settings())
        sent = json.dumps(fake_litellm.last["messages"])
        assert "Lantern Hollow" not in sent
        assert result["routes"][1]["privacy_redactions"]["total"] >= 1

    def test_refused_route_shown_as_refused_and_nothing_sent(self, fake_litellm):
        _reply(fake_litellm)
        cfg = _config(gateway={"task_policies": {"quiz_generation": "local"}})
        result = run_comparison(cfg, _pack(), [LOCAL, CLOUD], _settings())
        local, cloud = result["routes"]
        assert local["status"] == STATUS_OK
        assert cloud["status"] == STATUS_REFUSED
        assert "local" in cloud["message"]
        assert cloud["questions"] == [] and cloud["metrics"] == {}
        assert all(c["model"] != "openai/gpt-4o-mini" for c in fake_litellm.calls)
        assert result["required_policy"] == "local"
        assert any("was not run" in n and "Route B" in n for n in result["notes"])

    def test_budget_stop(self, fake_litellm, db_session):
        session, db_path = db_session
        session.add(
            GatewayUsage(
                user_id=7,
                route=CLOUD,
                model="openai/gpt-4o-mini",
                policy="standard",
                task="quiz_generation",
                cost_usd=5.0,
            )
        )
        session.commit()
        _reply(fake_litellm)
        cfg = _config(db_path, gateway={"default_monthly_cap_usd": 5.0})
        result = run_comparison(cfg, _pack(), ["mock", CLOUD], _settings(), teacher_id=7)
        mock, cloud = result["routes"]
        assert mock["status"] == STATUS_OK
        assert cloud["status"] == STATUS_BUDGET
        assert "budget" in cloud["message"]
        assert fake_litellm.calls == []
        assert any("stopped by your monthly budget" in n for n in result["notes"])

    def test_budget_reached_mid_comparison_stops_later_route(self, fake_litellm, db_session):
        session, db_path = db_session
        _reply(fake_litellm, prompt_tokens=2_000_000, completion_tokens=0)  # ~$0.30 at the default price
        cfg = _config(
            db_path,
            gateway={"default_monthly_cap_usd": 0.25},
            llm={
                **_config()["llm"],
                "routes": {
                    **_config()["llm"]["routes"],
                    "cloud-two": {"model": "openai/gpt-4o", "policy": "standard", "api_key": "test-key-not-real"},
                },
            },
        )
        result = run_comparison(cfg, _pack(), [CLOUD, "cloud-two"], _settings(), teacher_id=3)
        assert result["routes"][0]["status"] == STATUS_OK
        assert result["routes"][0]["cost_source"] == "ledger"
        assert result["routes"][0]["cost_usd"] > 0
        assert result["routes"][1]["status"] == STATUS_BUDGET
        assert len(fake_litellm.calls) == 1

    def test_cost_from_ledger_and_latency(self, fake_litellm, db_session):
        _, db_path = db_session
        _reply(fake_litellm)
        result = run_comparison(_config(db_path), _pack(), ["mock", CLOUD], _settings())
        mock, cloud = result["routes"]
        assert mock["cost_usd"] == 0.0 and mock["cost_source"] == "free"
        assert cloud["cost_source"] == "ledger"
        assert cloud["cost_usd"] > 0
        assert cloud["input_tokens"] == 1000 and cloud["output_tokens"] == 200
        assert cloud["latency_seconds"] >= 0

    def test_cost_estimated_without_ledger(self, fake_litellm):
        _reply(fake_litellm)
        cloud = run_comparison(_config(), _pack(), ["mock", CLOUD], _settings())["routes"][1]
        assert cloud["cost_source"] == "estimate"
        assert cloud["cost_usd"] > 0

    def test_missing_key_is_unavailable(self, monkeypatch, fake_litellm):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        result = run_comparison(_config(), _pack(), ["mock", "cloud-gemini-flash"], _settings())
        assert result["routes"][1]["status"] == STATUS_UNAVAILABLE
        assert "GEMINI_API_KEY" in result["routes"][1]["message"]
        assert fake_litellm.calls == []

    def test_provider_error_recorded_and_other_route_runs(self, fake_litellm):
        fake_litellm.error = RuntimeError("connection refused")
        result = run_comparison(_config(), _pack(), [CLOUD, "mock"], _settings())
        assert result["routes"][0]["status"] == STATUS_ERROR
        assert result["routes"][0]["message"]
        assert result["routes"][1]["status"] == STATUS_OK

    def test_mock_run_is_repeatable(self, fake_litellm):
        _reply(fake_litellm)
        a = run_comparison(_config(), _pack(), ["mock", LOCAL], _settings(), grade_level="7th Grade")
        b = run_comparison(_config(), _pack(), ["mock", LOCAL], _settings(), grade_level="7th Grade")
        assert a["routes"][0]["questions"] == b["routes"][0]["questions"]

    def test_critic_score_optional(self, fake_litellm):
        _reply(fake_litellm)
        without = run_comparison(_config(), _pack(), ["mock", CLOUD], _settings())
        assert all(r["critic"] is None for r in without["routes"])
        with_critic = run_comparison(_config(), _pack(), ["mock", CLOUD], _settings(critic=True))
        assert all(r["critic"] is not None for r in with_critic["routes"])

    def test_result_holds_no_prompt_text(self, fake_litellm):
        _reply(fake_litellm)
        pack = _pack()
        result = run_comparison(_config(), pack, ["mock", CLOUD], _settings())
        blob = json.dumps(result)
        assert "About a third are English learners" not in blob
        assert "Use the words cell membrane" not in blob
        assert result["pack"]["name"] == "Cells unit"


# --- Notes -------------------------------------------------------------------------


def _route(letter, label, *, grade=7.0, metrics=None, details=None, **kw):
    m = {
        "answer_key_valid_rate": 1.0,
        "type_compliance_rate": 1.0,
        "reading_level_ok": 1.0,
        "cognitive_tag_rate": 1.0,
        "cognitive_distribution_match": 1.0,
        "grounding_rate": 1.0,
    }
    m.update(metrics or {})
    d = {"question_count": 5, "reading_grade": grade, "duplicate_pairs": [], "standards_covered": {}}
    d.update(details or {})
    base = {
        "letter": letter,
        "label": label,
        "status": STATUS_OK,
        "policy": "standard",
        "free": False,
        "mock": False,
        "metrics": m,
        "details": d,
        "cost_usd": 0.0,
        "cost_source": "ledger",
        "latency_seconds": 5.0,
        "critic": None,
        "message": None,
    }
    base.update(kw)
    return base


SETTINGS = {"num_questions": 5, "question_types": ["mc"], "cognitive_framework": "blooms"}


class TestNotes:
    def test_reading_level_gap(self):
        notes = explain_differences([_route("A", "Local", grade=6.8), _route("B", "Cloud", grade=9.1)], SETTINGS)
        assert any(
            n.startswith("Route B (Cloud)'s questions read about 2 grades higher than Route A (Local)'s") for n in notes
        )
        assert any("grade 9.1 vs 6.8" in n for n in notes)

    def test_small_reading_gap_not_mentioned(self):
        notes = explain_differences([_route("A", "X", grade=7.0), _route("B", "Y", grade=7.6)], SETTINGS)
        assert not any("grades higher" in n or "grade higher" in n for n in notes)

    def test_reading_above_class(self):
        routes = [_route("A", "X", grade=11.2, metrics={"reading_level_ok": 0.0}), _route("B", "Y")]
        notes = explain_differences(routes, SETTINGS, grade_band="7th Grade")
        assert any("Route A (X)'s wording reads at grade 11.2, above this class (grade 7" in n for n in notes)

    def test_answer_keys_types_count_and_duplicates(self):
        routes = [
            _route(
                "A",
                "X",
                metrics={"answer_key_valid_rate": 0.6, "type_compliance_rate": 0.8},
                details={"question_count": 5, "duplicate_pairs": [[0, 3]]},
            ),
            _route("B", "Y", details={"question_count": 3}),
        ]
        notes = explain_differences(routes, SETTINGS)
        assert "Route A (X): 2 of 5 questions have a structure or answer-key problem" in " ".join(notes)
        assert any(n == "Route A (X) used question types you did not ask for in 1 of 5 questions." for n in notes)
        assert any("Route A (X) repeated itself: 1 question nearly duplicate" in n for n in notes)
        assert any(n == "Route B (Y) wrote 3 questions; you asked for 5." for n in notes)

    def test_standard_missed(self):
        routes = [
            _route("A", "X", details={"standards_covered": {"SCI.7.1": True, "SCI.7.2": True}}),
            _route("B", "Y", details={"standards_covered": {"SCI.7.1": True, "SCI.7.2": False}}),
        ]
        notes = explain_differences(routes, SETTINGS)
        assert any(n.startswith("Route B (Y)'s questions never use the key words of SCI.7.2") for n in notes)
        assert not any(n.startswith("Route A (X)'s questions never") for n in notes)

    def test_cognitive_levels(self):
        routes = [
            _route("A", "X", details={"cognitive_levels": {"1": 4, "2": 1}}, metrics={"cognitive_tag_rate": 0.6}),
            _route("B", "Y", details={"cognitive_levels": {"3": 3, "4": 2}}),
        ]
        notes = explain_differences(routes, SETTINGS)
        assert any(
            "Route B (Y) aimed at higher Bloom's levels than Route A (X) (average level 3.4 vs 1.2)" in n for n in notes
        )
        assert any(n == "Route A (X) did not label the Bloom's level of 2 of 5 questions." for n in notes)

    def test_grounding(self):
        notes = explain_differences([_route("A", "X", metrics={"grounding_rate": 0.4}), _route("B", "Y")], SETTINGS)
        assert any(n.startswith("3 of Route A (X)'s 5 questions share almost no vocabulary") for n in notes)

    def test_cost_and_latency(self):
        routes = [
            _route("A", "Ollama", free=True, cost_source="free", latency_seconds=42.0),
            _route("B", "Cloud", cost_usd=0.0123, latency_seconds=3.0),
        ]
        notes = explain_differences(routes, SETTINGS)
        assert any(
            n.startswith("Cost: Route A (Ollama) $0") and "Route B (Cloud) $0.0123 (recorded by the gateway)" in n
            for n in notes
        )
        assert any(
            n.startswith("Route A (Ollama) took 42.0 s, about 14 times as long as Route B (Cloud) (3.0 s)")
            for n in notes
        )

    def test_critic_gap(self):
        routes = [
            _route("A", "X", critic={"status": "APPROVED", "question_pass_rate": 1.0}),
            _route("B", "Y", critic={"status": "REJECTED", "question_pass_rate": 0.4}),
        ]
        notes = explain_differences(routes, SETTINGS)
        assert any("passed more of Route A (X)'s questions (100%) than Route B (Y)'s (40%)" in n for n in notes)

    def test_not_run_routes(self):
        routes = [
            _route("A", "X"),
            _route("B", "Y", status=STATUS_REFUSED, metrics={}, details={}),
            _route("C", "Z", status=STATUS_UNAVAILABLE, metrics={}, details={}, message="Add a key."),
        ]
        notes = explain_differences(routes, SETTINGS)
        assert any(n.startswith("Route B (Y) was not run. Its data policy is standard") for n in notes)
        assert "Route C (Z) did not produce a quiz: Add a key." in notes
        assert "Only one route produced a quiz, so there is nothing to compare side by side." in notes

    def test_empty_quiz_is_not_counted_as_produced(self):
        routes = [_route("A", "X"), _route("B", "Y", details={"question_count": 0})]
        notes = explain_differences(routes, SETTINGS)
        assert "Route B (Y) returned no usable questions." in notes
        assert "Only one route produced a quiz, so there is nothing to compare side by side." in notes

    def test_skipped_critic_not_compared(self):
        routes = [
            _route("A", "X", critic={"status": "APPROVED", "question_pass_rate": 1.0}),
            _route("B", "Y", critic={"status": "SKIPPED", "question_pass_rate": 0.0}),
        ]
        assert not any("reviewing model" in n for n in explain_differences(routes, SETTINGS))

    def test_settings_from_dict_parses_critic_strings(self):
        assert LabSettings.from_dict({"critic": "false"}).critic is False
        assert LabSettings.from_dict({"critic": "1"}).critic is True
        assert LabSettings.from_dict({"critic": True}).critic is True

    def test_always_ends_with_honesty_caveats(self):
        notes = explain_differences([_route("A", "X"), _route("B", "Y")], SETTINGS)
        assert notes[-2].startswith("Each route ran once.")
        assert notes[-1].startswith("These are rule-based checks, not a judgment of quality")

    def test_mock_caveat(self):
        notes = explain_differences([_route("A", "Mock", mock=True, free=True), _route("B", "Y")], SETTINGS)
        assert any(n.startswith("Mock returns canned sample questions") for n in notes)

    def test_notes_are_deterministic(self):
        routes = [_route("A", "X", grade=6.0, metrics={"grounding_rate": 0.2}), _route("B", "Y", grade=10.0)]
        assert explain_differences(routes, SETTINGS) == explain_differences(routes, SETTINGS)


# --- Storage -----------------------------------------------------------------------


class TestStorage:
    def _two_classes(self, session):
        a = Class(name="Period 1", grade_level="7th Grade", subject="Science")
        b = Class(name="Period 2", grade_level="7th Grade", subject="Science")
        session.add_all([a, b])
        session.commit()
        return a.id, b.id

    def test_save_list_get_delete(self, db_session, fake_litellm):
        _reply(fake_litellm)
        session, db_path = db_session
        a, _ = self._two_classes(session)
        pack = save_pack(session, _pack(class_id=a))
        result = run_comparison(_config(db_path), pack, ["mock", LOCAL], _settings())
        cid = save_comparison(session, a, result, pack_id=pack.id, user_id=None)
        rows = list_comparisons(session, a)
        assert [r["id"] for r in rows] == [cid]
        assert rows[0]["pack_name"] == "Cells unit"
        assert [r["letter"] for r in rows[0]["routes"]] == ["A", "B"]
        saved = get_comparison(session, cid, a)
        assert saved["notes"] == result["notes"]
        assert saved["context_pack_id"] == pack.id
        assert delete_comparison(session, cid, a) is True
        assert get_comparison(session, cid, a) is None

    def test_class_isolation(self, db_session, fake_litellm):
        _reply(fake_litellm)
        session, db_path = db_session
        a, b = self._two_classes(session)
        result = run_comparison(_config(db_path), _pack(class_id=a), ["mock", LOCAL], _settings())
        cid = save_comparison(session, a, result, pack_id=None, user_id=None)
        assert get_comparison(session, cid, b) is None
        assert list_comparisons(session, b) == []
        assert delete_comparison(session, cid, b) is False
        assert get_comparison(session, cid, a) is not None

    def test_pack_from_other_class_refused(self, db_session, fake_litellm):
        _reply(fake_litellm)
        session, db_path = db_session
        a, b = self._two_classes(session)
        pack = save_pack(session, _pack(class_id=a))
        result = run_comparison(_config(db_path), pack, ["mock", LOCAL], _settings())
        with pytest.raises(ModelLabError):
            save_comparison(session, b, result, pack_id=pack.id, user_id=None)

    def test_unknown_class_refused(self, db_session):
        session, _ = db_session
        with pytest.raises(ModelLabError):
            save_comparison(session, 999, {"routes": []}, pack_id=None, user_id=None)

    def test_deleting_class_removes_comparisons(self, db_session, fake_litellm):
        _reply(fake_litellm)
        from src.database import ModelLabComparison

        session, db_path = db_session
        a, _ = self._two_classes(session)
        result = run_comparison(_config(db_path), _pack(class_id=a), ["mock", LOCAL], _settings())
        save_comparison(session, a, result, pack_id=None, user_id=None)
        session.delete(session.get(Class, a))
        session.commit()
        assert session.query(ModelLabComparison).count() == 0
