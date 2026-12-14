"""Class and lesson management routes."""

import json
from datetime import date

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from src.classroom import delete_class, get_class, list_classes, update_class
from src.database import LessonLog, Quiz
from src.lesson_tracker import delete_lesson, get_assumed_knowledge, list_lessons, log_lesson
from src.privacy_terms import get_roster, set_roster
from src.web.blueprints.helpers import _get_session, login_required, service_context

classes_bp = Blueprint("classes", __name__)


@classes_bp.route("/classes")
@login_required
def classes_list():
    """List the teacher's classes (their own and shared ones) with lesson and quiz counts."""
    from src.services.access import accessible_class_ids

    session = _get_session()
    visible = set(accessible_class_ids(service_context()))
    classes = [c for c in list_classes(session) if c["id"] in visible]
    return render_template("classes/list.html", classes=classes)


@classes_bp.route("/classes/new", methods=["GET", "POST"])
@login_required
def class_create():
    """Create a new class via form POST or render creation form on GET."""
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            return render_template(
                "classes/new.html",
                error="Class name is required.",
            ), 400

        from src.services import ServiceError
        from src.services import classes as class_services

        try:
            new_cls = class_services.create_class(
                service_context(),
                class_services.CreateClassRequest(
                    name=name,
                    grade_level=request.form.get("grade_level", "").strip() or None,
                    subject=request.form.get("subject", "").strip() or None,
                ),
            )
        except ServiceError as err:
            return render_template("classes/new.html", error=err.user_message), err.http_status
        flash(f"Class '{new_cls.name}' created successfully.", "success")
        return redirect(url_for("classes.classes_list"), code=303)

    return render_template("classes/new.html")


@classes_bp.route("/classes/<int:class_id>")
@login_required
def class_detail(class_id):
    """Show class detail with knowledge depth, lessons, and quizzes."""
    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)

    knowledge = get_assumed_knowledge(session, class_id)
    lessons = list_lessons(session, class_id)
    quizzes = session.query(Quiz).filter_by(class_id=class_id).all()

    return render_template(
        "classes/detail.html",
        class_obj=class_obj,
        knowledge=knowledge,
        lessons=lessons,
        quizzes=quizzes,
    )


@classes_bp.route("/classes/<int:class_id>/edit", methods=["GET", "POST"])
@login_required
def class_edit(class_id):
    """Edit class details via form POST or render edit form on GET."""
    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)

    if request.method == "POST":
        name = request.form.get("name", "").strip() or None
        grade_level = request.form.get("grade_level", "").strip() or None
        subject = request.form.get("subject", "").strip() or None

        update_class(
            session,
            class_id=class_id,
            name=name,
            grade_level=grade_level,
            subject=subject,
        )
        flash("Class updated successfully.", "success")
        return redirect(url_for("classes.class_detail", class_id=class_id), code=303)

    return render_template("classes/edit.html", class_obj=class_obj)


@classes_bp.route("/classes/<int:class_id>/delete", methods=["POST"])
@login_required
def class_delete_route(class_id):
    """Delete a class and redirect to the class list."""
    session = _get_session()
    success = delete_class(session, class_id)
    if not success:
        abort(404)
    flash("Class deleted successfully.", "success")
    return redirect(url_for("classes.classes_list"), code=303)


@classes_bp.route("/classes/<int:class_id>/roster", methods=["GET", "POST"])
@login_required
def class_roster(class_id):
    """View or replace the roster the privacy guard redacts for this class."""
    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)

    if request.method == "POST":
        names = request.form.get("roster", "").splitlines()
        saved = set_roster(session, class_id, names)
        flash(f"Roster saved: {len(saved)} name{'s' if len(saved) != 1 else ''} will be redacted.", "success")
        return redirect(url_for("classes.class_roster", class_id=class_id), code=303)

    return render_template("classes/roster.html", class_obj=class_obj, roster=get_roster(session, class_id))


# --- Lessons ---


@classes_bp.route("/classes/<int:class_id>/lessons")
@login_required
def lessons_list(class_id):
    """List all lessons for a class with parsed topic lists."""
    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)

    lessons = list_lessons(session, class_id)

    # Parse topics from JSON strings
    parsed_lessons = []
    for lesson in lessons:
        topics = lesson.topics
        if isinstance(topics, str):
            topics = json.loads(topics)
        parsed_lessons.append(
            {
                "id": lesson.id,
                "date": lesson.date,
                "content": lesson.content,
                "topics": topics or [],
                "notes": lesson.notes,
            }
        )

    return render_template(
        "lessons/list.html",
        class_obj=class_obj,
        lessons=parsed_lessons,
    )


@classes_bp.route("/classes/<int:class_id>/lessons/new", methods=["GET", "POST"])
@login_required
def lesson_log(class_id):
    """Log a new lesson via form POST or render the lesson form on GET."""
    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)

    if request.method == "POST":
        content = request.form.get("content", "").strip()
        notes = request.form.get("notes", "").strip() or None
        topics_raw = request.form.get("topics", "").strip()
        topics = [t.strip() for t in topics_raw.split(",") if t.strip()] if topics_raw else None

        log_lesson(
            session,
            class_id=class_id,
            content=content,
            topics=topics,
            notes=notes,
        )
        flash("Lesson logged successfully.", "success")
        return redirect(url_for("classes.lessons_list", class_id=class_id), code=303)

    return render_template(
        "lessons/new.html",
        class_obj=class_obj,
        today=date.today().isoformat(),
    )


@classes_bp.route("/classes/<int:class_id>/lessons/<int:lesson_id>/delete", methods=["POST"])
@login_required
def lesson_delete_route(class_id, lesson_id):
    """Delete a lesson and redirect back to the lesson list."""
    session = _get_session()
    # Verify class exists
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)

    lesson = session.get(LessonLog, lesson_id)
    if lesson is None or lesson.class_id != class_id:
        abort(404)  # the lesson must belong to the class in the URL (and so to this teacher)
    success = delete_lesson(session, lesson_id)
    if not success:
        abort(404)
    flash("Lesson deleted successfully.", "success")
    return redirect(url_for("classes.lessons_list", class_id=class_id), code=303)


# --- Context packs (ADR 0004) ---


def _render_pack_editor(class_obj, pack, problems=None, status=200):
    """Render the context pack editor with meters and the post-redaction preview."""
    from flask import current_app

    from src.context_pack import AGGREGATE_HINT, check_pack, meter, preview
    from src.llm_provider import ProviderError

    config = current_app.config["APP_CONFIG"]
    session = _get_session()
    if problems is None:
        problems = check_pack(pack, session)
    try:
        sent = preview(pack, config)
        preview_error = None
    except ProviderError as exc:
        sent, preview_error = None, exc.user_message
    totals = meter(pack, config)
    return render_template(
        "classes/context_pack_edit.html",
        class_obj=class_obj,
        pack=pack,
        meters={row["kind"]: row for row in totals["pieces"]},
        totals=totals,
        preview=sent,
        preview_error=preview_error,
        problems=problems,
        aggregate_hint=AGGREGATE_HINT,
    ), status


def _handle_pack_form(class_obj, pack_id=None):
    """Shared POST handling for new and existing packs: preview, refresh or save."""
    from src.context_pack import (
        PIECE_STANDARDS,
        PIECE_TAUGHT,
        ContextPackError,
        describe_standards,
        describe_taught,
        pack_from_form,
        save_pack,
    )

    session = _get_session()
    pack = pack_from_form(request.form, class_obj.id, pack_id=pack_id)
    action = request.form.get("action", "preview")
    if action == "refresh":
        # Re-read standards text and lesson tracking; keep the teacher's own pieces.
        pack.piece(PIECE_STANDARDS).text = describe_standards(session, pack.standard_codes)
        pack.piece(PIECE_TAUGHT).text = describe_taught(session, class_obj.id)
        return _render_pack_editor(class_obj, pack)
    if action == "save":
        try:
            saved = save_pack(session, pack)
        except ContextPackError as exc:
            return _render_pack_editor(class_obj, pack, problems=exc.problems, status=400)
        flash(f"Context pack '{saved.name}' saved.", "success")
        return redirect(url_for("classes.context_pack_edit", class_id=class_obj.id, pack_id=saved.id), code=303)
    return _render_pack_editor(class_obj, pack)


@classes_bp.route("/classes/<int:class_id>/context-packs")
@login_required
def context_packs_list(class_id):
    """List the saved context packs for a class."""
    from src.context_pack import list_packs

    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)
    return render_template("classes/context_packs.html", class_obj=class_obj, packs=list_packs(session, class_id))


@classes_bp.route("/classes/<int:class_id>/context-packs/new", methods=["GET", "POST"])
@login_required
def context_pack_new(class_id):
    """Draft a new context pack from class data, preview it, and save it."""
    from src.context_pack import draft_pack, parse_codes

    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)
    if request.method == "POST":
        return _handle_pack_form(class_obj)
    codes = request.args.get("standards")
    pack = draft_pack(session, class_id, standard_codes=parse_codes(codes) if codes else None)
    return _render_pack_editor(class_obj, pack, problems=[])


@classes_bp.route("/classes/<int:class_id>/context-packs/<int:pack_id>", methods=["GET", "POST"])
@login_required
def context_pack_edit(class_id, pack_id):
    """Edit a saved context pack. Packs are only reachable through their own class."""
    from src.context_pack import get_pack

    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)
    pack = get_pack(session, pack_id, class_id)
    if pack is None:
        abort(404)
    if request.method == "POST":
        return _handle_pack_form(class_obj, pack_id=pack_id)
    return _render_pack_editor(class_obj, pack, problems=[])


@classes_bp.route("/classes/<int:class_id>/context-packs/<int:pack_id>/delete", methods=["POST"])
@login_required
def context_pack_delete(class_id, pack_id):
    """Delete a saved context pack."""
    from src.context_pack import delete_pack

    session = _get_session()
    if not delete_pack(session, pack_id, class_id):
        abort(404)
    flash("Context pack deleted.", "success")
    return redirect(url_for("classes.context_packs_list", class_id=class_id), code=303)


# --- Model Lab (ADR 0010) ---


def _form_int(form, name, default):
    """An ASCII whole number from a form field; 0 for anything else (so validation reports it)."""
    raw = (form.get(name) or str(default)).strip()
    return int(raw) if raw.isascii() and raw.isdigit() else 0


def _lab_settings(form):
    """LabSettings from the Model Lab form (or query string)."""
    from src.model_lab import DEFAULT_TYPES, LabSettings

    return LabSettings(
        num_questions=_form_int(form, "num_questions", 5),
        question_types=form.getlist("question_types") or list(DEFAULT_TYPES),
        cognitive_framework=(form.get("cognitive_framework") or "").strip() or None,
        difficulty=_form_int(form, "difficulty", 3),
        critic=bool(form.get("critic")),
    )


def _render_lab(class_obj, pack_id=None, settings=None, selected=None, problems=None, status=200):
    from flask import current_app
    from flask import session as flask_session

    from src.context_pack import get_pack, list_packs
    from src.critic_validation import VALID_TYPES
    from src.model_lab import LabSettings, list_comparisons, plan

    session = _get_session()
    packs = list_packs(session, class_obj.id)
    # A pack id from another class (or a stale one) falls back to this class's newest pack.
    pack = (get_pack(session, pack_id, class_obj.id) if pack_id else None) or (packs[0] if packs else None)
    settings = settings or LabSettings()
    lab_plan = plan(current_app.config["APP_CONFIG"], pack, settings, flask_session.get("user_id"))
    if selected is None:
        ready = [r for r in lab_plan["routes"] if r["allowed"] and not r["needs_key"] and not r["local_problem"]]
        # Free routes first (stable sort keeps the listed order), so the default comparison costs nothing.
        selected = [r["name"] for r in sorted(ready, key=lambda r: not r["free"])][:2]
    return render_template(
        "classes/model_lab.html",
        class_obj=class_obj,
        packs=packs,
        pack=pack,
        settings=settings,
        plan=lab_plan,
        selected=selected,
        question_types=sorted(VALID_TYPES),
        comparisons=list_comparisons(session, class_obj.id),
        problems=problems or [],
    ), status


@classes_bp.route("/classes/<int:class_id>/model-lab", methods=["GET", "POST"])
@login_required
def model_lab(class_id):
    """Pick a context pack and 2-3 routes, see policy tags and estimates, run, and list saved comparisons."""
    from flask import current_app
    from flask import session as flask_session

    from src.context_pack import get_pack
    from src.model_lab import ModelLabError, run_comparison, save_comparison

    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)
    source = request.form if request.method == "POST" else request.args
    pack_id = _form_int(source, "pack_id", "") or None
    settings = _lab_settings(source) if source.get("num_questions") else None
    if request.method == "GET":
        return _render_lab(class_obj, pack_id=pack_id, settings=settings)

    routes = request.form.getlist("routes")
    pack = get_pack(session, pack_id, class_id) if pack_id else None
    if pack is None:
        return _render_lab(
            class_obj,
            settings=settings,
            selected=routes,
            problems=["Choose a saved context pack for this class."],
            status=400,
        )
    user_id = flask_session.get("user_id")
    try:
        result = run_comparison(
            current_app.config["APP_CONFIG"],
            pack,
            routes,
            settings or _lab_settings(request.form),
            grade_level=class_obj.grade_level or "",
            teacher_id=user_id,
        )
    except ModelLabError as exc:
        return _render_lab(
            class_obj, pack_id=pack.id, settings=settings, selected=routes, problems=exc.problems, status=400
        )
    comparison_id = save_comparison(session, class_id, result, pack_id=pack.id, user_id=user_id)
    return redirect(url_for("classes.model_lab_view", class_id=class_id, comparison_id=comparison_id), code=303)


@classes_bp.route("/classes/<int:class_id>/model-lab/<int:comparison_id>")
@login_required
def model_lab_view(class_id, comparison_id):
    """One saved comparison. Comparisons are only reachable through their own class."""
    from src.model_lab import STATUS_LABELS, get_comparison

    session = _get_session()
    class_obj = get_class(session, class_id)
    if not class_obj:
        abort(404)
    comparison = get_comparison(session, comparison_id, class_id)
    if comparison is None:
        abort(404)
    return render_template(
        "classes/model_lab_result.html", class_obj=class_obj, comparison=comparison, status_labels=STATUS_LABELS
    )


@classes_bp.route("/classes/<int:class_id>/model-lab/<int:comparison_id>/delete", methods=["POST"])
@login_required
def model_lab_delete(class_id, comparison_id):
    """Delete a saved comparison."""
    from src.model_lab import delete_comparison

    if not delete_comparison(_get_session(), comparison_id, class_id):
        abort(404)
    flash("Comparison deleted.", "success")
    return redirect(url_for("classes.model_lab", class_id=class_id), code=303)
