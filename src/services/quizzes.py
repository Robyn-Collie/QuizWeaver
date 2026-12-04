"""Quiz services: generate, regenerate one question, list, get, export.

The model task is fixed per service (``quiz_generation`` and ``question_regen``)
and the generators pass it to ``get_provider``, so every call goes through the
privacy guard, the route policy and the teacher's budget (ADR 0001, 0002).
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from src import export as _export
from src import question_regenerator, quiz_generator, tts_generator
from src.database import Class, Question, Quiz
from src.export_utils import parse_json_field
from src.llm_provider import PROVIDER_REGISTRY, ProviderError
from src.services import access
from src.services.access import quiz_access_filter, require_question, require_quiz
from src.services.context import RequestContext
from src.services.errors import ServiceError, from_provider_error, invalid, not_found
from src.services.registry import READS, WRITES, service
from src.services.schema import meta

logger = logging.getLogger(__name__)

EXPORT_FORMATS = ("csv", "docx", "gift", "pdf", "qti", "quizizz")
ExportFormat = Literal["csv", "docx", "gift", "pdf", "qti", "quizizz"]
# Formats that can leave the answers out (student_mode).
STUDENT_FORMATS = ("csv", "docx", "pdf")

GENERATION_FAILED = "Quiz generation failed. Check your provider settings and try again."


# --- Data types ---------------------------------------------------------------------


@dataclass
class QuestionOut:
    """One question, with its answer data (teachers only)."""

    id: int
    type: str | None
    text: str | None
    points: float | None = None
    title: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    saved_to_bank: bool = False


@dataclass
class QuizSummary:
    """A quiz as shown in lists."""

    id: int
    title: str | None
    status: str | None
    class_id: int | None = None
    class_name: str = "N/A"
    question_count: int = 0
    reading_level: str | None = None
    parent_quiz_id: int | None = None
    created_at: _dt.datetime | None = None


@dataclass
class QuizDetail:
    """A quiz with its questions and Glass Box metadata."""

    id: int
    title: str | None
    status: str | None
    class_id: int | None = None
    class_name: str = "N/A"
    reading_level: str | None = None
    parent_quiz_id: int | None = None
    created_at: _dt.datetime | None = None
    style_profile: dict[str, Any] = field(default_factory=dict)
    generation_metadata: dict[str, Any] | None = None
    questions: list[QuestionOut] = field(default_factory=list)


@dataclass
class QuizList:
    """One page of quizzes."""

    items: list[QuizSummary]
    page: int
    per_page: int
    total: int
    total_pages: int


@dataclass
class ListQuizzesRequest:
    """Filters and paging for the quiz list."""

    q: str = field(default="", metadata=meta("Search text matched against titles", max_length=200))
    status: str | None = field(default=None, metadata=meta("Only quizzes with this status", max_length=40))
    class_id: int | None = field(default=None, metadata=meta("Only quizzes for this class section"))
    page: int = field(default=1, metadata=meta("Page number, from 1", minimum=1))
    per_page: int = field(default=20, metadata=meta("Quizzes per page", minimum=1, maximum=100))


@dataclass
class GetQuizRequest:
    """Which quiz."""

    quiz_id: int


@dataclass
class GenerateQuizRequest:
    """What to generate. Generated quizzes are drafts for the teacher to review."""

    class_id: int = field(metadata=meta("Class section the quiz is for"))
    num_questions: int = field(default=10, metadata=meta("How many questions", minimum=1, maximum=100))
    grade_level: str | None = field(default=None, metadata=meta("Defaults to the class grade level", max_length=100))
    standards: list[str] | None = field(
        default=None, metadata=meta("Standard codes to target, e.g. ['SOL 7.1']", max_items=50)
    )
    topics: str = field(default="", metadata=meta("Comma-separated topics", max_length=2000))
    content_text: str = field(
        default="", metadata=meta("Lesson notes or instructions; the privacy guard redacts them", max_length=20000)
    )
    question_types: list[str] = field(
        default_factory=lambda: ["mc", "tf"], metadata=meta("Allowed question types", max_items=12)
    )
    cognitive_framework: Literal["blooms", "dok"] | None = None
    cognitive_distribution: dict[str, Any] | None = field(
        default=None,
        metadata=meta("Level number -> question count; must add up to num_questions", max_items=10),
    )
    difficulty: int = field(default=3, metadata=meta("1 (easiest) to 5", minimum=1, maximum=5))
    provider: str | None = field(
        default=None,
        metadata=meta("Override the configured provider for this quiz; the task's data policy still applies"),
    )
    context_pack_id: int | None = field(
        default=None, metadata=meta("A saved context pack of this class to use (ADR 0004)", minimum=1)
    )


@dataclass
class RegenerateQuestionRequest:
    """Which question to replace, with optional guidance."""

    question_id: int
    teacher_notes: str = field(default="", metadata=meta("Guidance for the new question", max_length=2000))


@dataclass
class ExportQuizRequest:
    """Which quiz, in which file format."""

    quiz_id: int
    format: ExportFormat = "csv"
    student_mode: bool = field(
        default=False, metadata=meta("Leave answers and cognitive levels out (csv, docx and pdf only)")
    )


@dataclass
class ExportResult:
    """An exported file."""

    filename: str
    mimetype: str
    content: bytes
    question_count: int = 0


# --- Helpers ------------------------------------------------------------------------


def _style_profile(quiz: Quiz) -> dict[str, Any]:
    profile = parse_json_field(getattr(quiz, "style_profile", None), {})
    if not isinstance(profile, dict):
        return {}
    sol_val = profile.get("sol_standards")
    if isinstance(sol_val, str):
        parsed = parse_json_field(sol_val, None)
        if isinstance(parsed, list):
            profile["sol_standards"] = parsed
        else:
            profile["sol_standards"] = [s.strip() for s in sol_val.split(",") if s.strip()]
    return profile


def _questions(ctx: RequestContext, quiz_id: int) -> list[Question]:
    questions: list[Question] = (
        ctx.session.query(Question).filter_by(quiz_id=quiz_id).order_by(Question.sort_order, Question.id).all()
    )
    return questions


def question_out(q: Question) -> QuestionOut:
    data = parse_json_field(q.data, {})
    return QuestionOut(
        id=q.id,
        type=q.question_type,
        text=q.text,
        points=q.points,
        title=q.title,
        data=data if isinstance(data, dict) else {},
        saved_to_bank=bool(getattr(q, "saved_to_bank", 0)),
    )


def _class_name(ctx: RequestContext, class_id: int | None) -> str:
    if not class_id:
        return "N/A"
    c = ctx.session.get(Class, class_id) if isinstance(class_id, int) else None
    return c.name if c else "N/A"


def _detail(ctx: RequestContext, quiz: Quiz) -> QuizDetail:
    metadata = parse_json_field(getattr(quiz, "generation_metadata", None), None)
    return QuizDetail(
        id=quiz.id,
        title=quiz.title,
        status=quiz.status,
        class_id=quiz.class_id,
        class_name=_class_name(ctx, quiz.class_id),
        reading_level=getattr(quiz, "reading_level", None),
        parent_quiz_id=getattr(quiz, "parent_quiz_id", None),
        created_at=getattr(quiz, "created_at", None),
        style_profile=_style_profile(quiz),
        generation_metadata=metadata if isinstance(metadata, dict) else None,
        questions=[question_out(q) for q in _questions(ctx, quiz.id)],
    )


def safe_filename(title: str | None) -> str:
    safe = re.sub(r"[^\w\s\-]", "", title or "quiz")
    return re.sub(r"\s+", "_", safe.strip())[:80] or "quiz"


# --- Services -----------------------------------------------------------------------


@service(READS, request=ListQuizzesRequest, result=QuizList)
def list_quizzes(ctx: RequestContext, req: ListQuizzesRequest) -> QuizList:
    """List quizzes in the caller's class sections, newest first."""
    query = ctx.session.query(Quiz)
    flt = quiz_access_filter(ctx)
    if flt is not True:
        query = query.filter(flt)
    if req.q.strip():
        query = query.filter(Quiz.title.ilike(f"%{req.q.strip()}%"))
    if req.status:
        query = query.filter(Quiz.status == req.status)
    if req.class_id is not None:
        query = query.filter(Quiz.class_id == req.class_id)

    per_page = max(1, min(req.per_page, 100))
    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, req.page), total_pages)
    quizzes = query.order_by(Quiz.created_at.desc(), Quiz.id.desc()).offset((page - 1) * per_page).limit(per_page)

    items = []
    for quiz in quizzes.all():
        items.append(
            QuizSummary(
                id=quiz.id,
                title=quiz.title,
                status=quiz.status,
                class_id=quiz.class_id,
                class_name=_class_name(ctx, quiz.class_id),
                question_count=ctx.session.query(Question).filter_by(quiz_id=quiz.id).count(),
                reading_level=quiz.reading_level,
                parent_quiz_id=quiz.parent_quiz_id,
                created_at=quiz.created_at,
            )
        )
    return QuizList(items=items, page=page, per_page=per_page, total=total, total_pages=total_pages)


@service(READS, request=GetQuizRequest, result=QuizDetail)
def get_quiz(ctx: RequestContext, req: GetQuizRequest) -> QuizDetail:
    """Get one quiz with its questions and Glass Box metadata."""
    return _detail(ctx, require_quiz(ctx, req.quiz_id))


@service(WRITES, task="quiz_generation", request=GenerateQuizRequest, result=QuizDetail)
def generate_quiz(ctx: RequestContext, req: GenerateQuizRequest) -> QuizDetail:
    """Generate a draft quiz for a class section."""
    access.require_class(ctx, req.class_id)
    if req.context_pack_id is not None:
        from src.context_pack import get_pack

        # A pack is only ever used with its own class section (ADR 0004).
        if get_pack(ctx.session, req.context_pack_id, req.class_id) is None:
            raise not_found("Context pack")
    if req.provider and req.provider not in PROVIDER_REGISTRY:
        raise invalid(f"Unknown provider '{req.provider}'. Use one of: {', '.join(PROVIDER_REGISTRY)}.")
    try:
        quiz = quiz_generator.generate_quiz(
            ctx.session,
            class_id=req.class_id,
            config=ctx.config,
            num_questions=req.num_questions,
            grade_level=req.grade_level,
            sol_standards=req.standards or None,
            cognitive_framework=req.cognitive_framework,
            cognitive_distribution=req.cognitive_distribution,
            difficulty=req.difficulty,
            provider_name=req.provider,
            topics=req.topics,
            content_text=req.content_text,
            question_types=req.question_types or ["mc", "tf"],
            context_pack_id=req.context_pack_id,
        )
    except ProviderError as exc:
        raise from_provider_error(exc) from exc
    except Exception:
        logger.exception("Quiz generation failed")
        raise ServiceError("generation_failed", GENERATION_FAILED) from None
    if quiz is None:
        raise ServiceError("generation_failed", GENERATION_FAILED)
    return _detail(ctx, quiz)


@service(WRITES, task="question_regen", request=RegenerateQuestionRequest, result=QuestionOut)
def regenerate_question(ctx: RequestContext, req: RegenerateQuestionRequest) -> QuestionOut:
    """Replace one question with a newly generated one."""
    require_question(ctx, req.question_id)
    try:
        result = question_regenerator.regenerate_question(
            ctx.session, req.question_id, (req.teacher_notes or "").strip(), ctx.config
        )
    except ProviderError as exc:
        raise from_provider_error(exc) from exc
    if result is None:
        raise ServiceError("generation_failed", "Regeneration failed")
    return question_out(result)


@service(READS, request=ExportQuizRequest, result=ExportResult)
def export_quiz(ctx: RequestContext, req: ExportQuizRequest) -> ExportResult:
    """Export a quiz as CSV, Word, GIFT, PDF, QTI (Canvas) or Quizizz CSV."""
    if req.format not in EXPORT_FORMATS:
        raise invalid(f"Unknown export format '{req.format}'. Use one of: {', '.join(EXPORT_FORMATS)}.")
    if req.student_mode and req.format not in STUDENT_FORMATS:
        raise invalid(
            f"A student copy without answers is available as {', '.join(STUDENT_FORMATS)}; "
            f"{req.format} files always include the answer key."
        )
    quiz = require_quiz(ctx, req.quiz_id)
    questions = _questions(ctx, quiz.id)
    style_profile = _style_profile(quiz)
    student = req.student_mode
    title = safe_filename(quiz.title)
    suffix = "_student" if student else ""

    upload_dir = os.path.abspath((ctx.config.get("paths") or {}).get("upload_dir", "uploads/images"))
    image_dir = upload_dir if os.path.isdir(upload_dir) else None
    audio_dir = tts_generator.get_quiz_audio_dir(quiz.id) if tts_generator.has_audio(quiz.id) else None

    fmt = req.format
    if fmt == "csv":
        content = _export.export_csv(quiz, questions, style_profile, student_mode=student).encode("utf-8")
        name, mime = f"{title}{suffix}.csv", "text/csv"
    elif fmt == "docx":
        content = _export.export_docx(
            quiz, questions, style_profile, student_mode=student, image_dir=image_dir, audio_dir=audio_dir
        ).getvalue()
        name, mime = f"{title}{suffix}.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif fmt == "gift":
        content = _export.export_gift(quiz, questions).encode("utf-8")
        name, mime = f"{title}.gift.txt", "text/plain"
    elif fmt == "pdf":
        content = _export.export_pdf(
            quiz, questions, style_profile, student_mode=student, image_dir=image_dir, audio_dir=audio_dir
        ).getvalue()
        name, mime = f"{title}{suffix}.pdf", "application/pdf"
    elif fmt == "qti":
        content = _export.export_qti(quiz, questions, image_dir=image_dir, audio_dir=audio_dir).getvalue()
        name, mime = f"{title}.qti.zip", "application/zip"
    else:
        content = _export.export_quizizz_csv(quiz, questions, style_profile).encode("utf-8")
        name, mime = f"{title}_quizizz.csv", "text/csv"
    return ExportResult(filename=name, mimetype=mime, content=content, question_count=len(questions))
