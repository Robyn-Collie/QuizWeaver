"""Language-model provider layer.

``LLMProvider.generate()`` is the only way to send a prompt: it runs the
privacy guard (ADR 0001), then the provider's ``_generate()``. There are two
providers: ``MockLLMProvider`` for zero-cost demos and tests, and
``LiteLLMProvider``, which reaches every real model through LiteLLM behind
the policy-routed gateway in ``src/model_gateway.py`` (ADR 0002).
"""

import base64
import logging
import mimetypes
import os
import time
from abc import ABC, abstractmethod
from typing import Any

# Keep LiteLLM offline at import time: use its bundled model price map instead
# of fetching one from GitHub. A local-first tool should not phone home.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# Provider name constants
PROVIDER_MOCK = "mock"
PROVIDER_OLLAMA = "ollama"
PROVIDER_GEMINI = "gemini"
PROVIDER_VERTEX = "vertex"
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_VERTEX_ANTHROPIC = "vertex-anthropic"
PROVIDER_OPENAI = "openai-compatible"

# API call audit log — captures exact payloads for transparency reporting
_api_audit_log = []


def get_api_audit_log():
    """Return the API audit log and clear it."""
    global _api_audit_log
    log = list(_api_audit_log)
    return log


def clear_api_audit_log():
    """Clear the API audit log."""
    global _api_audit_log
    _api_audit_log = []


def _log_api_call(
    provider_name, model, prompt_summary, response_summary, input_tokens=0, output_tokens=0, duration_ms=0, error=None
):
    """Log an API call for audit purposes."""
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "provider": provider_name,
        "model": model,
        "prompt_char_count": len(prompt_summary),
        "prompt_preview": prompt_summary[:500] + ("..." if len(prompt_summary) > 500 else ""),
        "response_char_count": len(response_summary),
        "response_preview": response_summary[:300] + ("..." if len(response_summary) > 300 else ""),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "duration_ms": duration_ms,
        "error": error,
    }
    _api_audit_log.append(entry)
    logging.getLogger("quizweaver.api_audit").info(
        f"[API CALL] {provider_name}/{model} | "
        f"in={input_tokens} out={output_tokens} | {duration_ms}ms | "
        f"prompt={len(prompt_summary)} chars"
    )


class ProviderError(Exception):
    """Raised when an LLM provider fails with a user-understandable error.

    Attributes:
        user_message: A plain-English message suitable for displaying to teachers
            via flash() or CLI output. Always includes actionable guidance.
        provider_name: Which provider triggered the error (e.g., "gemini").
        error_code: Optional HTTP status or error classification for programmatic use.
    """

    def __init__(self, user_message: str, provider_name: str = "", error_code: str = ""):
        self.user_message = user_message
        self.provider_name = provider_name
        self.error_code = error_code
        super().__init__(user_message)


def _error_for_code(code: str, provider_name: str, raw: str = "", local: bool = False) -> ProviderError:
    """Plain-language error, with what to do next, for one error class.

    ``local`` marks a model server on this computer or the school's own network
    (Ollama, a self-hosted OpenAI-compatible server): a timeout or a refused
    connection there is about that server, not the internet connection.
    """
    if local and code in ("timeout", "connection"):
        message = (
            f"The local model server for {provider_name} did not respond in time. "
            "Check that it is running and has the model available (for Ollama: `ollama ps`), then try again. "
            "A model's first load can take a minute; for large quizzes, consider reducing the question count."
            if code == "timeout"
            else f"Could not reach the local model server for {provider_name}. "
            "Make sure it is running (for Ollama: start the Ollama app or `ollama serve`) and that the "
            "route's api_base points to it."
        )
        return ProviderError(message, provider_name=provider_name, error_code=code)
    messages = {
        "auth": (
            f"Authentication failed for {provider_name}. Your API key may be incorrect or expired. "
            "Go to Settings > Setup Wizard to update it."
        ),
        "permission": (
            f"Access denied by {provider_name}. Your API key may not have permission for this model. "
            "Check your provider account settings or try a different model."
        ),
        "not_found": (
            f"Model not found on {provider_name}. The model name may be incorrect or unavailable in your region. "
            "Go to Settings to check the model name."
        ),
        "rate_limit": (
            f"Rate limit or quota exceeded on {provider_name}. Wait a moment and try again, "
            "or check your billing/quota at your provider's dashboard."
        ),
        "timeout": (
            f"{provider_name} took too long to respond. Check your internet connection and try again. "
            "For large quizzes, consider reducing the question count."
        ),
        "connection": (
            f"Could not connect to {provider_name}. Check your internet connection. "
            "If using a local provider (Ollama), make sure it is running."
        ),
        "billing": (
            f"Billing issue with {provider_name}. Check that your account has an active payment method "
            "and sufficient credits."
        ),
        "context_window": (
            f"The request was too long for this {provider_name} model. Try fewer questions, "
            "shorter lesson notes, or a model with a larger context window."
        ),
    }
    if code in messages:
        return ProviderError(messages[code], provider_name=provider_name, error_code=code)
    return ProviderError(
        f"{provider_name} error: {raw}. "
        "If this persists, try switching to a different provider in Settings, "
        "or use Mock mode for cost-free testing.",
        provider_name=provider_name,
        error_code="unknown",
    )


def _classify_provider_error(e: Exception, provider_name: str, local: bool = False) -> ProviderError:
    """Convert a raw provider exception into a ProviderError with actionable guidance.

    LiteLLM exception types are checked first; anything else falls back to
    matching the error text. ``local`` words timeouts and connection errors
    for a local model server (see ``_error_for_code``).
    """
    if isinstance(e, ProviderError):
        return e
    return _error_for_code(_error_code(e), provider_name, str(e), local=local)


def _error_code(e: Exception) -> str:
    """The error class of a raw provider exception (``unknown`` if none matches)."""
    try:
        import litellm

        typed = [
            (litellm.ContextWindowExceededError, "context_window"),
            (litellm.AuthenticationError, "auth"),
            (litellm.PermissionDeniedError, "permission"),
            (litellm.NotFoundError, "not_found"),
            (litellm.RateLimitError, "rate_limit"),
            (litellm.Timeout, "timeout"),
            (litellm.APIConnectionError, "connection"),
        ]
        for exc_type, code in typed:
            if isinstance(e, exc_type):
                return code
    except ImportError:
        pass

    msg = str(e)
    lower = msg.lower()
    if "401" in msg or "unauthorized" in lower or ("invalid" in lower and "key" in lower):
        return "auth"
    if "403" in msg or "forbidden" in lower or "permission" in lower:
        return "permission"
    if "404" in msg or "not found" in lower:
        return "not_found"
    if "429" in msg or "rate" in lower or "quota" in lower or ("resource" in lower and "exhaust" in lower):
        return "rate_limit"
    if "timeout" in lower or "timed out" in lower or "deadline" in lower:
        return "timeout"
    if "connection" in lower or "refused" in lower or "unreachable" in lower or "dns" in lower:
        return "connection"
    if "billing" in lower or "payment" in lower:
        return "billing"
    return "unknown"


class RoutePolicyError(ProviderError):
    """The selected route is less private than the task allows."""

    def __init__(self, route, task: str, required: str):
        from src.model_gateway import POLICY_DESCRIPTIONS

        super().__init__(
            f"This task ({task.replace('_', ' ')}) may only use a {required} model, but '{route.label}' is "
            f"{route.policy}. {POLICY_DESCRIPTIONS[required]} Choose a {required} model in Settings, "
            "or use Mock mode.",
            provider_name=route.name,
            error_code="route_policy",
        )
        self.route = route
        self.task = task
        self.required = required


class BudgetExceededError(ProviderError):
    """The teacher's monthly cap would be exceeded by this request."""

    def __init__(self, spent: float, cap: float, no_ledger: bool = False):
        if no_ledger:
            message = (
                f"A monthly model budget of ${cap:.2f} is set, but QuizWeaver cannot find its usage records "
                "to check it, so it did not send this request. Mock mode and local models still work."
            )
        else:
            message = (
                f"You have reached this month's model budget (${spent:.2f} of ${cap:.2f}). "
                "Mock mode and local models still work. To keep using cloud models, raise your cap in Settings."
            )
        super().__init__(message, provider_name="gateway", error_code="budget")
        self.spent = spent
        self.cap = cap


class PrivacyGuardBypassError(TypeError):
    """Raised when a provider subclass tries to override the guarded ``generate``."""


class LLMProvider(ABC):
    """
    Abstract base class for a generic LLM provider.

    ``generate()`` is final: it runs the privacy guard on every text part,
    hands the redacted prompt to the subclass's ``_generate()``, and restores
    pseudonyms in the reply. Subclasses implement ``_generate()`` only; a
    subclass that defines ``generate`` is rejected when the class is created,
    so no provider can be reached without the guard.
    """

    provider_label = "unknown"

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "generate" in cls.__dict__:
            raise PrivacyGuardBypassError(
                f"{cls.__name__} overrides LLMProvider.generate(), which would skip the privacy guard. "
                "Implement _generate() instead."
            )

    @property
    def privacy_guard(self):
        """The guard for this provider. Pattern rules only until one is attached."""
        guard = getattr(self, "_privacy_guard", None)
        if guard is None:
            from src.privacy_guard import PrivacyGuard

            guard = PrivacyGuard()
            self._privacy_guard = guard
        return guard

    @privacy_guard.setter
    def privacy_guard(self, guard):
        self._privacy_guard = guard

    def generate(self, prompt_parts: list, json_mode: bool = False) -> str:
        """
        Generate content from a list of prompt parts (text and images).

        Every text part is redacted before it reaches ``_generate()``; the
        reply has its pseudonyms restored. What was redacted is recorded in
        the redaction log for the prompt summary.

        Args:
            prompt_parts (list): A list containing strings and/or image objects.
            json_mode (bool): Whether to force JSON output.

        Returns:
            str: The generated text, with real names restored.
        """
        from src.privacy_guard import record_redaction

        safe_parts, session = self.privacy_guard.redact_parts(list(prompt_parts))
        record_redaction(self.provider_label, session.summary())
        response = self._generate(safe_parts, json_mode=json_mode)
        if isinstance(response, str):
            return session.restore(response, json_safe=json_mode)
        return response

    @abstractmethod
    def _generate(self, prompt_parts: list, json_mode: bool = False) -> str:
        """Send an already-redacted prompt to the provider. Call ``generate()``, not this."""

    @abstractmethod
    def prepare_image_context(self, image_path: str) -> Any:
        """
        Prepares an image from a file path into a format suitable for the LLM's generate method.
        This abstracts away provider-specific image handling (e.g., uploading, converting).

        Args:
            image_path (str): The path to the image file.

        Returns:
            Any: A representation of the image context understood by the provider's generate method.
        """
        pass


class MockLLMProvider(LLMProvider):
    """
    Mock implementation of LLMProvider for cost-free development and testing.
    Returns fabricated but realistic responses without making external API calls.
    """

    provider_label = "mock"

    def __init__(self):
        """Initialize mock provider (no API keys needed)."""
        from src.mock_responses import get_mock_response

        self._get_mock_response = get_mock_response
        self._call_count = 0

    def _generate(self, prompt_parts: list, json_mode: bool = False) -> str:
        """
        Generate fabricated content based on prompt context.

        Args:
            prompt_parts: List of prompt parts (text and images)
            json_mode: Whether to return JSON (always True for mock)

        Returns:
            Fabricated but realistic JSON response
        """
        self._call_count += 1

        # Use mock_responses module to generate realistic responses
        response = self._get_mock_response(prompt_parts=prompt_parts, json_mode=json_mode)

        return response

    def prepare_image_context(self, image_path: str) -> Any:
        """
        Prepare a mock image context (no actual image loading).

        Args:
            image_path: Path to image file

        Returns:
            Mock image object (string representation)
        """
        # Return a mock image object that won't cause errors
        return f"<MockImage: {image_path}>"


class LiteLLMProvider(LLMProvider):
    """Every real model, through one client: LiteLLM, behind the gateway.

    The route says which model and what data policy applies. Before each call
    the gateway checks the teacher's monthly cap; after it, tokens, cost and
    latency go to the usage ledger, the cost log and the audit log.
    """

    provider_label = "litellm"

    def __init__(self, route, config=None, task: str = "general", teacher_id=None):
        self.route = route
        self.task = task
        self.teacher_id = teacher_id
        self._config = config or {}
        self._model_name = route.model
        self.provider_label = route.name
        llm = self._config.get("llm", {}) or {}
        self.timeout = float(llm.get("timeout_seconds", 120))
        self.num_retries = int(llm.get("num_retries", 2))

    def _completion_kwargs(self, prompt_parts: list, json_mode: bool) -> dict:
        content = []
        for part in prompt_parts:
            if isinstance(part, str):
                content.append({"type": "text", "text": part})
            elif isinstance(part, dict) and part.get("type") in ("text", "image_url"):
                content.append(part)
            # Unknown part types are skipped, as before.
        messages = [{"role": "user", "content": content}]
        kwargs: dict = {
            "model": self.route.model,
            "messages": messages,
            "timeout": self.timeout,
            "num_retries": self.num_retries,
            "drop_params": True,
        }
        if json_mode:
            messages.insert(0, {"role": "system", "content": "Respond only with valid JSON."})
            kwargs["response_format"] = {"type": "json_object"}
        if self.route.api_base:
            kwargs["api_base"] = self.route.api_base
        api_key = self.route.resolved_api_key()
        if api_key:
            kwargs["api_key"] = api_key
        for key, value in self.route.extra.items():
            if value is not None:
                kwargs[key] = value
        return kwargs

    def _cost(self, response, input_tokens: int, output_tokens: int) -> float:
        if self.route.is_free:
            return 0.0
        from src.cost_tracking import estimate_cost

        try:
            import litellm

            cost = float(litellm.completion_cost(completion_response=response) or 0.0)
        except Exception:
            cost = 0.0
        # A cloud call is never free: if LiteLLM has no price for this model,
        # fall back to QuizWeaver's own estimate rather than record $0.
        return cost if cost > 0 else estimate_cost(self.route.model.split("/", 1)[-1], input_tokens, output_tokens)

    def _generate(self, prompt_parts: list, json_mode: bool = False) -> str:
        import litellm

        from src.cost_tracking import estimate_cost, estimate_tokens, log_api_call
        from src.model_gateway import check_budget, policy_allows, record_usage, required_policy

        # Re-check the data policy at send time, not only when the provider
        # was built, in case the task changed since.
        required = required_policy(self.task, self._config)
        if not policy_allows(self.route.policy, required):
            raise RoutePolicyError(self.route, self.task, required)

        prompt_text = " ".join(p for p in prompt_parts if isinstance(p, str))
        if not self.route.is_free:
            est = estimate_cost(self.route.model.split("/", 1)[-1], estimate_tokens(prompt_text), 0)
            check_budget(self._config, self.route, self.teacher_id, estimated_cost=est)

        start = time.time()
        try:
            response = litellm.completion(**self._completion_kwargs(prompt_parts, json_mode))
        except Exception as e:
            duration_ms = int((time.time() - start) * 1000)
            _log_api_call(self.route.name, self.route.model, prompt_text, "", 0, 0, duration_ms, error=str(e))
            raise _classify_provider_error(e, self.route.label or self.route.name, local=not self.route.is_cloud) from e

        duration_ms = int((time.time() - start) * 1000)
        choices = getattr(response, "choices", None) or []
        if not choices:
            _log_api_call(self.route.name, self.route.model, prompt_text, "", 0, 0, duration_ms, error="empty reply")
            raise _error_for_code("unknown", self.route.label or self.route.name, "the model returned no answer")
        text = choices[0].message.content or ""
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        output_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        cost = self._cost(response, input_tokens, output_tokens)

        try:
            record_usage(
                self._config, self.route, self.task, self.teacher_id, input_tokens, output_tokens, cost, duration_ms
            )
        except Exception:
            # The call is already paid for: keep the answer, and log loudly.
            logging.getLogger(__name__).warning("Could not record model usage for budgets", exc_info=True)
        if usage:
            try:
                # Pass the gateway's cost so the cost log agrees with the ledger
                # (a free local route is $0, not priced from the table).
                log_api_call(self.route.name, self.route.model, input_tokens, output_tokens, cost=cost)
            except Exception:
                logging.getLogger(__name__).debug("cost log write failed", exc_info=True)
        _log_api_call(self.route.name, self.route.model, prompt_text, text, input_tokens, output_tokens, duration_ms)
        return text

    def prepare_image_context(self, image_path: str) -> Any:
        """Encode an image as a base64 data URL (OpenAI format; LiteLLM translates per provider)."""
        mime_type, _ = mimetypes.guess_type(image_path)
        if not mime_type:
            mime_type = "image/png"
        with open(image_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        return {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}}


# --- Provider Registry ---
# Metadata for the provider picker and for building a gateway route from a
# legacy ``llm.provider`` setting. ``litellm_prefix`` + model name is the
# LiteLLM model string. ``policy`` is the default data-policy tag; a district
# with a zero-retention agreement declares that in model_routes.yaml.
# Update default_model when providers deprecate model versions.

PROVIDER_REGISTRY = {
    "mock": {
        "label": "Mock (Development)",
        "description": "Zero-cost fabricated responses for testing",
        "category": "built-in",
        "policy": "local",
    },
    "ollama": {
        "label": "Ollama (Local)",
        "description": "Free models running on this computer or your own server",
        "category": "local",
        "litellm_prefix": "ollama_chat",
        "default_base_url": "http://localhost:11434",
        "uses_base_url": True,
        "default_model": "llama3.1:8b",
        "policy": "local",
    },
    "gemini": {
        "label": "Google Gemini Flash",
        "description": "Fast, cost-effective model via Gemini API",
        "category": "built-in",
        "env_var": "GEMINI_API_KEY",
        "key_name": "Gemini",
        "litellm_prefix": "gemini",
        "default_model": "gemini-2.5-flash",
        "policy": "standard",
    },
    "gemini-pro": {
        "label": "Google Gemini Pro",
        "description": "Advanced model via Gemini API",
        "category": "built-in",
        "env_var": "GEMINI_API_KEY",
        "key_name": "Gemini",
        "litellm_prefix": "gemini",
        "default_model": "gemini-2.5-pro",
        "policy": "standard",
    },
    "gemini-3-flash": {
        "label": "Google Gemini 3 Flash",
        "description": "Latest generation fast model (preview)",
        "category": "built-in",
        "env_var": "GEMINI_API_KEY",
        "key_name": "Gemini",
        "litellm_prefix": "gemini",
        "default_model": "gemini-3-flash-preview",
        "policy": "standard",
    },
    "gemini-3-pro": {
        "label": "Google Gemini 3 Pro",
        "description": "Latest generation advanced model (preview)",
        "category": "built-in",
        "env_var": "GEMINI_API_KEY",
        "key_name": "Gemini",
        "litellm_prefix": "gemini",
        "default_model": "gemini-3-pro-preview",
        "policy": "standard",
    },
    "vertex": {
        "label": "Google Vertex AI",
        "description": "Enterprise Gemini via Google Cloud",
        "category": "built-in",
        "requires_config": ["vertex_project_id", "vertex_location"],
        "litellm_prefix": "vertex_ai",
        "default_model": "gemini-2.5-flash",
        "policy": "standard",
    },
    "anthropic": {
        "label": "Anthropic Claude",
        "description": "Claude Sonnet via Anthropic API",
        "category": "built-in",
        "env_var": "ANTHROPIC_API_KEY",
        "key_name": "Anthropic",
        "litellm_prefix": "anthropic",
        "default_model": "claude-sonnet-4-20250514",
        "policy": "standard",
    },
    "vertex-anthropic": {
        "label": "Vertex AI (Claude)",
        "description": "Claude via Google Cloud Vertex AI",
        "category": "built-in",
        "requires_config": ["vertex_project_id", "vertex_location"],
        "litellm_prefix": "vertex_ai",
        "default_model": "claude-sonnet-4@20250514",
        "policy": "standard",
    },
    "openai": {
        "label": "OpenAI",
        "description": "GPT-4o, GPT-4, etc. via OpenAI API",
        "category": "openai-compatible",
        "env_var": "OPENAI_API_KEY",
        "key_name": "OpenAI",
        "litellm_prefix": "openai",
        "default_base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o",
        "policy": "standard",
    },
    "openai-compatible": {
        "label": "Custom (OpenAI-Compatible)",
        "description": "Any OpenAI-compatible API (Ollama, Mistral, OpenRouter, etc.)",
        "category": "openai-compatible",
        "litellm_prefix": "openai",
        "uses_base_url": True,
        "default_model": "default",
        "policy": "standard",
    },
}

# Backward-compat aliases: old provider names -> current names
_PROVIDER_ALIASES = {
    # No aliases for gemini-3-flash / gemini-3-pro -- they have their own registry entries
}


def _resolve_provider_name(name):
    """Resolve backward-compatible provider aliases."""
    return _PROVIDER_ALIASES.get(name, name)


def _google_auth_available() -> bool:
    try:
        import google.auth  # noqa: F401

        return True
    except ImportError:
        return False


def get_provider_info(config):
    """
    Return a list of provider info dicts with availability status.

    Args:
        config: Application configuration dictionary

    Returns:
        List of dicts with keys: key, label, description, available, reason, policy
    """
    llm_config = config.get("llm", {})
    current_provider = _resolve_provider_name(llm_config.get("provider", "mock"))
    result = []
    for key, meta in PROVIDER_REGISTRY.items():
        info = {
            "key": key,
            "label": meta["label"],
            "description": meta["description"],
            "available": True,
            "reason": "",
            "policy": meta.get("policy", "standard"),
        }

        if key in ("mock", "ollama"):
            # Always listed as available; Ollama gives a clear error if it is not running
            pass
        elif meta.get("env_var"):
            env_val = os.getenv(meta["env_var"]) or ""
            # Only fall back to shared api_key if this IS the currently selected provider
            if not env_val and key == current_provider:
                env_val = llm_config.get("api_key", "")
            if not env_val:
                info["available"] = False
                info["reason"] = f"Set {meta['env_var']} or enter API key in settings"
        elif meta.get("requires_config"):
            if not _google_auth_available():
                info["available"] = False
                info["reason"] = "google-auth not installed"
            else:
                for cfg_key in meta["requires_config"]:
                    if not llm_config.get(cfg_key):
                        info["available"] = False
                        info["reason"] = f"Missing config: {cfg_key}"
                        break
        elif key == "openai-compatible":
            # Available if user has configured base_url and api_key
            if not llm_config.get("base_url") or not llm_config.get("api_key"):
                info["available"] = False
                info["reason"] = "Configure base URL and API key in settings"

        result.append(info)
    return result


def _select_route(config):
    """The route this config asks for: a named ``llm.route``, else the legacy provider."""
    from src.model_gateway import available_routes, legacy_route

    llm_config = config.get("llm", {}) or {}
    route_name = llm_config.get("route")
    if route_name:
        routes = available_routes(config)
        if route_name not in routes:
            raise ValueError(
                f"Unknown model route '{route_name}'. Check model_routes.yaml or llm.routes in config.yaml."
            )
        return routes[route_name]
    legacy = dict(config)
    legacy["llm"] = {**llm_config, "provider": _resolve_provider_name(llm_config.get("provider", "mock"))}
    return legacy_route(legacy, PROVIDER_REGISTRY)


def selected_route(config):
    """The route a request from *config* would use (public wrapper for meters and previews)."""
    return _select_route(config)


def _check_route_credentials(route, config):
    """Raise the same plain-language errors the old adapters raised."""
    llm_config = config.get("llm", {}) or {}
    meta = PROVIDER_REGISTRY.get(route.name, {})
    if meta.get("env_var") and not route.resolved_api_key():
        raise ValueError(
            f"No {meta.get('key_name', route.label)} API key found. Go to Settings > Setup Wizard to enter your "
            f"API key, or set the {meta['env_var']} environment variable."
        )
    if route.api_key_env and not route.resolved_api_key():
        raise ValueError(
            f"The model route '{route.label or route.name}' needs an API key in the {route.api_key_env} "
            "environment variable. Add it to your .env file."
        )
    if meta.get("requires_config"):
        if not _google_auth_available():
            raise ImportError("Google Cloud authentication is not installed. Run: pip install google-auth")
        if not llm_config.get("vertex_project_id") or not llm_config.get("vertex_location"):
            label = "Vertex AI (Claude)" if route.name == "vertex-anthropic" else "Vertex AI"
            raise ValueError(
                f"{label} requires a Google Cloud Project ID and Region. Go to Settings to enter these, "
                "or use the Setup Wizard for step-by-step guidance."
            )
    if route.name == "openai-compatible" and not route.api_base:
        raise ValueError(
            "No API endpoint URL configured for your custom provider. Go to Settings and enter the Base URL "
            "(e.g., http://localhost:11434/v1 for Ollama)."
        )


def _mock_route():
    from src.model_gateway import POLICY_LOCAL, Route

    return Route(name="mock", model="mock", policy=POLICY_LOCAL, label="Mock (Development)")


def get_provider(config, web_mode=False, task="general", teacher_id=None):
    """Return a guarded provider for *task*, reached through the model gateway.

    Steps, in order:

    1. Pick the route: ``llm.route`` from model_routes.yaml/config, or the
       legacy ``llm.provider`` mapped through ``PROVIDER_REGISTRY``.
    2. Refuse the route if it is less private than *task* allows
       (``RoutePolicyError``).
    3. In development mode on the CLI, ask before spending real money
       (declining switches to Mock).
    4. Attach the privacy guard built from stored rosters and the never-send
       list (ADR 0001).

    Args:
        config: Application configuration dictionary.
        web_mode: If True, skip the interactive input() approval gate.
        task: Request type (see ``model_gateway.TASK_POLICIES``).
        teacher_id: User id for budget caps; defaults to the logged-in teacher.

    Returns:
        LLMProvider: ``MockLLMProvider`` or ``LiteLLMProvider``.

    Raises:
        RoutePolicyError: The route is below the task's data policy.
        ValueError: Unknown provider or route, or a missing API key or setting.
    """
    from src.model_gateway import get_current_teacher, policy_allows, required_policy
    from src.privacy_guard import build_guard

    route = _select_route(config)
    required = required_policy(task, config)
    if not policy_allows(route.policy, required):
        raise RoutePolicyError(route, task, required)

    if not route.is_free:
        mode = config.get("llm", {}).get("mode", "development")
        if mode == "development" and not web_mode:
            print("\n[WARNING] Using real API - costs will be incurred!")
            print(f"   Provider: {route.name}")
            print("   To use cost-free mock provider, set llm.provider: 'mock' in config.yaml")
            print("   Continue with real API? (yes/no): ", end="")

            # In automated environments, default to no
            try:
                response = input().strip().lower()
                if response != "yes":
                    print("\n   Switching to mock provider for cost-free development.")
                    route = _mock_route()
            except (EOFError, KeyboardInterrupt):
                print("\n   No input received. Switching to mock provider.")
                route = _mock_route()

    if route.is_mock:
        provider = MockLLMProvider()
    else:
        _check_route_credentials(route, config)
        provider = LiteLLMProvider(
            route,
            config=config,
            task=task,
            teacher_id=teacher_id if teacher_id is not None else get_current_teacher(),
        )
    provider.route = route
    provider.task = task
    provider.privacy_guard = build_guard(config)
    return provider
