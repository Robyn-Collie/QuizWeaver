"""Tests for the evaluation harness (src/evaluation, ADR 0005).

No test reaches a real model: Mock, or the ``litellm.completion`` boundary
replaced by a recorder.
"""

import json
import random
from pathlib import Path

import pytest
import yaml

from src.evaluation import checks
from src.evaluation import results as store
from src.evaluation.checks import DETERMINISTIC_METRICS, HARD_METRICS, score_quiz
from src.evaluation.runner import build_config, prompt_version, run_eval
from src.evaluation.sets import EvalSetError, content_hash, list_sets, load_set

COMMITTED_SETS = ["ms-science-classic-texts", "ela-literature-6-8", "us-founding-texts-6-8"]

PASSAGE = (
    "Every body perseveres in its state of rest, or of uniform motion in a right line, "
    "unless it is compelled to change that state by forces impressed thereon. Projectiles "
    "persevere in their motions, so far as they are not retarded by the resistance of the air."
)


def good_quiz():
    """Four valid questions that match the default expectations below."""
    return [
        {
            "type": "mc",
            "text": "What keeps a body at rest according to the passage?",
            "options": ["No force acts on it", "Air", "Heat", "Light"],
            "correct_index": 0,
            "correct_answer": "No force acts on it",
            "points": 1,
            "cognitive_level": "Remember",
            "cognitive_framework": "blooms",
            "cognitive_level_number": 1,
        },
        {
            "type": "tf",
            "text": "Projectiles keep moving unless air slows them.",
            "is_true": True,
            "correct_answer": "True",
            "points": 1,
            "cognitive_level": "Understand",
            "cognitive_framework": "blooms",
            "cognitive_level_number": 2,
        },
        {
            "type": "short_answer",
            "text": "A ball rolls on ice. What force could change its uniform motion?",
            "expected_answer": "Friction or another impressed force",
            "points": 1,
            "cognitive_level": "Apply",
            "cognitive_framework": "blooms",
            "cognitive_level_number": 3,
        },
        {
            "type": "mc",
            "text": "Why does a thrown stone slow down in the passage's terms?",
            "options": ["Resistance of the air", "It wants to rest", "Its state is rest", "Light pushes it"],
            "correct_index": 0,
            "points": 1,
            "cognitive_level": "Analyze",
            "cognitive_framework": "blooms",
            "cognitive_level_number": 4,
        },
    ]


EXPECT = {
    "num_questions": 4,
    "question_types": ["mc", "tf", "short_answer"],
    "grade_band": "6-8",
    "standards": ["MS-PS2-2"],
    "coverage_keywords": {"MS-PS2-2": ["force", "motion"]},
    "cognitive_framework": "blooms",
    "cognitive_distribution": {1: 1, 2: 1, 3: 1, 4: 1},
    "passage": PASSAGE,
}


# --- Deterministic checks ------------------------------------------------------------


class TestScoreQuiz:
    def test_good_quiz_passes_every_check(self):
        score = score_quiz(good_quiz(), **EXPECT)
        assert score.passed
        assert set(score.metrics) == set(DETERMINISTIC_METRICS)
        assert all(v == 1.0 for v in score.metrics.values()), score.metrics

    def test_scoring_is_pure_and_repeatable(self):
        quiz = good_quiz()
        before = json.dumps(quiz, sort_keys=True)
        first = score_quiz(quiz, **EXPECT)
        second = score_quiz(quiz, **EXPECT)
        assert first.metrics == second.metrics
        assert json.dumps(quiz, sort_keys=True) == before  # input not modified

    def test_empty_or_missing_output_scores_zero(self):
        for questions in (None, [], ["not a dict"]):
            score = score_quiz(questions, **EXPECT)
            assert not score.passed
            assert score.metrics["parse_ok"] == 0.0
            assert score.metrics["schema_valid_rate"] == 0.0

    def test_wrong_count_fails(self):
        score = score_quiz(good_quiz()[:3], **EXPECT)
        assert score.metrics["count_match"] == 0.0
        assert "count_match" in score.failed_checks

    def test_disallowed_type_fails_type_compliance_only(self):
        quiz = good_quiz()
        quiz[1] = {**quiz[1], "type": "essay"}
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["type_compliance_rate"] == 0.75
        assert score.metrics["schema_valid_rate"] == 1.0  # still a well-formed question

    def test_unknown_type_name_is_a_schema_failure(self):
        quiz = good_quiz()
        quiz[0] = {**quiz[0], "type": "multiple_choice"}
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["schema_valid_rate"] == 0.75
        assert any("Unrecognised type" in i for i in score.details["issues"])

    def test_answer_key_out_of_bounds_fails(self):
        quiz = good_quiz()
        quiz[0] = {**quiz[0], "correct_index": 9}
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["schema_valid_rate"] == 0.75
        assert score.metrics["answer_key_valid_rate"] == 0.75

    def test_answer_text_disagreeing_with_index_fails_answer_key(self):
        quiz = good_quiz()
        quiz[0] = {**quiz[0], "correct_answer": "Heat"}
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["schema_valid_rate"] == 1.0
        assert score.metrics["answer_key_valid_rate"] == 0.75

    def test_repeated_options_make_key_ambiguous(self):
        quiz = good_quiz()
        quiz[3] = {**quiz[3], "options": ["Resistance of the air", "resistance of the air", "Heat", "Light"]}
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["answer_key_valid_rate"] == 0.75

    def test_tf_contradiction_fails_answer_key(self):
        quiz = good_quiz()
        quiz[1] = {**quiz[1], "correct_answer": "False"}
        assert score_quiz(quiz, **EXPECT).metrics["answer_key_valid_rate"] == 0.75

    def test_near_duplicate_stems_are_caught(self):
        quiz = good_quiz()
        quiz[3] = {**quiz[0], "text": "What keeps a body at rest according to this passage?"}
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["duplicate_free_rate"] == 0.75
        assert score.details["duplicate_pairs"] == [(0, 3)]

    def test_reading_level_above_band_fails(self):
        quiz = good_quiz()
        long_word = "Notwithstanding the characteristically indeterminate electromagnetic considerations"
        for q in quiz:
            q["text"] = long_word + " " + q["text"]
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["reading_level_ok"] == 0.0
        assert score.details["reading_grade"] > 10

    def test_grade_band_parsing(self):
        assert checks.grade_band_top("6-8") == 8
        assert checks.grade_band_top("9-12") == 12
        assert checks.grade_band_top("K-2") == 2
        assert checks.grade_band_top("none") is None

    def test_standard_coverage_uses_case_keywords(self):
        expect = {**EXPECT, "coverage_keywords": {"MS-PS2-2": ["photosynthesis"]}}
        score = score_quiz(good_quiz(), **expect)
        assert score.metrics["standard_coverage"] == 0.0
        assert score.details["standards_covered"] == {"MS-PS2-2": False}

    def test_cognitive_distribution_mismatch(self):
        quiz = good_quiz()
        for q in quiz:
            q["cognitive_level"], q["cognitive_level_number"] = "Remember", 1
        score = score_quiz(quiz, **EXPECT)
        assert score.metrics["cognitive_tag_rate"] == 1.0
        assert score.metrics["cognitive_distribution_match"] == 0.25

    def test_untagged_questions_lower_tag_rate(self):
        quiz = good_quiz()
        for key in ("cognitive_level", "cognitive_level_number", "cognitive_framework"):
            quiz[0].pop(key)
        assert score_quiz(quiz, **EXPECT).metrics["cognitive_tag_rate"] == 0.75

    def test_wrong_framework_tag_does_not_count(self):
        quiz = good_quiz()
        quiz[0]["cognitive_framework"] = "dok"
        assert score_quiz(quiz, **EXPECT).metrics["cognitive_tag_rate"] == 0.75

    def test_dok_levels_by_name(self):
        quiz = good_quiz()
        for q, name in zip(quiz, ["Recall", "Skill/Concept", "Skill/Concept", "Strategic Thinking"], strict=True):
            q.pop("cognitive_level_number")
            q["cognitive_framework"] = "dok"
            q["cognitive_level"] = name
        expect = {**EXPECT, "cognitive_framework": "dok", "cognitive_distribution": {1: 1, 2: 2, 3: 1}}
        score = score_quiz(quiz, **expect)
        assert score.metrics["cognitive_tag_rate"] == 1.0
        assert score.metrics["cognitive_distribution_match"] == 1.0

    def test_off_topic_questions_are_not_grounded(self):
        quiz = good_quiz()
        quiz[2] = {**quiz[2], "text": "Name the capital city of France.", "expected_answer": "Paris"}
        assert score_quiz(quiz, **EXPECT).metrics["grounding_rate"] == 0.75

    def test_soft_metrics_do_not_fail_a_case(self):
        expect = {**EXPECT, "coverage_keywords": {"MS-PS2-2": ["nothing-matches"]}}
        score = score_quiz(good_quiz(), **expect)
        assert score.metrics["standard_coverage"] == 0.0
        assert score.passed  # coverage is gated for regressions, not a hard failure

    def test_non_question_items_count_as_broken_questions(self):
        score = score_quiz(good_quiz() + ["garbage"], **EXPECT)
        assert score.metrics["parse_ok"] == 1.0
        assert score.metrics["count_match"] == 0.0
        assert score.metrics["schema_valid_rate"] == 0.8
        assert not score.passed

    def test_numbers_distinguish_stems(self):
        quiz = good_quiz()
        quiz[0] = {**quiz[0], "text": "What is 2 + 2 in the passage?"}
        quiz[3] = {**quiz[3], "text": "What is 5 + 7 in the passage?"}
        assert score_quiz(quiz, **EXPECT).metrics["duplicate_free_rate"] == 1.0

    def test_kindergarten_and_missing_bands(self):
        assert checks.grade_band_top("K") == 0
        assert score_quiz(good_quiz(), **{**EXPECT, "grade_band": ""}).metrics["reading_level_ok"] == 1.0

    def test_keywords_match_at_word_start(self):
        quiz = good_quiz()
        expect = {**EXPECT, "coverage_keywords": {"MS-PS2-2": ["cel"]}}
        quiz[0] = {**quiz[0], "options": ["Cancel it", "Air", "Heat", "Light"], "correct_answer": "Cancel it"}
        assert score_quiz(quiz, **expect).metrics["standard_coverage"] == 0.0
        expect = {**EXPECT, "coverage_keywords": {"MS-PS2-2": ["projectile"]}}
        assert score_quiz(quiz, **expect).metrics["standard_coverage"] == 1.0

    def test_framework_name_case_and_boolean_levels(self):
        quiz = good_quiz()
        quiz[0]["cognitive_framework"] = "Blooms"
        assert score_quiz(quiz, **{**EXPECT, "cognitive_framework": "BLOOMS"}).metrics["cognitive_tag_rate"] == 1.0
        quiz[1] = {**quiz[1], "cognitive_level_number": True}
        quiz[1].pop("cognitive_level")
        assert score_quiz(quiz, **EXPECT).metrics["cognitive_tag_rate"] == 0.75

    def test_hard_metrics_are_a_subset(self):
        assert set(HARD_METRICS) < set(DETERMINISTIC_METRICS)


# --- Eval sets -----------------------------------------------------------------------


class TestCommittedSets:
    def test_committed_sets_are_listed(self):
        names = {s["name"] for s in list_sets()}
        assert set(COMMITTED_SETS) <= names

    @pytest.mark.parametrize("name", COMMITTED_SETS)
    def test_set_loads_with_sources_and_known_standards(self, name):
        s = load_set(name)
        assert 5 <= len(s.cases) <= 12
        for case in s.cases:
            assert case.passage.strip()
            assert case.source["url"].startswith("https://")
            assert "public domain" in case.source["licence"].lower()
            assert case.source.get("year")
            assert case.standards
            for code in case.standards:
                assert code in s.standards
                assert case.coverage_keywords.get(code), f"{case.id}: no coverage keywords for {code}"
            assert case.num_questions >= 1
            assert case.grade_band

    @pytest.mark.parametrize("name", COMMITTED_SETS)
    def test_sets_hold_no_contact_details(self, name):
        from src.privacy_guard import PrivacyGuard

        guard = PrivacyGuard()
        for case in load_set(name).cases:
            _, session = guard.redact_parts([case.passage])
            assert not session.summary().get("total"), f"{case.id}: privacy guard redacted {session.summary()}"

    def test_unknown_set_is_an_error(self):
        with pytest.raises(EvalSetError, match="No eval set"):
            load_set("no-such-set")

    def test_unknown_version_is_an_error(self):
        with pytest.raises(EvalSetError, match="no v99"):
            load_set(COMMITTED_SETS[0], 99)

    def test_content_hash_ignores_line_endings_and_key_order(self):
        assert content_hash({"a": "x\ny", "b": 1}) == content_hash({"b": 1, "a": "x\ny"})


def write_set(root: Path, name="tiny", version=1, cases=None, **top):
    folder = root / name / f"v{version}"
    folder.mkdir(parents=True)
    doc = {
        "name": name,
        "version": version,
        "title": "Tiny",
        "standard_set": "ngss",
        "defaults": {
            "grade_level": "7th Grade",
            "grade_band": "6-8",
            "num_questions": 4,
            "question_types": ["mc", "tf", "short_answer"],
            "cognitive_framework": "blooms",
            "cognitive_distribution": {1: 1, 2: 1, 3: 1, 4: 1},
        },
        "cases": cases
        if cases is not None
        else [
            {
                "id": "newton",
                "title": "Newton",
                "standards": ["MS-PS2-2"],
                "coverage_keywords": {"MS-PS2-2": ["force", "motion"]},
                "source": {"url": "https://example.org/newton", "licence": "Public domain", "year": 1846},
                "passage": PASSAGE,
            }
        ],
        **top,
    }
    (folder / "set.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return root


class TestSetValidation:
    def test_missing_source_url_is_refused(self, tmp_path):
        case = {"id": "x", "standards": [], "passage": "Text.", "source": {"licence": "Public domain"}}
        write_set(tmp_path, cases=[case])
        with pytest.raises(EvalSetError, match="source.url"):
            load_set("tiny", sets_dir=tmp_path)

    def test_unknown_standard_is_refused(self, tmp_path):
        case = {
            "id": "x",
            "standards": ["NOT-A-CODE"],
            "passage": "Text.",
            "source": {"url": "https://example.org", "licence": "Public domain"},
        }
        write_set(tmp_path, cases=[case])
        with pytest.raises(EvalSetError, match="NOT-A-CODE"):
            load_set("tiny", sets_dir=tmp_path)

    def test_repeated_case_id_is_refused(self, tmp_path):
        case = {"id": "x", "passage": "Text.", "source": {"url": "https://e.org", "licence": "PD"}}
        write_set(tmp_path, cases=[case, dict(case)])
        with pytest.raises(EvalSetError, match="repeated id"):
            load_set("tiny", sets_dir=tmp_path)

    def test_name_inside_file_must_match_folder(self, tmp_path):
        write_set(tmp_path)
        path = tmp_path / "tiny" / "v1" / "set.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace("name: tiny", "name: other"), encoding="utf-8")
        with pytest.raises(EvalSetError, match="name/version"):
            load_set("tiny", sets_dir=tmp_path)

    def test_standards_need_coverage_keywords(self, tmp_path):
        case = {
            "id": "x",
            "standards": ["MS-PS2-2"],
            "passage": "Text.",
            "source": {"url": "https://e.org", "licence": "PD"},
        }
        write_set(tmp_path, cases=[case])
        with pytest.raises(EvalSetError, match="coverage_keywords"):
            load_set("tiny", sets_dir=tmp_path)

    def test_unknown_framework_is_refused(self, tmp_path):
        write_set(tmp_path)
        path = tmp_path / "tiny" / "v1" / "set.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace("blooms", "solo"), encoding="utf-8")
        with pytest.raises(EvalSetError, match="cognitive_framework"):
            load_set("tiny", sets_dir=tmp_path)

    def test_non_mapping_file_is_refused(self, tmp_path):
        folder = tmp_path / "tiny" / "v1"
        folder.mkdir(parents=True)
        (folder / "set.yaml").write_text("- just\n- a list\n", encoding="utf-8")
        with pytest.raises(EvalSetError, match="mapping"):
            load_set("tiny", sets_dir=tmp_path)

    def test_dates_and_int_keys_hash(self, tmp_path):
        import datetime

        assert content_hash({"created": datetime.date(2026, 11, 30), "d": {1: 1}})
        write_set(tmp_path, created=datetime.date(2026, 11, 30))
        assert load_set("tiny", sets_dir=tmp_path).content_hash

    def test_cases_do_not_share_default_lists(self, tmp_path):
        cases = [{"id": i, "passage": "Text.", "source": {"url": "https://e.org", "licence": "PD"}} for i in "ab"]
        s = load_set("tiny", sets_dir=write_set(tmp_path, cases=cases))
        assert s.cases[0].question_types is not s.cases[1].question_types

    def test_latest_version_is_default(self, tmp_path):
        write_set(tmp_path, version=1)
        write_set(tmp_path, version=2)
        assert load_set("tiny", sets_dir=tmp_path).version == 2
        assert load_set("tiny", 1, sets_dir=tmp_path).version == 1


# --- Runner ----------------------------------------------------------------------------


CONFIG = {"paths": {"database_file": "does-not-exist.db"}, "llm": {"provider": "mock"}}


class TestBuildConfig:
    def test_mock_route(self):
        cfg = build_config({"llm": {"route": "local-ollama", "provider": "gemini"}}, "mock")
        assert cfg["llm"]["provider"] == "mock"
        assert "route" not in cfg["llm"]

    def test_unknown_route_is_an_error(self):
        with pytest.raises(ValueError, match="Unknown model route"):
            build_config({}, "no-such-route")

    def test_model_override_keeps_policy(self):
        cfg = build_config({}, "local-ollama", model="ollama_chat/qwen3:8b", settings={"temperature": 0.2})
        route = cfg["llm"]["routes"]["local-ollama"]
        assert route["model"] == "ollama_chat/qwen3:8b"
        assert route["policy"] == "local"
        assert route["temperature"] == 0.2

    def test_override_cannot_make_a_cloud_model_local(self):
        from src.llm_provider import get_provider

        cfg = build_config({}, "local-ollama", model="anthropic/claude-sonnet")
        with pytest.raises(ValueError, match="cannot be tagged local"):
            get_provider(cfg, web_mode=True, task="evaluation")

    def test_settings_cannot_change_policy_or_address(self):
        for bad in ({"policy": "local"}, {"api_base": "https://elsewhere.example"}, {"model": "x"}):
            with pytest.raises(ValueError, match="not allowed"):
                build_config({}, "cloud-gemini-flash", settings=bad)

    def test_mock_route_takes_no_overrides(self):
        with pytest.raises(ValueError):
            build_config({}, "mock", model="x")

    def test_base_config_not_modified(self):
        base = {"llm": {"provider": "gemini"}}
        build_config(base, "mock")
        assert base == {"llm": {"provider": "gemini"}}


class TestRunner:
    def test_mock_run_is_repeatable(self):
        s = load_set("ms-science-classic-texts")
        a = run_eval(CONFIG, s, route="mock", progress=None)
        b = run_eval(CONFIG, s, route="mock", progress=None)
        assert a["metrics"] == b["metrics"]
        assert [c["questions"] for c in a["cases"]] == [c["questions"] for c in b["cases"]]

    def test_mock_run_restores_global_random_state(self):
        random.seed(12345)
        expected = random.random()
        random.seed(12345)
        run_eval(CONFIG, load_set("ela-literature-6-8"), route="mock", limit=2, progress=None)
        assert random.random() == expected

    def test_result_records_what_was_run(self):
        s = load_set("ms-science-classic-texts")
        r = run_eval(CONFIG, s, route="mock", limit=2, progress=None)
        assert r["set"] == {
            "name": s.name,
            "version": s.version,
            "hash": s.content_hash,
            "cases_total": len(s.cases),
            "cases_run": 2,
        }
        assert r["route"]["name"] == "mock"
        assert r["task"] == "evaluation"
        assert r["prompt_version"]["hash"] == prompt_version()["hash"]
        assert "prompts/generator_prompt.txt" in r["prompt_version"]["files"]
        assert set(r["metrics"]) == set(DETERMINISTIC_METRICS)

    def test_case_filter(self):
        r = run_eval(CONFIG, load_set("ela-literature-6-8"), route="mock", case_ids=["dickinson-hope"], progress=None)
        assert [c["id"] for c in r["cases"]] == ["dickinson-hope"]
        with pytest.raises(ValueError, match="Unknown case"):
            run_eval(CONFIG, load_set("ela-literature-6-8"), route="mock", case_ids=["nope"], progress=None)

    def test_limit_must_be_positive(self):
        with pytest.raises(ValueError, match="at least 1"):
            run_eval(CONFIG, load_set("ela-literature-6-8"), route="mock", limit=0, progress=None)

    def test_unparseable_reply_is_kept_for_review(self, tmp_path, fake_litellm):
        fake_litellm.reply = "Sorry, I cannot help with that."
        s = load_set("tiny", sets_dir=write_set(tmp_path))
        r = run_eval(CONFIG, s, route="local-ollama", progress=None)
        assert r["cases"][0]["questions"] == []
        assert r["cases"][0]["reply_preview"].startswith("Sorry")

    def test_local_route_goes_through_gateway_with_evaluation_task(self, tmp_path, fake_litellm):
        fake_litellm.reply = json.dumps(good_quiz())
        s = load_set("tiny", sets_dir=write_set(tmp_path))
        r = run_eval(CONFIG, s, route="local-ollama", model="ollama_chat/test-model", progress=None)
        assert len(fake_litellm.calls) == 1
        assert fake_litellm.last["model"] == "ollama_chat/test-model"
        assert PASSAGE[:40] in json.dumps(fake_litellm.last["messages"])
        assert r["route"]["policy"] == "local"
        assert r["cases"][0]["deterministic_pass"] is True
        assert r["metrics"]["deterministic_pass"] == 1.0

    def test_privacy_guard_runs_on_eval_prompts(self, tmp_path, fake_litellm):
        fake_litellm.reply = json.dumps(good_quiz())
        case = {
            "id": "contact",
            "standards": ["MS-PS2-2"],
            "coverage_keywords": {"MS-PS2-2": ["force"]},
            "source": {"url": "https://example.org", "licence": "Public domain"},
            "passage": PASSAGE + " Write to someone@example.com for details.",
        }
        s = load_set("tiny", sets_dir=write_set(tmp_path, cases=[case]))
        r = run_eval(CONFIG, s, route="local-ollama", progress=None)
        assert "someone@example.com" not in json.dumps(fake_litellm.last["messages"])
        assert r["cases"][0]["privacy_redactions"]

    def test_evaluation_task_follows_tightened_policy(self, tmp_path):
        from src.llm_provider import RoutePolicyError

        config = {**CONFIG, "gateway": {"task_policies": {"evaluation": "local"}}}
        s = load_set("tiny", sets_dir=write_set(tmp_path))
        with pytest.raises(RoutePolicyError):
            run_eval(config, s, route="cloud-gemini-flash", web_mode=True, progress=None)

    def test_provider_errors_are_recorded_and_run_stops(self, tmp_path, fake_litellm):
        cases = [
            {
                "id": f"c{i}",
                "standards": [],
                "source": {"url": "https://example.org", "licence": "Public domain"},
                "passage": PASSAGE,
            }
            for i in range(4)
        ]
        fake_litellm.error = ConnectionError("connection refused")
        s = load_set("tiny", sets_dir=write_set(tmp_path, cases=cases))
        r = run_eval({**CONFIG, "llm": {"num_retries": 0}}, s, route="local-ollama", progress=None)
        assert r["set"]["cases_run"] == 2
        assert r["aborted"]
        assert r["cases"][0]["error"]
        assert r["metrics"]["parse_ok"] == 0.0


class SequencedLiteLLM:
    """Generator reply first, critic reply second, for every case."""

    def __init__(self, generator_reply, critic_reply):
        self.replies = [generator_reply, critic_reply]
        self.calls = []

    def __call__(self, **kwargs):
        from types import SimpleNamespace

        reply = self.replies[len(self.calls) % 2]
        self.calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))], usage=None)


def critic_reply(verdict):
    return json.dumps({"questions": [{"index": i, "verdict": verdict, "issues": []} for i in range(4)]})


class TestCriticStage:
    def run(self, tmp_path, monkeypatch, quiz, verdict):
        fake = SequencedLiteLLM(json.dumps(quiz), critic_reply(verdict))
        monkeypatch.setattr("litellm.completion", fake)
        s = load_set("tiny", sets_dir=write_set(tmp_path))
        return run_eval(CONFIG, s, route="local-ollama", critic=True, progress=None), fake

    def test_critic_approval_never_rescues_a_deterministic_failure(self, tmp_path, monkeypatch):
        quiz = good_quiz()[:3]  # wrong count: a deterministic failure
        r, fake = self.run(tmp_path, monkeypatch, quiz, "PASS")
        case = r["cases"][0]
        assert case["critic"]["status"] == "APPROVED"
        assert case["deterministic_pass"] is False
        assert case["final_pass"] == 0.0

    def test_critic_can_fail_a_deterministic_pass(self, tmp_path, monkeypatch):
        r, _ = self.run(tmp_path, monkeypatch, good_quiz(), "FAIL")
        case = r["cases"][0]
        assert case["deterministic_pass"] is True
        assert case["final_pass"] == 0.0
        assert r["metrics"]["deterministic_pass"] == 1.0  # critic never edits deterministic metrics

    def test_both_stages_pass(self, tmp_path, monkeypatch):
        r, fake = self.run(tmp_path, monkeypatch, good_quiz(), "PASS")
        assert len(fake.calls) == 2
        assert r["cases"][0]["final_pass"] == 1.0
        assert r["metrics"]["critic_question_pass_rate"] == 1.0
        assert r["metrics"]["final_pass"] == 1.0

    def test_cases_without_valid_questions_count_against_the_critic(self, tmp_path, monkeypatch):
        r, fake = self.run(tmp_path, monkeypatch, [{"type": "mc"}], "PASS")
        assert len(fake.calls) == 1  # the critic had nothing to review
        assert r["cases"][0]["critic"]["status"] == "SKIPPED"
        assert r["metrics"]["critic_question_pass_rate"] == 0.0
        assert r["metrics"]["final_pass"] == 0.0

    def test_critic_metrics_are_not_gated(self, tmp_path, monkeypatch):
        r, _ = self.run(tmp_path, monkeypatch, good_quiz(), "PASS")
        baseline = store.make_baseline(r)
        assert "final_pass" not in baseline["metrics"]
        assert "critic_question_pass_rate" not in baseline["metrics"]


# --- Results store and gate --------------------------------------------------------------


def mock_result(limit=None):
    return run_eval(CONFIG, load_set("ela-literature-6-8"), route="mock", limit=limit, progress=None)


class TestResultsStore:
    def test_save_and_load_round_trip(self, tmp_path):
        r = mock_result(limit=1)
        path = store.save_result(r, results_dir=tmp_path)
        assert path.parent == tmp_path / "ela-literature-6-8" / "v1" / "mock"
        assert path.name.startswith(r["started_at"][:10])
        assert r["prompt_version"]["hash"][:8] in path.name
        assert store.load_result(path) == json.loads(json.dumps(r))

    def test_paths_never_overwrite(self, tmp_path):
        r = mock_result(limit=1)
        first = store.save_result(r, results_dir=tmp_path)
        second = store.save_result(r, results_dir=tmp_path)
        assert first != second and first.exists() and second.exists()

    def test_model_name_is_in_path_for_real_routes(self, tmp_path):
        r = mock_result(limit=1)
        r["route"] = {**r["route"], "name": "local-ollama", "model": "ollama_chat/qwen3.8:27b"}
        assert store.result_path(r, tmp_path).name.endswith("_qwen3.8-27b.json")

    def test_load_rejects_other_json(self, tmp_path):
        p = tmp_path / "x.json"
        p.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError):
            store.load_result(p)


class TestGate:
    def setup_method(self):
        self.result = mock_result()
        self.baseline = store.make_baseline(self.result)

    def test_same_run_passes(self):
        assert store.gate(self.result, self.baseline)["passed"]

    def test_drop_beyond_tolerance_fails(self):
        worse = json.loads(json.dumps(self.result))
        worse["metrics"]["schema_valid_rate"] -= 0.06
        outcome = store.gate(worse, self.baseline)
        assert not outcome["passed"]
        assert outcome["regressions"][0]["metric"] == "schema_valid_rate"

    def test_drop_within_tolerance_passes(self):
        slightly = json.loads(json.dumps(self.result))
        slightly["metrics"]["schema_valid_rate"] -= 0.04
        assert store.gate(slightly, self.baseline)["passed"]

    def test_improvement_passes(self):
        better = json.loads(json.dumps(self.result))
        better["metrics"]["count_match"] = 1.0
        assert store.gate(better, self.baseline)["passed"]

    def test_changed_set_content_fails(self):
        changed = json.loads(json.dumps(self.result))
        changed["set"]["hash"] = "0" * 16
        outcome = store.gate(changed, self.baseline)
        assert not outcome["passed"] and outcome["problems"]

    def test_partial_run_fails(self):
        partial = mock_result(limit=2)
        assert not store.gate(partial, self.baseline)["passed"]

    def test_other_route_fails(self):
        other = json.loads(json.dumps(self.result))
        other["route"]["name"] = "local-ollama"
        assert not store.gate(other, self.baseline)["passed"]

    def test_prompt_change_is_only_a_note(self):
        changed = json.loads(json.dumps(self.result))
        changed["prompt_version"]["hash"] = "abcdef123456"
        outcome = store.gate(changed, self.baseline)
        assert outcome["passed"]
        assert outcome["notes"]

    def test_case_errors_fail_the_gate(self):
        broken = json.loads(json.dumps(self.result))
        broken["cases"][0]["error"] = "connection refused"
        outcome = store.gate(broken, self.baseline)
        assert not outcome["passed"]
        assert any("failed to run" in p for p in outcome["problems"])

    def test_baseline_missing_a_metric_fails(self):
        thin = json.loads(json.dumps(self.baseline))
        del thin["metrics"]["grounding_rate"]
        assert not store.gate(self.result, thin)["passed"]
        thin["metrics"] = {}
        assert not store.gate(self.result, thin)["passed"]

    def test_non_numbers_fail(self):
        odd = json.loads(json.dumps(self.result))
        odd["metrics"]["parse_ok"] = float("nan")
        assert not store.gate(odd, self.baseline)["passed"]

    def test_partial_runs_cannot_become_baselines(self):
        with pytest.raises(ValueError, match="complete run"):
            store.make_baseline(mock_result(limit=2))

    def test_baselined_sets_and_safe_names(self):
        assert ("ms-science-classic-texts", 1) in store.baselined_sets("mock")
        assert store._slug("..") == "unnamed"
        assert store._slug("../../etc") == "etc"
        assert store._slug("qwen3.8:27b") == "qwen3.8-27b"

    def test_compare_metrics_rows(self):
        rows = store.compare_metrics({"parse_ok": 0.5}, {"parse_ok": 1.0, "extra": 0.2})
        assert rows[0] == {"metric": "parse_ok", "before": 0.5, "after": 1.0, "delta": 0.5}
        assert rows[-1]["metric"] == "extra" and rows[-1]["delta"] is None


@pytest.mark.parametrize("name", COMMITTED_SETS)
def test_committed_mock_baselines_hold(name):
    """The same check the Eval gate workflow runs in CI."""
    s = load_set(name)
    baseline = store.load_baseline(s.name, s.version, "mock")
    assert baseline is not None, f"no committed Mock baseline for {s.label}"
    assert baseline["tolerance"] == store.DEFAULT_TOLERANCE
    outcome = store.gate(run_eval(CONFIG, s, route="mock", progress=None), baseline)
    assert outcome["passed"], outcome


def test_evaluation_task_is_declared():
    from src.model_gateway import POLICY_STANDARD, TASK_POLICIES

    assert TASK_POLICIES["evaluation"] == POLICY_STANDARD
