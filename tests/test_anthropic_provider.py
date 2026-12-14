"""
Tests for Anthropic Claude provider support.

Since the model gateway (ADR 0002) both are LiteLLM routes; request details
are checked at the litellm.completion boundary.

Verifies:
- Anthropic routes send the right model, key, JSON instruction and images
- Claude on Vertex passes project and region
- PROVIDER_REGISTRY has entries for both
- get_provider() builds the right routes
- get_provider_info() includes both providers
- Test-provider endpoint handles anthropic
"""

import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import ANY, patch

import pytest

from src.llm_provider import (
    PROVIDER_REGISTRY,
    LiteLLMProvider,
    get_provider,
    get_provider_info,
)


class TestProviderRegistryEntries:
    """Verify registry entries for Anthropic providers."""

    def test_anthropic_in_registry(self):
        assert "anthropic" in PROVIDER_REGISTRY

    def test_anthropic_has_default_model(self):
        assert "default_model" in PROVIDER_REGISTRY["anthropic"]
        assert "claude" in PROVIDER_REGISTRY["anthropic"]["default_model"]

    def test_anthropic_has_env_var(self):
        assert PROVIDER_REGISTRY["anthropic"]["env_var"] == "ANTHROPIC_API_KEY"

    def test_vertex_anthropic_in_registry(self):
        assert "vertex-anthropic" in PROVIDER_REGISTRY

    def test_vertex_anthropic_has_default_model(self):
        assert "default_model" in PROVIDER_REGISTRY["vertex-anthropic"]
        assert "claude" in PROVIDER_REGISTRY["vertex-anthropic"]["default_model"]

    def test_vertex_anthropic_requires_config(self):
        meta = PROVIDER_REGISTRY["vertex-anthropic"]
        assert "requires_config" in meta
        assert "vertex_project_id" in meta["requires_config"]
        assert "vertex_location" in meta["requires_config"]


ANTHROPIC_CONFIG = {"llm": {"provider": "anthropic", "mode": "production", "api_key": "test-key"}}
VERTEX_ANTHROPIC_CONFIG = {
    "llm": {
        "provider": "vertex-anthropic",
        "mode": "production",
        "vertex_project_id": "my-project",
        "vertex_location": "us-east5",
    }
}


class TestAnthropicRoute:
    """Anthropic is an anthropic/ LiteLLM route (was: anthropic.Anthropic client)."""

    def test_route_sends_api_key(self, fake_litellm):
        get_provider(ANTHROPIC_CONFIG, web_mode=True).generate(["Hi"])
        assert fake_litellm.last["api_key"] == "test-key"

    def test_stores_model_name(self, fake_litellm):
        config = {"llm": {**ANTHROPIC_CONFIG["llm"], "model_name": "claude-opus-4-20250514"}}
        provider = get_provider(config, web_mode=True)
        assert provider.route.model == "anthropic/claude-opus-4-20250514"
        provider.generate(["Hi"])
        assert fake_litellm.last["model"] == "anthropic/claude-opus-4-20250514"

    def test_default_model(self):
        assert "claude" in PROVIDER_REGISTRY["anthropic"]["default_model"]
        assert PROVIDER_REGISTRY["anthropic"]["litellm_prefix"] == "anthropic"


class TestAnthropicGenerate:
    """generate() on an Anthropic route, checked at the litellm.completion boundary."""

    def test_generate_calls_completion_and_returns_text(self, fake_litellm):
        fake_litellm.reply = "Hello!"
        result = get_provider(ANTHROPIC_CONFIG, web_mode=True).generate(["Hello"])
        assert len(fake_litellm.calls) == 1
        assert result == "Hello!"

    def test_generate_json_mode_adds_system_prompt(self, fake_litellm):
        get_provider(ANTHROPIC_CONFIG, web_mode=True).generate(["Hello"], json_mode=True)
        messages = fake_litellm.last["messages"]
        assert messages[0] == {"role": "system", "content": "Respond only with valid JSON."}

    def test_generate_no_json_mode_no_system(self, fake_litellm):
        get_provider(ANTHROPIC_CONFIG, web_mode=True).generate(["Hello"], json_mode=False)
        assert all(m["role"] != "system" for m in fake_litellm.last["messages"])

    def test_generate_error_raises_provider_error(self, fake_litellm):
        from src.llm_provider import ProviderError

        fake_litellm.error = Exception("API error")
        with pytest.raises(ProviderError):
            get_provider(ANTHROPIC_CONFIG, web_mode=True).generate(["Hi"])

    def test_generate_logs_cost(self, fake_litellm):
        fake_litellm.usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50)
        provider = get_provider(ANTHROPIC_CONFIG, web_mode=True)
        with patch("src.cost_tracking.log_api_call") as mock_log:
            provider.generate(["Hello"])
            mock_log.assert_called_once_with("anthropic", provider.route.model, 100, 50, cost=ANY)


class TestImageContext:
    """prepare_image_context() now returns one format; LiteLLM converts it per provider."""

    def test_image_context_format(self, tmp_path):
        provider = get_provider(ANTHROPIC_CONFIG, web_mode=True)
        img_path = tmp_path / "test.png"
        img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

        result = provider.prepare_image_context(str(img_path))
        assert result["type"] == "image_url"
        assert result["image_url"]["url"].startswith("data:image/png;base64,")
        assert len(result["image_url"]["url"]) > len("data:image/png;base64,")

    def test_image_part_reaches_completion(self, tmp_path, fake_litellm):
        provider = get_provider(ANTHROPIC_CONFIG, web_mode=True)
        img_path = tmp_path / "test.png"
        img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
        provider.generate(["Describe this", provider.prepare_image_context(str(img_path))])
        content = fake_litellm.last["messages"][-1]["content"]
        assert [c["type"] for c in content] == ["text", "image_url"]


class TestVertexAnthropicRoute:
    """Claude on Vertex AI is a vertex_ai/ LiteLLM route (was: AnthropicVertex client)."""

    def test_passes_project_and_region(self, fake_litellm):
        get_provider(VERTEX_ANTHROPIC_CONFIG, web_mode=True).generate(["Hi"])
        assert fake_litellm.last["vertex_project"] == "my-project"
        assert fake_litellm.last["vertex_location"] == "us-east5"

    def test_stores_model_name(self, fake_litellm):
        config = {"llm": {**VERTEX_ANTHROPIC_CONFIG["llm"], "model_name": "claude-opus-4@20250514"}}
        provider = get_provider(config, web_mode=True)
        assert provider.route.model == "vertex_ai/claude-opus-4@20250514"

    def test_generate_logs_vertex_anthropic(self, fake_litellm):
        fake_litellm.usage = SimpleNamespace(prompt_tokens=200, completion_tokens=100)
        provider = get_provider(VERTEX_ANTHROPIC_CONFIG, web_mode=True)
        with patch("src.cost_tracking.log_api_call") as mock_log:
            provider.generate(["Hello"])
            mock_log.assert_called_once_with("vertex-anthropic", provider.route.model, 200, 100, cost=ANY)


class TestGetProviderFactory:
    """Test get_provider() for Anthropic routes."""

    def test_anthropic_returns_litellm_provider(self):
        config = {"llm": {"provider": "anthropic", "mode": "production"}}
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}):
            provider = get_provider(config, web_mode=True)
            assert isinstance(provider, LiteLLMProvider)
            assert provider.route.name == "anthropic"

    def test_anthropic_uses_registry_default_model(self):
        config = {"llm": {"provider": "anthropic", "mode": "production"}}
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}):
            provider = get_provider(config, web_mode=True)
            assert provider.route.model == "anthropic/" + PROVIDER_REGISTRY["anthropic"]["default_model"]

    def test_anthropic_error_on_missing_key(self):
        config = {"llm": {"provider": "anthropic", "mode": "production"}}
        old_key = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
                get_provider(config, web_mode=True)
        finally:
            if old_key:
                os.environ["ANTHROPIC_API_KEY"] = old_key

    def test_vertex_anthropic_error_on_missing_config(self):
        config = {"llm": {"provider": "vertex-anthropic", "mode": "production"}}
        with pytest.raises(ValueError, match="Project ID"):
            get_provider(config, web_mode=True)


class TestGetProviderInfo:
    """Test get_provider_info() includes Anthropic providers."""

    def test_includes_anthropic(self):
        info = get_provider_info({"llm": {}})
        keys = [p["key"] for p in info]
        assert "anthropic" in keys

    def test_includes_vertex_anthropic(self):
        info = get_provider_info({"llm": {}})
        keys = [p["key"] for p in info]
        assert "vertex-anthropic" in keys

    def test_anthropic_unavailable_without_key(self):
        old_key = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            info = get_provider_info({"llm": {}})
            anthropic = [p for p in info if p["key"] == "anthropic"][0]
            assert anthropic["available"] is False
            assert "ANTHROPIC_API_KEY" in anthropic["reason"]
        finally:
            if old_key:
                os.environ["ANTHROPIC_API_KEY"] = old_key

    def test_vertex_anthropic_unavailable_without_config(self):
        info = get_provider_info({"llm": {}})
        va = [p for p in info if p["key"] == "vertex-anthropic"][0]
        assert va["available"] is False
        assert "Missing config" in va["reason"]


class TestTestProviderEndpoint:
    """Test the /api/settings/test-provider endpoint with anthropic."""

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

    def test_anthropic_without_key_fails(self, client):
        """anthropic without API key returns failure."""
        old_key = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            response = client.post(
                "/api/settings/test-provider",
                data=json.dumps({"provider": "anthropic"}),
                content_type="application/json",
            )
            data = response.get_json()
            assert data["success"] is False
        finally:
            if old_key:
                os.environ["ANTHROPIC_API_KEY"] = old_key

    def test_vertex_anthropic_without_config_fails(self, client):
        """vertex-anthropic without project config returns failure."""
        response = client.post(
            "/api/settings/test-provider",
            data=json.dumps({"provider": "vertex-anthropic"}),
            content_type="application/json",
        )
        data = response.get_json()
        assert data["success"] is False
