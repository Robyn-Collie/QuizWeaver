"""
Tests for Gemini and Vertex AI providers.

Originally written for the google-genai SDK migration; since the model
gateway (ADR 0002) both are LiteLLM routes, so request details are checked
at the litellm.completion boundary.

Verifies:
- Gemini routes send the right model string, key and JSON mode
- Gemini3ProProvider is removed
- Vertex routes pass project and region
- PROVIDER_REGISTRY has default_model entries
- get_provider() reads defaults from registry
- gemini-3-pro alias resolves to gemini-pro
- get_provider_info() includes gemini-pro
"""

import json
import os
import tempfile
from unittest.mock import ANY, patch

import pytest

from src.llm_provider import (
    _PROVIDER_ALIASES,
    PROVIDER_REGISTRY,
    LiteLLMProvider,
    _resolve_provider_name,
    get_provider,
    get_provider_info,
)


class TestProviderRegistryDefaults:
    """Verify all registry entries have default_model where expected."""

    def test_gemini_has_default_model(self):
        assert "default_model" in PROVIDER_REGISTRY["gemini"]
        assert PROVIDER_REGISTRY["gemini"]["default_model"] == "gemini-2.5-flash"

    def test_gemini_pro_has_default_model(self):
        assert "gemini-pro" in PROVIDER_REGISTRY
        assert PROVIDER_REGISTRY["gemini-pro"]["default_model"] == "gemini-2.5-pro"

    def test_vertex_has_default_model(self):
        assert PROVIDER_REGISTRY["vertex"]["default_model"] == "gemini-2.5-flash"

    def test_openai_has_default_model(self):
        assert PROVIDER_REGISTRY["openai"]["default_model"] == "gpt-4o"

    def test_openai_compatible_has_default_model(self):
        assert PROVIDER_REGISTRY["openai-compatible"]["default_model"] == "default"

    def test_mock_has_no_default_model(self):
        # Mock doesn't use a model name
        assert "default_model" not in PROVIDER_REGISTRY["mock"]

    def test_gemini_3_pro_in_registry(self):
        """gemini-3-pro has its own registry entry (added Session 12)."""
        assert "gemini-3-pro" in PROVIDER_REGISTRY
        assert PROVIDER_REGISTRY["gemini-3-pro"]["default_model"] == "gemini-3-pro-preview"

    def test_all_non_mock_have_default_model(self):
        """Every provider except mock should have a default_model."""
        for key, meta in PROVIDER_REGISTRY.items():
            if key == "mock":
                continue
            assert "default_model" in meta, f"{key} missing default_model"


class TestProviderAliases:
    """Test backward-compatible provider name aliases."""

    def test_gemini_3_pro_not_aliased(self):
        """gemini-3-pro has its own registry entry, no alias needed."""
        assert "gemini-3-pro" not in _PROVIDER_ALIASES

    def test_resolve_no_alias(self):
        """gemini-3-pro resolves to itself (direct registry entry)."""
        assert _resolve_provider_name("gemini-3-pro") == "gemini-3-pro"

    def test_resolve_passthrough(self):
        assert _resolve_provider_name("gemini") == "gemini"
        assert _resolve_provider_name("mock") == "mock"
        assert _resolve_provider_name("vertex") == "vertex"

    def test_resolve_unknown_passthrough(self):
        assert _resolve_provider_name("unknown-thing") == "unknown-thing"


class TestGeminiRoute:
    """Gemini is reached through the gateway as a LiteLLM route (was: google-genai Client)."""

    def test_gemini_route_uses_api_key(self, fake_litellm):
        config = {"llm": {"provider": "gemini", "mode": "production", "api_key": "test-api-key"}}
        get_provider(config, web_mode=True).generate(["Hello"])
        assert fake_litellm.last["api_key"] == "test-api-key"
        assert fake_litellm.last["model"] == "gemini/gemini-2.5-flash"

    def test_default_model_is_gemini_2_5_flash(self):
        assert PROVIDER_REGISTRY["gemini"]["default_model"] == "gemini-2.5-flash"
        assert PROVIDER_REGISTRY["gemini"]["litellm_prefix"] == "gemini"

    def test_no_gemini3pro_class(self):
        """Gemini3ProProvider class should not exist."""
        import src.llm_provider as mod

        assert not hasattr(mod, "Gemini3ProProvider")


class TestGeminiGenerate:
    """generate() on a Gemini route, checked at the litellm.completion boundary."""

    @pytest.fixture
    def provider(self, fake_litellm):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            return get_provider({"llm": {"provider": "gemini", "mode": "production"}}, web_mode=True)

    def test_generate_calls_litellm_completion(self, provider, fake_litellm):
        provider.generate(["Hello"])
        assert len(fake_litellm.calls) == 1

    def test_generate_passes_model_name(self, provider, fake_litellm):
        provider.generate(["Hello"])
        assert fake_litellm.last["model"] == "gemini/gemini-2.5-flash"

    def test_generate_json_mode_requests_json(self, provider, fake_litellm):
        provider.generate(["Hello"], json_mode=True)
        assert fake_litellm.last["response_format"] == {"type": "json_object"}

    def test_generate_no_json_mode_no_response_format(self, provider, fake_litellm):
        provider.generate(["Hello"], json_mode=False)
        assert "response_format" not in fake_litellm.last

    def test_generate_returns_text(self, provider, fake_litellm):
        fake_litellm.reply = "Hello, world!"
        assert provider.generate(["Hi"]) == "Hello, world!"

    def test_generate_error_raises_provider_error(self, provider, fake_litellm):
        from src.llm_provider import ProviderError

        fake_litellm.error = Exception("API error")
        with pytest.raises(ProviderError):
            provider.generate(["Hi"])

    def test_generate_logs_cost(self, provider, fake_litellm):
        from types import SimpleNamespace

        fake_litellm.usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50)
        with patch("src.cost_tracking.log_api_call") as mock_log:
            provider.generate(["Hello"])
            mock_log.assert_called_once_with("gemini", "gemini/gemini-2.5-flash", 100, 50, cost=ANY)


class TestVertexRoute:
    """Vertex AI Gemini is a vertex_ai/ LiteLLM route with project and region."""

    def test_default_model_is_gemini_2_5_flash(self):
        assert PROVIDER_REGISTRY["vertex"]["default_model"] == "gemini-2.5-flash"

    def test_vertex_passes_project_and_location(self, fake_litellm):
        config = {
            "llm": {
                "provider": "vertex",
                "mode": "production",
                "vertex_project_id": "demo-project",
                "vertex_location": "us-central1",
            }
        }
        get_provider(config, web_mode=True).generate(["Hello"])
        assert fake_litellm.last["model"] == "vertex_ai/gemini-2.5-flash"
        assert fake_litellm.last["vertex_project"] == "demo-project"
        assert fake_litellm.last["vertex_location"] == "us-central1"


class TestGetProviderReadsRegistry:
    """Test get_provider() reads default model from PROVIDER_REGISTRY."""

    def test_gemini_uses_registry_default(self):
        """get_provider with gemini and no model_name uses registry default."""
        config = {"llm": {"provider": "gemini", "mode": "production"}}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            provider = get_provider(config, web_mode=True)
            assert provider.route.model == "gemini/gemini-2.5-flash"

    def test_gemini_pro_uses_registry_default(self):
        """get_provider with gemini-pro and no model_name uses gemini-2.5-pro."""
        config = {"llm": {"provider": "gemini-pro", "mode": "production"}}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            provider = get_provider(config, web_mode=True)
            assert provider.route.model == "gemini/gemini-2.5-pro"

    def test_user_model_overrides_registry(self):
        """User's model_name in config takes priority over registry default."""
        config = {
            "llm": {
                "provider": "gemini",
                "mode": "production",
                "model_name": "gemini-1.5-flash",
            }
        }
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            provider = get_provider(config, web_mode=True)
            assert provider.route.model == "gemini/gemini-1.5-flash"

    def test_gemini_3_pro_uses_own_registry(self):
        """gemini-3-pro uses its own registry entry (not alias to gemini-pro)."""
        config = {"llm": {"provider": "gemini-3-pro", "mode": "production"}}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            provider = get_provider(config, web_mode=True)
            assert isinstance(provider, LiteLLMProvider)
            assert provider.route.model == "gemini/gemini-3-pro-preview"

    def test_gemini_accepts_api_key_from_config(self):
        """Gemini provider accepts api_key from llm config (not just env var)."""
        config = {
            "llm": {
                "provider": "gemini",
                "mode": "production",
                "api_key": "config-key",
            }
        }
        old_key = os.environ.pop("GEMINI_API_KEY", None)
        try:
            provider = get_provider(config, web_mode=True)
            assert isinstance(provider, LiteLLMProvider)
            assert provider.route.resolved_api_key() == "config-key"
        finally:
            if old_key:
                os.environ["GEMINI_API_KEY"] = old_key


class TestGetProviderInfo:
    """Test get_provider_info() with updated registry."""

    def test_includes_gemini_pro(self):
        """Provider info list includes gemini-pro."""
        info = get_provider_info({"llm": {}})
        keys = [p["key"] for p in info]
        assert "gemini-pro" in keys

    def test_includes_gemini_3_pro(self):
        """Provider info list includes gemini-3-pro (added Session 12)."""
        info = get_provider_info({"llm": {}})
        keys = [p["key"] for p in info]
        assert "gemini-3-pro" in keys

    def test_gemini_pro_label(self):
        """Gemini Pro has correct label."""
        info = get_provider_info({"llm": {}})
        pro = [p for p in info if p["key"] == "gemini-pro"][0]
        assert "Pro" in pro["label"]

    def test_vertex_unavailable_message_when_auth_missing(self):
        """Vertex AI says google-auth is missing when it cannot be imported."""
        with patch("src.llm_provider._google_auth_available", return_value=False):
            info = get_provider_info({"llm": {}})
            vertex = [p for p in info if p["key"] == "vertex"][0]
            assert vertex["available"] is False
            assert "google-auth" in vertex["reason"]


class TestTestProviderEndpoint:
    """Test the /api/settings/test-provider endpoint with gemini-pro."""

    @pytest.fixture
    def app(self):
        db_fd, db_path = tempfile.mkstemp(suffix=".db")
        from src.database import Base, get_engine, get_session

        engine = get_engine(db_path)
        Base.metadata.create_all(engine)
        session = get_session(engine)
        session.close()
        engine.dispose()

        from src.web.app import create_app

        test_config = {
            "paths": {"database_file": db_path},
            "llm": {"provider": "mock"},
            "generation": {"default_grade_level": "7th Grade"},
        }
        flask_app = create_app(test_config)
        flask_app.config["TESTING"] = True

        flask_app.config["WTF_CSRF_ENABLED"] = False
        yield flask_app
        flask_app.config["DB_ENGINE"].dispose()
        os.close(db_fd)
        try:
            os.unlink(db_path)
        except PermissionError:
            pass

    @pytest.fixture
    def client(self, app):
        c = app.test_client()
        with c.session_transaction() as sess:
            sess["logged_in"] = True
            sess["username"] = "teacher"
        return c

    def test_gemini_pro_without_key_fails(self, client):
        """gemini-pro without API key returns failure."""
        old_key = os.environ.pop("GEMINI_API_KEY", None)
        try:
            response = client.post(
                "/api/settings/test-provider",
                data=json.dumps({"provider": "gemini-pro"}),
                content_type="application/json",
            )
            data = response.get_json()
            assert data["success"] is False
        finally:
            if old_key:
                os.environ["GEMINI_API_KEY"] = old_key

    def test_gemini_3_pro_alias_without_key_fails(self, client):
        """Old gemini-3-pro name still works via alias, fails without key."""
        old_key = os.environ.pop("GEMINI_API_KEY", None)
        try:
            response = client.post(
                "/api/settings/test-provider",
                data=json.dumps({"provider": "gemini-3-pro"}),
                content_type="application/json",
            )
            data = response.get_json()
            assert data["success"] is False
        finally:
            if old_key:
                os.environ["GEMINI_API_KEY"] = old_key
