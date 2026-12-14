"""Server-side text-to-speech generation for quiz audio exports.

Uses gTTS, which sends the text to Google's speech service. Because that
text leaves the machine, this module follows ADR 0012:

* Cloud speech is **off unless the install opts in** with
  ``tts.cloud_enabled: true`` in ``config.yaml``.
* Every string is passed through the same deterministic privacy guard as
  model prompts (``build_guard``, ADR 0001) before any network call. If the
  roster cannot be read the whole job is refused (fail closed).
* A question in which the guard finds anything (a roster name, an email, an
  ID-like number, a never-send term, ...) is **not sent and not voiced**.
  Speaking "Student A" aloud would be wrong, and sending the original would
  leak it. The teacher gets the list of skipped questions and the reason.
* Only :func:`_synthesize_cloud` constructs ``gTTS``, and only
  :func:`generate_question_audio` calls it, after the guard has cleared the
  exact text being sent. ``tests/test_privacy_guard_policy.py`` enforces this.

Audio files are stored under ``uploads/audio/{quiz_id}/`` and can be
served individually or bundled into a ZIP download.
"""

from __future__ import annotations

import html
import logging
import os
import re
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from src.privacy_guard import CATEGORY_REASONS, PrivacyGuard, RedactionSession, build_guard

logger = logging.getLogger(__name__)

try:
    from gtts import gTTS  # type: ignore[import-untyped]  # gtts ships no type hints

    TTS_AVAILABLE = True
except ImportError:  # pragma: no cover - gTTS is in requirements.txt
    TTS_AVAILABLE = False

# Hard cap to prevent runaway file generation.
MAX_QUESTIONS_PER_QUIZ = 50

CLOUD_DISABLED_MESSAGE = (
    "Server-side audio uses Google's speech service, which is turned off for this install. "
    "An administrator can turn it on with tts.cloud_enabled: true in config.yaml (see "
    "docs/adr/0012-tts-privacy.md). The browser's Read Aloud button works without it."
)
NOT_INSTALLED_MESSAGE = "gTTS is not installed. Run: pip install gtts"


class TTSDisabledError(RuntimeError):
    """Cloud speech was requested but the install has not opted in."""


class PrivateTextError(ValueError):
    """The guard found private values in text bound for cloud speech."""

    def __init__(self, categories: list[str]):
        super().__init__("Text contains values the privacy guard removes: " + ", ".join(categories))
        self.categories = categories


@dataclass
class SkippedQuestion:
    """A question the guard would not let leave the machine. Holds no original text."""

    question_id: Any
    categories: list[str]

    @property
    def reasons(self) -> list[str]:
        return [CATEGORY_REASONS.get(c, "Private value") for c in self.categories]

    def to_public_dict(self) -> dict[str, Any]:
        return {"question_id": self.question_id, "categories": self.categories, "reasons": self.reasons}


@dataclass
class AudioResult:
    """Outcome of :func:`generate_quiz_audio`."""

    generated: dict[Any, str] = field(default_factory=dict)
    skipped: list[SkippedQuestion] = field(default_factory=list)
    failed: list[Any] = field(default_factory=list)
    truncated: int = 0  # questions past MAX_QUESTIONS_PER_QUIZ, not voiced

    def __len__(self) -> int:
        return len(self.generated)


def is_tts_available() -> bool:
    """Return True if the gTTS library is installed and importable."""
    return TTS_AVAILABLE


def is_cloud_tts_enabled(config: dict[str, Any] | None) -> bool:
    """Return True only if the install opted in to cloud speech (default off)."""
    tts = (config or {}).get("tts")
    return isinstance(tts, dict) and tts.get("cloud_enabled") is True


def is_tts_enabled(config: dict[str, Any] | None) -> bool:
    """Return True if server-side audio can run: gTTS installed and opted in."""
    return TTS_AVAILABLE and is_cloud_tts_enabled(config)


def tts_unavailable_reason(config: dict[str, Any] | None) -> str | None:
    """A teacher-facing reason server-side audio is off, or None if it is on."""
    if not TTS_AVAILABLE:
        return NOT_INSTALLED_MESSAGE
    if not is_cloud_tts_enabled(config):
        return CLOUD_DISABLED_MESSAGE
    return None


def _sanitize_text(text: str | None) -> str:
    """Strip HTML tags, decode entities and collapse whitespace.

    Entities are decoded so the guard sees the same words the speech service
    would ("Avery&nbsp;Quill" is checked as "Avery Quill").
    """
    if not text:
        return ""
    # Remove HTML tags, then decode entities (&nbsp;, &#65;, ...)
    cleaned = html.unescape(re.sub(r"<[^>]+>", " ", text))
    # Collapse whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _build_question_text(question: dict[str, Any]) -> str:
    """Build the full spoken text for a question dict.

    Includes the question text and, for multiple-choice questions, the
    lettered options.
    """
    parts = []
    text = _sanitize_text(question.get("text", ""))
    if text:
        parts.append(text)

    options = question.get("options", [])
    if options:
        letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        for idx, opt in enumerate(options):
            letter = letters[idx] if idx < len(letters) else str(idx + 1)
            parts.append(f"{letter}. {_sanitize_text(str(opt))}")

    return ". ".join(parts)


def _private_categories(guard: PrivacyGuard, text: str) -> list[str]:
    """Run the guard over *text*; return the categories it found (empty if clean)."""
    session = RedactionSession()
    redacted = guard.redact_text(text, session)
    categories = sorted({r.category for r in session.redactions})
    if redacted != text and not categories:
        categories = ["unknown"]  # the guard changed the text without saying why: still refuse
    return categories


def _synthesize_cloud(cleared_text: str, output_path: str, lang: str) -> None:
    """Send *cleared_text* to Google's speech service and save the MP3.

    The only place ``gTTS`` is constructed. Call it only with text the guard
    has cleared (see :func:`generate_question_audio`).
    """
    tts = gTTS(text=cleared_text, lang=lang)
    tts.save(output_path)


def generate_question_audio(
    question_text: str,
    output_path: str,
    lang: str = "en",
    *,
    guard: PrivacyGuard,
) -> str | None:
    """Generate an MP3 for one question's text, if the guard clears it.

    Parameters
    ----------
    question_text : str
        The text to convert to speech.
    output_path : str
        Full filesystem path for the resulting .mp3 file.
    lang : str
        BCP-47 language code (default ``"en"``).
    guard : PrivacyGuard
        The roster-aware guard (``build_guard(config)``). Required: there is
        no unguarded path to the speech service.

    Returns
    -------
    str | None
        The *output_path* on success, or ``None`` if the text was empty or
        the request failed.

    Raises
    ------
    RuntimeError
        If gTTS is not installed.
    PrivateTextError
        If the guard finds anything private in the text. Nothing is sent.
    """
    if not TTS_AVAILABLE:
        raise RuntimeError(NOT_INSTALLED_MESSAGE)

    cleaned = _sanitize_text(question_text)
    if not cleaned:
        logger.warning("Empty text passed to generate_question_audio; skipping.")
        return None

    categories = _private_categories(guard, cleaned)
    if categories:
        raise PrivateTextError(categories)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    try:
        _synthesize_cloud(cleaned, output_path, lang)
        return output_path
    except Exception:
        # Never log the text itself: a log line is a copy of it.
        logger.exception("Failed to generate audio for %s", os.path.basename(output_path))
        return None


def generate_quiz_audio(
    questions: list[dict[str, Any]],
    output_dir: str,
    lang: str = "en",
    *,
    config: dict[str, Any] | None,
) -> AudioResult:
    """Generate MP3 files for every question the privacy guard clears.

    Parameters
    ----------
    questions : list[dict]
        Each dict must have ``"id"`` and ``"text"`` keys; ``"options"``
        is optional (included in the audio when present).
    output_dir : str
        Directory under which ``q{id}.mp3`` files will be created.
    lang : str
        BCP-47 language code.
    config : dict
        App config. Cloud speech must be enabled in it, and it locates the
        database the guard reads rosters and never-send terms from.

    Returns
    -------
    AudioResult
        ``generated`` maps question id to file path; ``skipped`` lists the
        questions the guard held back (with categories, never the text);
        ``failed`` lists ids whose request failed.

    Raises
    ------
    RuntimeError
        If gTTS is not installed.
    TTSDisabledError
        If the install has not opted in to cloud speech.
    PrivateTermsUnavailableError
        If the roster cannot be read. Nothing is sent.
    """
    if not TTS_AVAILABLE:
        raise RuntimeError(NOT_INSTALLED_MESSAGE)
    if not is_cloud_tts_enabled(config):
        raise TTSDisabledError(CLOUD_DISABLED_MESSAGE)

    # Fails closed: raises PrivateTermsUnavailableError before any request.
    guard = build_guard(config)

    os.makedirs(output_dir, exist_ok=True)
    result = AudioResult()

    result.truncated = max(0, len(questions) - MAX_QUESTIONS_PER_QUIZ)
    for q in questions[:MAX_QUESTIONS_PER_QUIZ]:
        q_id = q.get("id")
        filepath = os.path.join(output_dir, f"q{q_id}.mp3")
        # Drop audio from an earlier run first, so a question that is now
        # skipped, empty or failing never keeps old audio that would be served
        # or exported.
        if os.path.isfile(filepath):
            os.remove(filepath)

        spoken = _build_question_text(q)
        if not spoken:
            continue

        try:
            path = generate_question_audio(spoken, filepath, lang=lang, guard=guard)
        except PrivateTextError as exc:
            result.skipped.append(SkippedQuestion(q_id, exc.categories))
            continue
        if path:
            result.generated[q_id] = path
        else:
            result.failed.append(q_id)

    if result.skipped:
        logger.info(
            "Cloud TTS held back %d question(s) the privacy guard flagged: %s",
            len(result.skipped),
            ", ".join(str(s.question_id) for s in result.skipped),
        )
    return result


def bundle_audio_zip(audio_dir: str, quiz_title: str = "quiz") -> BytesIO:
    """Create an in-memory ZIP of all MP3 files in *audio_dir*.

    Returns
    -------
    BytesIO
        A seeked-to-zero BytesIO buffer containing the ZIP archive.
    """
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if os.path.isdir(audio_dir):
            for fname in sorted(os.listdir(audio_dir)):
                if fname.lower().endswith(".mp3"):
                    fpath = os.path.join(audio_dir, fname)
                    zf.write(fpath, f"{quiz_title}_audio/{fname}")
    buf.seek(0)
    return buf


def cleanup_quiz_audio(quiz_id: Any, base_dir: str = "uploads/audio") -> None:
    """Remove all generated audio files for a quiz.

    Safe to call even when the directory does not exist.
    """
    audio_dir = os.path.join(base_dir, str(quiz_id))
    if not os.path.isdir(audio_dir):
        return
    for fname in os.listdir(audio_dir):
        fpath = os.path.join(audio_dir, fname)
        try:
            os.remove(fpath)
        except OSError:
            pass
    try:
        os.rmdir(audio_dir)
    except OSError:
        pass


def get_quiz_audio_dir(quiz_id: Any, base_dir: str = "uploads/audio") -> str:
    """Return the canonical audio directory path for a quiz."""
    return os.path.join(base_dir, str(quiz_id))


def has_audio(quiz_id: Any, base_dir: str = "uploads/audio") -> bool:
    """Return True if audio files have already been generated for a quiz."""
    audio_dir = get_quiz_audio_dir(quiz_id, base_dir)
    if not os.path.isdir(audio_dir):
        return False
    return any(f.endswith(".mp3") for f in os.listdir(audio_dir))
