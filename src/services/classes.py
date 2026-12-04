"""Class-section services: list the caller's classes and create one."""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field

from sqlalchemy import func

from src import classroom
from src.database import Class, Quiz
from src.services.access import accessible_class_filter
from src.services.context import RequestContext
from src.services.errors import invalid
from src.services.registry import READS, WRITES, service
from src.services.schema import meta


@dataclass
class ClassSummary:
    """One class section."""

    id: int
    name: str
    grade_level: str | None = None
    subject: str | None = None
    owned: bool = field(default=False, metadata=meta("True if it belongs to the caller; false if shared"))
    quiz_count: int = 0
    created_at: _dt.datetime | None = None


@dataclass
class ClassList:
    """The class sections the caller can use."""

    items: list[ClassSummary]


@dataclass
class CreateClassRequest:
    """A new class section, owned by the caller."""

    name: str = field(metadata=meta("Display name, e.g. 'Period 3'", min_length=1, max_length=200))
    grade_level: str | None = field(default=None, metadata=meta("e.g. '8th Grade'", max_length=100))
    subject: str | None = field(default=None, metadata=meta("e.g. 'Science'", max_length=100))


def _summary(ctx: RequestContext, c: Class, quiz_count: int = 0) -> ClassSummary:
    return ClassSummary(
        id=c.id,
        name=c.name,
        grade_level=c.grade_level,
        subject=c.subject,
        owned=c.owner_id is not None and c.owner_id == ctx.teacher_id,
        quiz_count=quiz_count,
        created_at=c.created_at,
    )


@service(READS, result=ClassList)
def list_classes(ctx: RequestContext) -> ClassList:
    """List the class sections the caller can use."""
    query = ctx.session.query(Class)
    flt = accessible_class_filter(ctx)
    if flt is not True:
        query = query.filter(flt)
    classes = query.order_by(Class.id).all()
    counts = dict(
        ctx.session.query(Quiz.class_id, func.count(Quiz.id))
        .filter(Quiz.class_id.in_([c.id for c in classes] or [-1]))
        .group_by(Quiz.class_id)
        .all()
    )
    return ClassList(items=[_summary(ctx, c, counts.get(c.id, 0)) for c in classes])


@service(WRITES, request=CreateClassRequest, result=ClassSummary)
def create_class(ctx: RequestContext, req: CreateClassRequest) -> ClassSummary:
    """Create a class section owned by the caller."""
    name = (req.name or "").strip()
    if not name:
        raise invalid("Class name is required.")
    new_cls = classroom.create_class(
        ctx.session,
        name=name,
        grade_level=(req.grade_level or "").strip() or None,
        subject=(req.subject or "").strip() or None,
    )
    if ctx.teacher_id is not None:
        new_cls.owner_id = ctx.teacher_id
        ctx.session.commit()
    return _summary(ctx, new_cls)
