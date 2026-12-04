"""Ownership checks: a teacher may only act on their own class sections.

Rules (ADR 0003, ADR 0006):

* A class with an ``owner_id`` belongs to that teacher alone.
* A class with no owner (created before migration 017, or from the CLI) is
  shared: every signed-in teacher can use it, as before. A teacher can claim it.
* Quizzes follow their class. A quiz with no class (very old data) is shared.
* The CLI acts as the local operator (see ``RequestContext.is_local_operator``).

Someone else's class is reported as "not found", never "forbidden", so the
API does not reveal which ids exist.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_

from src.database import Class, Question, Quiz
from src.services.context import RequestContext
from src.services.errors import ServiceError, forbidden, not_found


def can_access_class(ctx: RequestContext, class_obj: Class | None) -> bool:
    if class_obj is None:
        return False
    owner = getattr(class_obj, "owner_id", None)
    if owner is None or ctx.is_local_operator:
        return True
    return ctx.teacher_id is not None and owner == ctx.teacher_id


def accessible_class_filter(ctx: RequestContext) -> Any:
    """SQLAlchemy filter on ``Class`` for the classes this caller can see."""
    if ctx.is_local_operator:
        return True
    if ctx.teacher_id is None:
        return Class.owner_id.is_(None)
    return or_(Class.owner_id.is_(None), Class.owner_id == ctx.teacher_id)


def accessible_class_ids(ctx: RequestContext) -> list[int]:
    query = ctx.session.query(Class.id)
    flt = accessible_class_filter(ctx)
    if flt is not True:
        query = query.filter(flt)
    return [row[0] for row in query.all()]


def quiz_access_filter(ctx: RequestContext) -> Any:
    """Filter on ``Quiz``: quizzes in accessible classes, plus class-less quizzes."""
    if ctx.is_local_operator:
        return True
    return or_(Quiz.class_id.is_(None), Quiz.class_id.in_(accessible_class_ids(ctx)))


def require_class(ctx: RequestContext, class_id: int) -> Class:
    class_obj = ctx.session.get(Class, class_id)
    if not can_access_class(ctx, class_obj):
        raise not_found("Class")
    return class_obj


def require_quiz(ctx: RequestContext, quiz_id: int) -> Quiz:
    quiz = ctx.session.get(Quiz, quiz_id)
    if quiz is None:
        raise not_found("Quiz")
    if quiz.class_id is not None and not can_access_class(ctx, ctx.session.get(Class, quiz.class_id)):
        raise not_found("Quiz")
    return quiz


def require_question(ctx: RequestContext, question_id: int) -> Question:
    question = ctx.session.get(Question, question_id)
    if question is None:
        raise not_found("Question")
    if question.quiz_id is not None:
        try:
            require_quiz(ctx, question.quiz_id)
        except ServiceError:
            raise not_found("Question") from None
    return question


def require_scope(ctx: RequestContext, scope: str) -> None:
    if scope not in ctx.scopes:
        raise forbidden(f"This token does not have the '{scope}' scope. Create a token with {scope} access.")
