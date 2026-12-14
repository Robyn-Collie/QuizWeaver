"""Tests for the policy-routed model gateway (src/model_gateway.py, ADR 0002).

Nothing here reaches a real model: ``fake_litellm`` (conftest.py) replaces
``litellm.completion``. All names are synthetic.
"""

import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.database import GatewayUsage
from src.llm_provider import (
    BudgetExceededError,
    LiteLLMProvider,
    MockLLMProvider,
    ProviderError,
    RoutePolicyError,
    get_provider,
)
from src.model_gateway import (
    POLICY_LOCAL,
    POLICY_STANDARD,
    POLICY_ZERO_RETENTION,
    TASK_POLICIES,
    Route,
    available_routes,
    check_budget,
    get_current_teacher,
    month_spend,
    monthly_cap,
    policy_allows,
    record_usage,
    required_policy,
    set_current_teacher,
)

GEMINI = {"provider": "gemini", "mode": "production", "api_key": "test-key"}


def cfg(db_path=None, **llm):
    config = {"llm": {**GEMINI, **llm}}
    if db_path:
        config["paths"] = {"database_file": db_path}
    return config


# ---------------------------------------------------------------------------
# Policy rules
# ---------------------------------------------------------------------------


class TestPolicyRules:
    def test_policy_order(self):
        assert policy_allows(POLICY_LOCAL, POLICY_STANDARD)
        assert policy_allows(POLICY_ZERO_RETENTION, POLICY_STANDARD)
        assert policy_allows(POLICY_LOCAL, POLICY_ZERO_RETENTION)
        assert not policy_allows(POLICY_STANDARD, POLICY_ZERO_RETENTION)
        assert not policy_allows(POLICY_ZERO_RETENTION, POLICY_LOCAL)

    def test_student_work_is_local_only(self):
        assert TASK_POLICIES["student_work"] == POLICY_LOCAL

    def test_every_generator_task_is_declared(self):
        for task in [
            "quiz_generation",
            "critic",
            "question_regen",
            "variant",
            "rubric",
            "study",
            "lesson_plan",
            "exit_ticket",
            "reteach",
            "ingestion",
        ]:
            assert task in TASK_POLICIES

    def test_unknown_task_is_an_error(self):
        with pytest.raises(ValueError):
            required_policy("something_new", {})

    def test_config_can_tighten(self):
        config = {"gateway": {"task_policies": {"reteach": "local"}}}
        assert required_policy("reteach", config) == POLICY_LOCAL

    def test_config_cannot_loosen(self):
        config = {"gateway": {"task_policies": {"student_work": "standard"}}}
        assert required_policy("student_work", config) == POLICY_LOCAL

    def test_invalid_policy_rejected(self):
        with pytest.raises(ValueError):
            required_policy("quiz_generation", {"gateway": {"task_policies": {"quiz_generation": "secret"}}})


class TestRouteRefusals:
    def test_standard_route_refused_for_student_work(self, fake_litellm):
        with pytest.raises(RoutePolicyError) as exc:
            get_provider(cfg(), web_mode=True, task="student_work")
        assert exc.value.error_code == "route_policy"
        assert "local" in exc.value.user_message
        assert not fake_litellm.calls

    def test_refusal_is_a_provider_error(self):
        """Web routes already catch ProviderError and flash user_message."""
        with pytest.raises(ProviderError):
            get_provider(cfg(), web_mode=True, task="student_work")

    def test_local_route_allowed_for_student_work(self, fake_litellm):
        config = {"llm": {"provider": "ollama", "mode": "production"}}
        get_provider(config, web_mode=True, task="student_work").generate(["Read this essay"])
        assert fake_litellm.last["model"] == "ollama_chat/llama3.1:8b"
        assert fake_litellm.last["api_base"] == "http://localhost:11434"

    def test_mock_allowed_for_every_task(self):
        for task in TASK_POLICIES:
            assert isinstance(get_provider({"llm": {"provider": "mock"}}, task=task), MockLLMProvider)

    def test_tightened_task_refuses_cloud(self):
        config = cfg()
        config["gateway"] = {"task_policies": {"quiz_generation": "zero-retention"}}
        with pytest.raises(RoutePolicyError):
            get_provider(config, web_mode=True, task="quiz_generation")

    def test_declared_zero_retention_route_allowed(self, fake_litellm):
        config = cfg(policy="zero-retention")
        config["gateway"] = {"task_policies": {"quiz_generation": "zero-retention"}}
        get_provider(config, web_mode=True, task="quiz_generation").generate(["Hi"])
        assert fake_litellm.calls

    def test_refusal_happens_before_approval_prompt(self):
        """A refused route never asks the teacher to approve spending."""
        config = cfg(mode="development")
        with patch("builtins.input") as mock_input, pytest.raises(RoutePolicyError):
            get_provider(config, web_mode=False, task="student_work")
        mock_input.assert_not_called()


# ---------------------------------------------------------------------------
# Named routes
# ---------------------------------------------------------------------------


class TestNamedRoutes:
    def test_tracked_routes_file_loads(self):
        routes = available_routes({})
        assert routes["local-ollama"].policy == POLICY_LOCAL
        assert routes["cloud-gemini-flash"].policy == POLICY_STANDARD
        for route in routes.values():
            assert route.api_key is None, "API keys must never live in model_routes.yaml"

    def test_config_routes_override_file(self):
        config = {"llm": {"routes": {"local-ollama": {"model": "ollama_chat/phi4", "policy": "local"}}}}
        assert available_routes(config)["local-ollama"].model == "ollama_chat/phi4"

    def test_select_named_route(self, fake_litellm):
        get_provider({"llm": {"route": "local-ollama"}}, web_mode=True).generate(["Hi"])
        assert fake_litellm.last["model"] == "ollama_chat/llama3.1:8b"

    def test_unknown_route_is_clear_error(self):
        with pytest.raises(ValueError, match="Unknown model route"):
            get_provider({"llm": {"route": "nope"}}, web_mode=True)

    def test_route_extra_settings_passed_through(self, fake_litellm, monkeypatch):
        monkeypatch.setenv("DEMO_KEY", "from-env")
        config = {
            "llm": {
                "route": "district",
                "mode": "production",
                "routes": {
                    "district": {
                        "model": "vertex_ai/gemini-2.5-flash",
                        "policy": "zero-retention",
                        "api_key_env": "DEMO_KEY",
                        "vertex_project": "demo",
                        "vertex_location": "us-central1",
                    }
                },
            }
        }
        get_provider(config, web_mode=True).generate(["Hi"])
        assert fake_litellm.last["vertex_project"] == "demo"
        assert fake_litellm.last["api_key"] == "from-env"

    def test_bad_policy_in_routes_rejected(self):
        with pytest.raises(ValueError):
            available_routes({"llm": {"routes": {"x": {"model": "m", "policy": "private-ish"}}}})


# ---------------------------------------------------------------------------
# Request details: retries, timeouts, Mock, cost, audit
# ---------------------------------------------------------------------------


class TestRequestDetails:
    def test_default_timeout_and_retries(self, fake_litellm):
        get_provider(cfg(), web_mode=True).generate(["Hi"])
        assert fake_litellm.last["timeout"] == 120
        assert fake_litellm.last["num_retries"] == 2
        assert fake_litellm.last["drop_params"] is True

    def test_configured_timeout_and_retries(self, fake_litellm):
        get_provider(cfg(timeout_seconds=30, num_retries=0), web_mode=True).generate(["Hi"])
        assert fake_litellm.last["timeout"] == 30
        assert fake_litellm.last["num_retries"] == 0

    def test_timeout_maps_to_teacher_message(self, fake_litellm):
        import litellm

        fake_litellm.error = litellm.Timeout("slow", "m", "gemini")
        with pytest.raises(ProviderError) as exc:
            get_provider(cfg(), web_mode=True).generate(["Hi"])
        assert exc.value.error_code == "timeout"
        assert "internet connection" in exc.value.user_message

    def test_local_route_timeout_does_not_blame_the_internet(self, fake_litellm):
        import litellm

        fake_litellm.error = litellm.Timeout("slow", "m", "ollama_chat")
        config = {
            "llm": {
                "route": "local-ornith",
                "mode": "production",
                "routes": {
                    "local-ornith": {
                        "label": "Ornith (Ollama)",
                        "model": "ollama_chat/ornith-test",
                        "policy": "local",
                        "api_base": "http://localhost:11434",
                    }
                },
            }
        }
        with pytest.raises(ProviderError) as exc:
            get_provider(config, web_mode=True).generate(["Hi"])
        assert exc.value.error_code == "timeout"
        assert "local model server for Ornith (Ollama)" in exc.value.user_message
        assert "internet" not in exc.value.user_message

    def test_litellm_retry_path_is_installed(self):
        # With num_retries > 0 (the default), LiteLLM retries a failed call
        # through completion_with_retries, which needs the optional tenacity
        # package. Without it, every failure surfaced as "tenacity import
        # failed" instead of the real error, and nothing was retried.
        import litellm

        reply = litellm.completion_with_retries(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "Hi"}],
            mock_response="ok",  # LiteLLM's offline stub: nothing is sent
            num_retries=2,
        )
        assert reply.choices[0].message.content == "ok"

    def test_mock_never_calls_litellm(self, fake_litellm):
        provider = get_provider({"llm": {"provider": "mock"}})
        provider.generate(["Generate a quiz"], json_mode=True)
        assert not fake_litellm.calls

    def test_audit_log_records_call(self, fake_litellm):
        from src.llm_provider import clear_api_audit_log, get_api_audit_log

        clear_api_audit_log()
        fake_litellm.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
        with patch("src.cost_tracking.log_api_call"):
            get_provider(cfg(), web_mode=True).generate(["Hi"])
        entry = get_api_audit_log()[-1]
        assert entry["provider"] == "gemini"
        assert entry["input_tokens"] == 10 and entry["output_tokens"] == 5

    def test_failed_call_logged_with_error(self, fake_litellm):
        from src.llm_provider import clear_api_audit_log, get_api_audit_log

        clear_api_audit_log()
        fake_litellm.error = Exception("boom")
        with pytest.raises(ProviderError):
            get_provider(cfg(), web_mode=True).generate(["Hi"])
        assert get_api_audit_log()[-1]["error"] == "boom"

    def test_local_route_costs_nothing(self, db_session, fake_litellm):
        session, path = db_session
        fake_litellm.usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=1000)
        config = {"llm": {"provider": "ollama", "mode": "production"}, "paths": {"database_file": path}}
        with patch("src.cost_tracking.log_api_call"):
            get_provider(config, web_mode=True).generate(["Hi"])
        row = session.query(GatewayUsage).one()
        assert row.cost_usd == 0.0
        assert row.policy == "local"

    def test_cost_log_gets_the_gateway_cost(self, db_session, fake_litellm):
        # The cost log (cost-summary, daily rate limit) must agree with the
        # ledger: a free local call is $0 there too, not priced from the table.
        session, path = db_session
        fake_litellm.usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=1000)
        config = {"llm": {"provider": "ollama", "mode": "production"}, "paths": {"database_file": path}}
        with patch("src.cost_tracking.log_api_call") as log_call:
            get_provider(config, web_mode=True).generate(["Hi"])
        assert log_call.call_args.kwargs["cost"] == 0.0

        session.query(GatewayUsage).delete()
        session.commit()
        with patch("src.cost_tracking.log_api_call") as log_call:
            get_provider(cfg(path), web_mode=True).generate(["Hi"])
        row = session.query(GatewayUsage).one()
        assert row.cost_usd > 0
        assert log_call.call_args.kwargs["cost"] == pytest.approx(row.cost_usd)

    def test_litellm_stays_offline_at_import(self):
        assert os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") == "True"

    def test_provider_carries_route_and_task(self):
        provider = get_provider(cfg(), web_mode=True, task="rubric")
        assert isinstance(provider, LiteLLMProvider)
        assert provider.task == "rubric"
        assert provider.route.name == "gemini"


# ---------------------------------------------------------------------------
# Usage ledger and budgets
# ---------------------------------------------------------------------------


GEMINI_ROUTE = Route(name="gemini", model="gemini/gemini-2.5-flash", policy=POLICY_STANDARD)
LOCAL_ROUTE = Route(name="ollama", model="ollama_chat/llama3.1:8b", policy=POLICY_LOCAL)


class TestUsageLedger:
    def test_generate_records_usage(self, db_session, fake_litellm):
        session, path = db_session
        fake_litellm.usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50)
        with patch("src.cost_tracking.log_api_call"):
            get_provider(cfg(path), web_mode=True, task="rubric", teacher_id=7).generate(["Hi"])
        row = session.query(GatewayUsage).one()
        assert (row.user_id, row.route, row.task, row.policy) == (7, "gemini", "rubric", "standard")
        assert (row.input_tokens, row.output_tokens) == (100, 50)
        assert row.cost_usd > 0

    def test_no_prompt_text_stored(self, db_session, fake_litellm):
        session, path = db_session
        get_provider(cfg(path), web_mode=True).generate(["A very particular sentence"])
        row = session.query(GatewayUsage).one()
        assert "particular" not in " ".join(str(v) for v in vars(row).values())

    def test_month_spend_per_teacher(self, db_session):
        session, path = db_session
        config = {"paths": {"database_file": path}}
        record_usage(config, GEMINI_ROUTE, "general", 1, 0, 0, 1.25, 10)
        record_usage(config, GEMINI_ROUTE, "general", 1, 0, 0, 0.75, 10)
        record_usage(config, GEMINI_ROUTE, "general", 2, 0, 0, 5.00, 10)
        assert month_spend(config, 1) == pytest.approx(2.0)
        assert month_spend(config, 2) == pytest.approx(5.0)
        assert month_spend(config, None) == 0.0

    def test_month_spend_ignores_last_month(self, db_session):
        session, path = db_session
        session.add(
            GatewayUsage(
                user_id=1,
                route="gemini",
                model="m",
                policy="standard",
                task="general",
                cost_usd=9.0,
                created_at=datetime(2026, 10, 31, 23, 0),
            )
        )
        session.commit()
        assert month_spend({"paths": {"database_file": path}}, 1, now=datetime(2026, 11, 2)) == 0.0

    def test_no_database_means_no_ledger(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        record_usage({}, GEMINI_ROUTE, "general", 1, 1, 1, 1.0, 1)  # no error
        assert month_spend({}, 1) == 0.0


class TestBudgets:
    def test_cap_sources(self):
        assert monthly_cap({}, 1) == 0
        assert monthly_cap({"llm": {"monthly_budget": 5}}, 1) == 5
        assert monthly_cap({"gateway": {"default_monthly_cap_usd": 3}, "llm": {"monthly_budget": 5}}, 1) == 3
        config = {"gateway": {"default_monthly_cap_usd": 3, "teacher_caps": {"7": 10}}}
        assert monthly_cap(config, 7) == 10
        assert monthly_cap(config, 8) == 3

    def test_over_cap_refused_before_sending(self, db_session, fake_litellm):
        session, path = db_session
        config = cfg(path)
        config["gateway"] = {"default_monthly_cap_usd": 1.0}
        record_usage(config, GEMINI_ROUTE, "general", 7, 0, 0, 1.0, 1)
        with pytest.raises(BudgetExceededError) as exc:
            get_provider(config, web_mode=True, teacher_id=7).generate(["Hi"])
        assert exc.value.error_code == "budget"
        assert "$1.00 of $1.00" in exc.value.user_message
        assert not fake_litellm.calls

    def test_other_teacher_unaffected(self, db_session, fake_litellm):
        session, path = db_session
        config = cfg(path)
        config["gateway"] = {"default_monthly_cap_usd": 1.0}
        record_usage(config, GEMINI_ROUTE, "general", 7, 0, 0, 1.0, 1)
        get_provider(config, web_mode=True, teacher_id=8).generate(["Hi"])
        assert fake_litellm.calls

    def test_local_route_never_blocked(self, db_session):
        session, path = db_session
        config = {"paths": {"database_file": path}, "gateway": {"default_monthly_cap_usd": 0.01}}
        record_usage(config, GEMINI_ROUTE, "general", 7, 0, 0, 5.0, 1)
        check_budget(config, LOCAL_ROUTE, 7)  # no exception

    def test_no_cap_means_no_limit(self, db_session):
        session, path = db_session
        config = {"paths": {"database_file": path}}
        record_usage(config, GEMINI_ROUTE, "general", 7, 0, 0, 500.0, 1)
        check_budget(config, GEMINI_ROUTE, 7)

    def test_estimated_cost_counts(self, db_session):
        session, path = db_session
        config = {"paths": {"database_file": path}, "gateway": {"default_monthly_cap_usd": 1.0}}
        record_usage(config, GEMINI_ROUTE, "general", 7, 0, 0, 0.95, 1)
        with pytest.raises(BudgetExceededError):
            check_budget(config, GEMINI_ROUTE, 7, estimated_cost=0.10)


class TestTeacherIdentity:
    def test_context_default_none(self):
        assert get_current_teacher() is None

    def test_get_provider_uses_current_teacher(self):
        token = set_current_teacher(42)
        try:
            assert get_provider(cfg(), web_mode=True).teacher_id == 42
        finally:
            from src.model_gateway import _current_teacher

            _current_teacher.reset(token)

    def test_flask_request_binds_logged_in_teacher(self, flask_app):
        from flask import session as flask_session

        with flask_app.test_request_context("/"):
            flask_session["user_id"] = 5
            flask_app.preprocess_request()
            assert get_current_teacher() == 5
            flask_app.do_teardown_request()
        assert get_current_teacher() is None


# ---------------------------------------------------------------------------
# Cases found in cross-vendor review
# ---------------------------------------------------------------------------


class TestReviewFindings:
    def test_unknown_task_fails_closed(self):
        with pytest.raises(ValueError, match="Unknown task"):
            required_policy("student-work", {})

    def test_cloud_vendor_cannot_be_tagged_local(self):
        with pytest.raises(ValueError, match="cannot be tagged local"):
            get_provider(cfg(policy="local"), web_mode=True, task="student_work")

    def test_cloud_vendor_can_be_declared_zero_retention(self):
        assert get_provider(cfg(policy="zero-retention"), web_mode=True).route.policy == POLICY_ZERO_RETENTION

    def test_invalid_legacy_policy_rejected(self):
        with pytest.raises(ValueError):
            get_provider(cfg(policy="mostly-private"), web_mode=True)

    def test_remote_ollama_not_auto_local(self):
        config = {"llm": {"provider": "ollama", "mode": "production", "base_url": "http://gpu-box.example.org:11434"}}
        assert get_provider(config, web_mode=True).route.policy == POLICY_STANDARD

    def test_remote_ollama_can_be_declared_local(self):
        config = {
            "llm": {
                "provider": "ollama",
                "mode": "production",
                "base_url": "http://homeserver:11434",
                "policy": "local",
            }
        }
        assert get_provider(config, web_mode=True).route.policy == POLICY_LOCAL

    def test_unknown_route_setting_rejected(self):
        bad = {"model": "ollama_chat/phi4", "policy": "local", "fallbacks": ["openai/gpt-4o"]}
        with pytest.raises(ValueError, match="fallbacks"):
            available_routes({"llm": {"routes": {"x": bad}}})

    def test_policy_rechecked_at_send_time(self, fake_litellm):
        provider = get_provider(cfg(), web_mode=True, task="quiz_generation")
        provider.task = "student_work"
        with pytest.raises(RoutePolicyError):
            provider.generate(["Hi"])
        assert not fake_litellm.calls

    def test_at_cap_with_zero_estimate_refused(self, db_session):
        session, path = db_session
        config = {"paths": {"database_file": path}, "gateway": {"default_monthly_cap_usd": 1.0}}
        record_usage(config, GEMINI_ROUTE, "general", 7, 0, 0, 1.0, 1)
        with pytest.raises(BudgetExceededError):
            check_budget(config, GEMINI_ROUTE, 7, estimated_cost=0.0)

    def test_cap_without_ledger_fails_closed(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        config = {"gateway": {"default_monthly_cap_usd": 1.0}}
        with pytest.raises(BudgetExceededError):
            check_budget(config, GEMINI_ROUTE, 7)

    def test_relabelled_cloud_route_is_not_free(self):
        route = Route(name="x", model="gemini/gemini-2.5-flash", policy=POLICY_ZERO_RETENTION)
        assert not route.is_free
        assert Route(name="o", model="ollama_chat/llama3.1:8b", policy=POLICY_LOCAL).is_free

    def test_zero_priced_cloud_call_is_reestimated(self, db_session, fake_litellm):
        session, path = db_session
        fake_litellm.usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=1000)
        with patch("litellm.completion_cost", return_value=0.0), patch("src.cost_tracking.log_api_call"):
            get_provider(cfg(path), web_mode=True).generate(["Hi"])
        assert session.query(GatewayUsage).one().cost_usd > 0

    def test_ledger_failure_keeps_paid_result(self, db_session, fake_litellm):
        session, path = db_session
        fake_litellm.reply = "paid answer"
        with patch("src.model_gateway.record_usage", side_effect=RuntimeError("disk full")):
            assert get_provider(cfg(path), web_mode=True).generate(["Hi"]) == "paid answer"

    def test_empty_choices_is_provider_error(self, fake_litellm, monkeypatch):
        monkeypatch.setattr("litellm.completion", lambda **kw: SimpleNamespace(choices=[], usage=None))
        with pytest.raises(ProviderError):
            get_provider(cfg(), web_mode=True).generate(["Hi"])

    def test_named_route_missing_key_env_is_clear_error(self, monkeypatch):
        monkeypatch.delenv("DISTRICT_KEY", raising=False)
        config = {
            "llm": {
                "route": "d",
                "mode": "production",
                "routes": {"d": {"model": "openai/gpt-4o", "policy": "standard", "api_key_env": "DISTRICT_KEY"}},
            }
        }
        with pytest.raises(ValueError, match="DISTRICT_KEY"):
            get_provider(config, web_mode=True)
