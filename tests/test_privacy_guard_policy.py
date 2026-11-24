"""Policy tests: no code path may reach a model provider without the privacy guard.

These tests fail CI if someone:

1. adds a provider class that overrides ``LLMProvider.generate`` (the guarded
   entry point) instead of implementing ``_generate``;
2. constructs a provider SDK client, or a concrete provider class, anywhere
   outside ``src/llm_provider.py`` (so it would skip ``get_provider``, which
   attaches the roster-aware guard);
3. adds a provider to ``PROVIDER_REGISTRY`` whose request reaches the SDK
   with a roster name still in it.

All names are synthetic.
"""

import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import llm_provider
from src.database import Class
from src.llm_provider import LLMProvider, PrivacyGuardBypassError, get_provider
from src.privacy_terms import set_roster

SRC = Path(__file__).resolve().parent.parent / "src"
PROVIDER_MODULE = SRC / "llm_provider.py"

# Outbound clients that would carry prompt text off the machine.
SDK_CONSTRUCTORS = {
    "Client",  # google.genai.Client
    "OpenAI",
    "AsyncOpenAI",
    "Anthropic",
    "AsyncAnthropic",
    "AnthropicVertex",
    "GenerativeModel",  # legacy google SDK
    "completion",  # litellm.completion
    "acompletion",
}

# Modules allowed to talk to an outside service without the provider layer,
# each with the reason. Adding an entry here should be a reviewed decision.
ALLOWED_OUTSIDE_PROVIDER_LAYER = {
    # Imagen prompts: redacted inside generate_image() before the call.
    "image_gen.py": "redacts its prompt with build_guard() before calling Imagen",
}

ROSTER_NAME = "Avery Quill"


def _src_files():
    return [p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts]


def _called_name(node: ast.Call):
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


# ---------------------------------------------------------------------------
# 1. Class structure
# ---------------------------------------------------------------------------


def _all_subclasses(cls):
    out = set()
    for sub in cls.__subclasses__():
        out.add(sub)
        out |= _all_subclasses(sub)
    return out


def test_generate_is_defined_only_on_base_class():
    for cls in _all_subclasses(LLMProvider):
        assert "generate" not in cls.__dict__, f"{cls.__name__} overrides the guarded generate()"


def test_every_shipped_provider_implements_private_generate():
    shipped = [
        obj
        for obj in vars(llm_provider).values()
        if isinstance(obj, type) and issubclass(obj, LLMProvider) and obj is not LLMProvider
    ]
    assert len(shipped) >= 6
    for cls in shipped:
        assert "_generate" in cls.__dict__, f"{cls.__name__} must implement _generate()"
        assert cls.provider_label != "unknown", f"{cls.__name__} needs a provider_label for the redaction log"


def test_subclass_overriding_generate_is_rejected():
    with pytest.raises(PrivacyGuardBypassError):

        class SneakyProvider(LLMProvider):  # noqa: F841
            def generate(self, prompt_parts, json_mode=False):
                return "unguarded"

            def _generate(self, prompt_parts, json_mode=False):
                return ""

            def prepare_image_context(self, image_path):
                return None


def test_base_generate_runs_guard_before_private_generate():
    """Read the source of LLMProvider.generate: redact must come before _generate."""
    tree = ast.parse(PROVIDER_MODULE.read_text(encoding="utf-8"))
    base = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LLMProvider")
    gen = next(n for n in base.body if isinstance(n, ast.FunctionDef) and n.name == "generate")
    calls = [(_called_name(n), n.lineno) for n in ast.walk(gen) if isinstance(n, ast.Call)]
    redact_line = min(line for name, line in calls if name == "redact_parts")
    send_line = min(line for name, line in calls if name == "_generate")
    assert redact_line < send_line


# ---------------------------------------------------------------------------
# 2. Source scan: no side doors
# ---------------------------------------------------------------------------


def test_sdk_clients_built_only_in_provider_layer():
    offenders = []
    for path in _src_files():
        if path == PROVIDER_MODULE or path.name in ALLOWED_OUTSIDE_PROVIDER_LAYER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _called_name(node) in SDK_CONSTRUCTORS:
                offenders.append(f"{path.relative_to(SRC)}:{node.lineno} {_called_name(node)}()")
    assert not offenders, "Provider SDK clients built outside src/llm_provider.py:\n" + "\n".join(offenders)


def test_private_generate_called_only_by_base_class():
    offenders = []
    for path in _src_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _called_name(node) == "_generate" and path != PROVIDER_MODULE:
                offenders.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert not offenders, "_generate() bypasses the guard; call generate():\n" + "\n".join(offenders)


def test_concrete_providers_built_only_by_factory():
    """Direct construction would skip get_provider(), which attaches the roster guard."""
    names = {
        name
        for name, obj in vars(llm_provider).items()
        if isinstance(obj, type) and issubclass(obj, LLMProvider) and obj is not LLMProvider
    }
    offenders = []
    for path in _src_files():
        if path == PROVIDER_MODULE:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _called_name(node) in names:
                offenders.append(f"{path.relative_to(SRC)}:{node.lineno} {_called_name(node)}()")
    assert not offenders, "Use get_provider() instead of building providers directly:\n" + "\n".join(offenders)


def test_allowed_modules_actually_redact():
    for filename in ALLOWED_OUTSIDE_PROVIDER_LAYER:
        source = (SRC / filename).read_text(encoding="utf-8")
        assert "build_guard(" in source and "redact_parts(" in source, filename


def test_image_prompt_is_redacted_before_imagen():
    from src import image_gen

    captured = {}

    class FakeModel:
        def generate_images(self, prompt, **kwargs):
            captured["prompt"] = prompt
            return []

    with (
        patch.object(image_gen, "_VERTEX_AVAILABLE", True),
        patch.object(image_gen, "vertexai", MagicMock(), create=True),
        patch.object(image_gen, "ImageGenerationModel", MagicMock(from_pretrained=lambda *_: FakeModel()), create=True),
        patch.object(image_gen, "GENERATED_IMAGES_DIR", "generated_images_test_tmp"),
    ):
        try:
            image_gen.generate_image(prompt="Diagram for aq@example.org", project_id="p", location="us-central1")
        finally:
            import shutil

            shutil.rmtree("generated_images_test_tmp", ignore_errors=True)
    assert captured["prompt"] == "Diagram for [EMAIL-1]"


# ---------------------------------------------------------------------------
# 3. End to end at the SDK boundary, for every registered provider
# ---------------------------------------------------------------------------


def _fake_response(reply):
    """One object that satisfies every SDK response shape the adapters read."""
    resp = MagicMock()
    resp.text = reply  # google-genai
    resp.usage_metadata = None
    resp.usage = None
    resp.choices = [MagicMock(message=MagicMock(content=reply))]  # openai
    resp.content = [MagicMock(text=reply)]  # anthropic
    return resp


def _fake_client(calls, reply):
    client = MagicMock()

    def record(*args, **kwargs):
        calls.append(repr(args) + repr(kwargs))
        return _fake_response(reply)

    client.models.generate_content.side_effect = record
    client.chat.completions.create.side_effect = record
    client.messages.create.side_effect = record
    return client


@pytest.fixture
def roster_config(db_session):
    session, path = db_session
    cls = Class(name="Block 2", grade_level="7th Grade", subject="Science")
    session.add(cls)
    session.commit()
    set_roster(session, cls.id, [ROSTER_NAME])
    return path


@pytest.mark.parametrize("provider_key", sorted(llm_provider.PROVIDER_REGISTRY))
def test_registered_provider_never_receives_roster_name(provider_key, roster_config, monkeypatch):
    for var in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(var, "test-key-not-real")
    calls = []
    reply = "Questions for Student A"
    factory = lambda *a, **k: _fake_client(calls, reply)  # noqa: E731

    patches = [patch("openai.OpenAI", factory)]
    try:
        import google.genai

        patches.append(patch.object(google.genai, "Client", factory))
    except ImportError:
        pass
    try:
        import anthropic

        patches.append(patch.object(anthropic, "Anthropic", factory))
        patches.append(patch.object(anthropic, "AnthropicVertex", factory))
    except ImportError:
        pass
    for p in patches:
        p.start()
    try:
        config = {
            "llm": {
                "provider": provider_key,
                "mode": "production",
                "api_key": "test-key-not-real",
                "base_url": "http://localhost:11434/v1",
                "vertex_project_id": "demo-project",
                "vertex_location": "us-central1",
            },
            "paths": {"database_file": roster_config},
        }
        try:
            provider = get_provider(config, web_mode=True)
        except ImportError:
            pytest.skip(f"SDK for {provider_key} not installed")
        result = provider.generate([f"Write a quiz. {ROSTER_NAME} needs extra support."])
    finally:
        for p in patches:
            p.stop()

    sent = "\n".join(calls)
    if provider_key != "mock":
        assert calls, f"{provider_key} never reached the SDK boundary in this test"
        assert "Student A" in sent
    assert ROSTER_NAME not in sent
    assert "Avery" not in sent and "Quill" not in sent
    if provider_key != "mock":
        assert result == f"Questions for {ROSTER_NAME}"
