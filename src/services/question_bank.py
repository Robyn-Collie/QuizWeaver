"""Question bank search: saved questions from the caller's quizzes. No model is called."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.database import Question, Quiz
from src.services.access import quiz_access_filter
from src.services.context import RequestContext
from src.services.quizzes import QuestionOut, question_out
from src.services.registry import READS, service
from src.services.schema import meta


@dataclass
class QuestionBankSearchRequest:
    """Search text and an optional question type."""

    q: str = field(default="", metadata=meta("Matched against question text", max_length=200))
    type: str | None = field(default=None, metadata=meta("e.g. 'mc', 'tf', 'short_answer'", max_length=40))
    limit: int = field(default=50, metadata=meta(minimum=1, maximum=500))


@dataclass
class BankQuestion:
    """A saved question and the quiz it came from."""

    question: QuestionOut
    quiz_id: int | None = None
    quiz_title: str = "N/A"


@dataclass
class QuestionBankResult:
    """Matching saved questions, newest first."""

    items: list[BankQuestion]
    total: int


@service(READS, request=QuestionBankSearchRequest, result=QuestionBankResult)
def search_question_bank(ctx: RequestContext, req: QuestionBankSearchRequest) -> QuestionBankResult:
    """Search the question bank."""
    query = ctx.session.query(Question, Quiz).outerjoin(Quiz, Question.quiz_id == Quiz.id)
    query = query.filter(Question.saved_to_bank == 1)
    flt = quiz_access_filter(ctx)
    if flt is not True:
        # Bank questions with no quiz at all are shared, like class-less quizzes.
        query = query.filter((Question.quiz_id.is_(None)) | flt)
    if req.type:
        query = query.filter(Question.question_type == req.type)
    if (req.q or "").strip():
        query = query.filter(Question.text.ilike(f"%{req.q.strip()}%"))
    total = query.count()
    rows = query.order_by(Question.id.desc()).limit(max(1, min(req.limit, 500))).all()
    items = [
        BankQuestion(
            question=question_out(q), quiz_id=q.quiz_id, quiz_title=(quiz.title or "Untitled") if quiz else "N/A"
        )
        for q, quiz in rows
    ]
    return QuestionBankResult(items=items, total=total)
