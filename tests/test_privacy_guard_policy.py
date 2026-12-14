"""Policy tests: no code path may reach a model provider without the privacy guard.

These tests fail CI if someone:

1. adds a provider class that overrides ``LLMProvider.generate`` (the guarded
   entry point) instead of implementing ``_generate``;
2. constructs a provider SDK client, or a concrete provider class, anywhere
   outside ``src/llm_provider.py`` (so it would skip ``get_provider``, which
   attaches the roster-aware guard);
3. adds a provider to ``PROVIDER_REGISTRY`` whose request reaches the SDK
   with a roster name still in it;
4. adds a network text-to-speech path that does not pass the guard, or lets
   cloud speech run without the install opting in (ADR 0012).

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
    "gTTS",  # gtts.gTTS: quiz text to Google's speech service (ADR 0012)
}

# Modules allowed to talk to an outside service without the provider layer,
# each with the reason. Adding an entry here should be a reviewed decision.
ALLOWED_OUTSIDE_PROVIDER_LAYER = {
    # Imagen prompts: redacted inside generate_image() before the call.
    "image_gen.py": "redacts its prompt with build_guard() before calling Imagen",
    # Cloud speech: refuses any text the guard would change (ADR 0012).
    "tts_generator.py": "checks each question with build_guard() and sends only text it clears",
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
    assert {c.__name__ for c in shipped} >= {"MockLLMProvider", "LiteLLMProvider"}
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
        assert "build_guard(" in source, filename
        assert "redact_parts(" in source or "redact_text(" in source, filename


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


def _fake_completion(calls, reply):
    """Stand-in for litellm.completion that records exactly what would be sent."""

    def completion(**kwargs):
        calls.append(repr(kwargs))
        return MagicMock(choices=[MagicMock(message=MagicMock(content=reply))], usage=None)

    return completion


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
    monkeypatch.setattr("litellm.completion", _fake_completion(calls, reply))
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
    provider = get_provider(config, web_mode=True)
    result = provider.generate([f"Write a quiz. {ROSTER_NAME} needs extra support."])

    sent = "\n".join(calls)
    if provider_key != "mock":
        assert calls, f"{provider_key} never reached litellm.completion in this test"
        assert "Student A" in sent
        assert result == f"Questions for {ROSTER_NAME}"
    assert ROSTER_NAME not in sent
    assert "Avery" not in sent and "Quill" not in sent


def test_named_route_never_receives_roster_name(roster_config, monkeypatch):
    calls = []
    monkeypatch.setattr("litellm.completion", _fake_completion(calls, "ok"))
    config = {"llm": {"route": "local-ollama"}, "paths": {"database_file": roster_config}}
    get_provider(config, web_mode=True).generate([f"{ROSTER_NAME} asked a question"])
    assert calls and ROSTER_NAME not in calls[0] and "Student A" in calls[0]


# ---------------------------------------------------------------------------
# 4. Network text-to-speech (ADR 0012)
# ---------------------------------------------------------------------------

TTS_MODULE = SRC / "tts_generator.py"
ROOT = SRC.parent

# Libraries that send text to a speech service off the machine. Only gtts is
# used, and only in tts_generator.py; any other one, anywhere, needs its own
# guarded path and an update to ADR 0012 first.
NETWORK_TTS_IMPORTS = {
    "gtts",
    "edge_tts",
    "elevenlabs",
    "google.cloud.texttospeech",
    "azure.cognitiveservices.speech",
}


def _python_files_to_scan():
    """Everything under src/, plus top-level scripts such as main.py."""
    return _src_files() + sorted(ROOT.glob("*.py")) + sorted((ROOT / "scripts").rglob("*.py"))


def _imported_modules(tree):
    """Yield (lineno, dotted name, alias) for every import, including ``from a import b`` as ``a.b``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, alias.asname
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.lineno, node.module, None
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}", alias.asname


def _is_network_tts(module):
    return any(module == m or module.startswith(m + ".") for m in NETWORK_TTS_IMPORTS)


def _call_sites(tree, name):
    """Innermost enclosing function name ("<module>" if none) for each call to *name*.

    Each call is counted once, however deeply functions nest, and calls in
    async functions, lambdas, class bodies and module level are all seen.
    """
    sites = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else owner
            if isinstance(child, ast.Call) and _called_name(child) == name:
                sites.append(owner)
            visit(child, inner)

    visit(tree, "<module>")
    return sites


def _function(tree, name):
    return next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def _call_lines(fn, name):
    return [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call) and _called_name(n) == name]


def test_network_tts_libraries_imported_only_as_gtts_in_tts_generator():
    offenders = []
    for path in _python_files_to_scan():
        for lineno, module, asname in _imported_modules(ast.parse(path.read_text(encoding="utf-8"))):
            if not _is_network_tts(module):
                continue
            allowed = path == TTS_MODULE and module in {"gtts", "gtts.gTTS"} and asname is None
            if not allowed:
                offenders.append(
                    f"{path.relative_to(ROOT)}:{lineno} import {module}" + (f" as {asname}" if asname else "")
                )
    assert not offenders, "Network TTS must go through src/tts_generator.py's guarded gTTS path:\n" + "\n".join(
        offenders
    )


def test_gtts_built_only_in_synthesize_cloud():
    tree = ast.parse(TTS_MODULE.read_text(encoding="utf-8"))
    assert _call_sites(tree, "gTTS") == ["_synthesize_cloud"]


def test_synthesize_cloud_called_only_after_guard_check():
    """_synthesize_cloud has one caller, and that caller runs the guard first."""
    callers = []
    for path in _python_files_to_scan():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        callers += [(path, owner) for owner in _call_sites(tree, "_synthesize_cloud")]
    assert callers == [(TTS_MODULE, "generate_question_audio")]

    tree = ast.parse(TTS_MODULE.read_text(encoding="utf-8"))
    gen = _function(tree, "generate_question_audio")
    assert min(_call_lines(gen, "_private_categories")) < min(_call_lines(gen, "_synthesize_cloud"))
    # `guard` is keyword-only with no default: there is no unguarded call.
    kwonly = dict(zip([a.arg for a in gen.args.kwonlyargs], gen.args.kw_defaults, strict=True))
    assert "guard" in kwonly and kwonly["guard"] is None

    private = _function(tree, "_private_categories")
    assert _call_lines(private, "redact_text")


def test_question_audio_reached_only_through_opt_in_and_roster_guard():
    """generate_question_audio() takes any guard, so its only caller must be
    generate_quiz_audio(), which checks the opt-in and builds the roster-aware
    guard (failing closed) before the loop."""
    callers = []
    for path in _python_files_to_scan():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        callers += [(path, owner) for owner in _call_sites(tree, "generate_question_audio")]
    assert callers == [(TTS_MODULE, "generate_quiz_audio")]

    tree = ast.parse(TTS_MODULE.read_text(encoding="utf-8"))
    quiz = _function(tree, "generate_quiz_audio")
    send_line = min(_call_lines(quiz, "generate_question_audio"))
    assert min(_call_lines(quiz, "is_cloud_tts_enabled")) < send_line
    assert min(_call_lines(quiz, "build_guard")) < send_line
    # The guard handed on is the one build_guard() made, not a fresh empty one.
    assert not _call_lines(quiz, "PrivacyGuard")


@pytest.fixture
def gtts_calls(monkeypatch):
    """Replace gTTS with a recorder. Nothing reaches the network."""
    from src import tts_generator

    sent = []

    class FakeGTTS:
        def __init__(self, text, lang="en", **kwargs):
            sent.append(text)

        def save(self, path):
            with open(path, "wb") as f:
                f.write(b"fake mp3")

    monkeypatch.setattr(tts_generator, "TTS_AVAILABLE", True)
    monkeypatch.setattr(tts_generator, "gTTS", FakeGTTS, raising=False)
    return sent


TTS_QUESTIONS = [
    {"id": 1, "text": "Which organelle makes energy for the cell?", "options": ["Nucleus", "Mitochondria"]},
    {"id": 2, "text": f"{ROSTER_NAME} measured 5 grams. What is the mass?"},
    {"id": 3, "text": "Quill's plant grew toward the light. Why?"},
    {"id": 4, "text": "Email answers to aq@example.org"},
    {"id": 5, "text": "Explain photosynthesis.", "options": ["Avery's idea", "Light to sugar"]},
    {"id": 6, "text": "Who planted it? <b>&#65;very&nbsp;Q&#117;ill</b>"},
]


def test_cloud_tts_never_sends_roster_name_or_placeholder(roster_config, gtts_calls, tmp_path):
    from src.privacy_guard import build_guard
    from src.tts_generator import generate_quiz_audio

    config = {"paths": {"database_file": roster_config}, "tts": {"cloud_enabled": True}}
    result = generate_quiz_audio(TTS_QUESTIONS, str(tmp_path), config=config)

    sent = "\n".join(gtts_calls)
    assert gtts_calls, "the clean question should still be voiced"
    assert "Avery" not in sent and "Quill" not in sent and "@" not in sent
    assert "Student A" not in sent and "[EMAIL" not in sent
    assert sorted(result.generated) == [1]
    assert sorted(s.question_id for s in result.skipped) == [2, 3, 4, 5, 6]
    # Every string that did go out is one the guard leaves unchanged.
    guard = build_guard(config)
    for text in gtts_calls:
        from src.privacy_guard import RedactionSession

        session = RedactionSession()
        assert guard.redact_text(text, session) == text and not session.redactions
    # Skipped questions carry categories only, never their text.
    assert ROSTER_NAME not in repr([s.to_public_dict() for s in result.skipped])


def test_cloud_tts_removes_stale_audio_for_skipped_question(roster_config, gtts_calls, tmp_path):
    from src.tts_generator import generate_quiz_audio

    stale = tmp_path / "q2.mp3"
    stale.write_bytes(b"audio made before the roster existed")
    config = {"paths": {"database_file": roster_config}, "tts": {"cloud_enabled": True}}
    generate_quiz_audio(TTS_QUESTIONS[:2], str(tmp_path), config=config)
    assert not stale.exists()


def test_cloud_tts_fails_closed_when_roster_unreadable(gtts_calls, tmp_path):
    from src.privacy_terms import PrivateTermsUnavailableError
    from src.tts_generator import generate_quiz_audio

    err = PrivateTermsUnavailableError("QuizWeaver could not read your class rosters.")
    config = {"paths": {"database_file": "x.db"}, "tts": {"cloud_enabled": True}}
    with patch("src.privacy_terms.load_private_terms", side_effect=err), pytest.raises(PrivateTermsUnavailableError):
        generate_quiz_audio(TTS_QUESTIONS[:1], str(tmp_path), config=config)
    assert gtts_calls == []


@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"tts": None},
        {"tts": {}},
        {"tts": {"cloud_enabled": False}},
        {"tts": {"cloud_enabled": "yes"}},
        {"tts": True},
        {"tts": "on"},
        {"tts": ["cloud_enabled"]},
    ],
)
def test_cloud_tts_off_unless_opted_in(config, gtts_calls, tmp_path):
    from src.tts_generator import TTSDisabledError, generate_quiz_audio

    with pytest.raises(TTSDisabledError):
        generate_quiz_audio(TTS_QUESTIONS[:1], str(tmp_path), config=config)
    assert gtts_calls == []
