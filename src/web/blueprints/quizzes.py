"""Quiz listing, detail, export, editing API, generation, costs, TTS, and image search routes."""

import json
import logging
import os
import re
import uuid
from dataclasses import asdict
from io import BytesIO

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from src.context_pack import list_packs
from src.cost_tracking import check_budget, estimate_pipeline_cost, get_cost_summary, get_monthly_total
from src.database import Class, Question, Quiz, Rubric
from src.llm_provider import ProviderError, get_provider_info
from src.services import ServiceError, access
from src.services import classes as class_services
from src.services import quizzes as quiz_services
from src.tts_generator import (
    bundle_audio_zip,
    generate_quiz_audio,
    get_quiz_audio_dir,
    has_audio,
    is_tts_enabled,
    tts_unavailable_reason,
)
from src.variant_generator import READING_LEVELS
from src.web.blueprints.helpers import ALLOWED_IMAGE_EXTENSIONS, _get_session, login_required, service_context
from src.web.config_utils import save_config

logger = logging.getLogger(__name__)

quizzes_bp = Blueprint("quizzes", __name__)


def _require_quiz_or_404(quiz_id):
    """The quiz, if the signed-in teacher may use it; otherwise a 404."""
    try:
        return access.require_quiz(service_context(), quiz_id)
    except ServiceError:
        abort(404)


def _require_question_json(question_id):
    """(question, None) if the teacher may use it, else (None, a 404 JSON response)."""
    try:
        return access.require_question(service_context(), question_id), None
    except ServiceError:
        return None, (jsonify({"ok": False, "error": "Question not found"}), 404)


def _require_quiz_json(quiz_id):
    """(quiz, None) if the teacher may use it, else (None, a 404 JSON response)."""
    try:
        return access.require_quiz(service_context(), quiz_id), None
    except ServiceError:
        return None, (jsonify({"ok": False, "error": "Quiz not found"}), 404)


@quizzes_bp.route("/quizzes")
@login_required
def quizzes_list():
    """List the teacher's quizzes with class names, question counts, search, and pagination."""
    ctx = service_context()
    search_q = request.args.get("q", "").strip()
    status_filter = request.args.get("status")
    class_id_filter = request.args.get("class_id", type=int)
    result = quiz_services.list_quizzes(
        ctx,
        quiz_services.ListQuizzesRequest(
            q=search_q,
            status=status_filter or None,
            class_id=class_id_filter,
            page=max(1, request.args.get("page", 1, type=int) or 1),
            per_page=20,
        ),
    )
    all_classes = [{"id": c.id, "name": c.name} for c in class_services.list_classes(ctx).items]

    return render_template(
        "quizzes/list.html",
        quizzes=result.items,
        all_classes=all_classes,
        search_q=search_q,
        status_filter=status_filter,
        class_id_filter=class_id_filter,
        page=result.page,
        total_pages=result.total_pages,
        total=result.total,
    )


@quizzes_bp.route("/quizzes/<int:quiz_id>")
@login_required
def quiz_detail(quiz_id):
    """Show quiz detail with all questions and parsed answer data."""
    ctx = service_context()
    try:
        detail = quiz_services.get_quiz(ctx, quiz_services.GetQuizRequest(quiz_id=quiz_id))
    except ServiceError:
        abort(404)
    session = ctx.session
    quiz = session.get(Quiz, quiz_id)
    class_obj = session.get(Class, quiz.class_id) if quiz.class_id else None
    parsed_questions = [asdict(q) for q in detail.questions]

    # Variant lineage info
    parent_quiz = None
    if quiz.parent_quiz_id:
        parent_quiz = session.query(Quiz).filter_by(id=quiz.parent_quiz_id).first()

    variant_count = session.query(Quiz).filter_by(parent_quiz_id=quiz_id).count()

    # Rubrics for this quiz
    rubrics = session.query(Rubric).filter_by(quiz_id=quiz_id).order_by(Rubric.created_at.desc()).all()

    # Server-side TTS status
    tts_available = is_tts_enabled(current_app.config.get("APP_CONFIG"))
    quiz_has_audio = has_audio(quiz_id)

    return render_template(
        "quizzes/detail.html",
        quiz=quiz,
        questions=parsed_questions,
        class_obj=class_obj,
        style_profile=detail.style_profile,
        generation_metadata=detail.generation_metadata,
        parent_quiz=parent_quiz,
        variant_count=variant_count,
        rubrics=rubrics,
        reading_levels=READING_LEVELS,
        tts_available=tts_available,
        quiz_has_audio=quiz_has_audio,
    )


@quizzes_bp.route("/classes/<int:class_id>/quizzes")
@login_required
def class_quizzes(class_id):
    """List quizzes filtered to a specific class."""
    ctx = service_context()
    try:
        class_obj = access.require_class(ctx, class_id)
    except ServiceError:
        abort(404)
    quizzes, page = [], 1
    while True:  # every quiz for the class, as before (no pagination on this page)
        result = quiz_services.list_quizzes(
            ctx, quiz_services.ListQuizzesRequest(class_id=class_id, page=page, per_page=100)
        )
        quizzes.extend(result.items)
        if page >= result.total_pages:
            break
        page += 1
    return render_template(
        "quizzes/list.html",
        quizzes=quizzes,
        class_obj=class_obj,
    )


# --- Quiz Export ---


@quizzes_bp.route("/quizzes/<int:quiz_id>/export/<format_name>")
@login_required
def quiz_export(quiz_id, format_name):
    """Download a quiz in the requested format (csv, docx, gift, pdf, qti, quizizz).

    Pass ``?student=1`` to get a student-friendly export (no answers
    highlighted, no cognitive levels, no answer key inline).
    """
    if format_name not in quiz_services.EXPORT_FORMATS:
        abort(404)
    try:
        result = quiz_services.export_quiz(
            service_context(),
            quiz_services.ExportQuizRequest(
                quiz_id=quiz_id, format=format_name, student_mode=request.args.get("student") == "1"
            ),
        )
    except ServiceError as err:
        abort(404 if err.code == "not_found" else err.http_status, description=err.user_message)
    return send_file(
        BytesIO(result.content),
        as_attachment=True,
        download_name=result.filename,
        mimetype=result.mimetype,
    )


# --- Quiz Editing API ---


@quizzes_bp.route("/api/quizzes/<int:quiz_id>/title", methods=["PUT"])
@login_required
def api_quiz_title(quiz_id):
    """Update quiz title."""
    session = _get_session()
    quiz, error = _require_quiz_json(quiz_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"ok": False, "error": "Title cannot be empty"}), 400
    quiz.title = title
    session.commit()
    return jsonify({"ok": True, "title": quiz.title})


@quizzes_bp.route("/api/questions/<int:question_id>", methods=["PUT"])
@login_required
def api_question_edit(question_id):
    """Update question text, points, type, options, correct answer."""
    session = _get_session()
    question, error = _require_question_json(question_id)
    if error:
        return error
    payload = request.get_json(silent=True) or {}

    # Update scalar fields
    if "text" in payload:
        text = (payload["text"] or "").strip()
        if not text:
            return jsonify({"ok": False, "error": "Question text cannot be empty"}), 400
        question.text = text
    if "points" in payload:
        question.points = float(payload["points"])
    if "question_type" in payload:
        question.question_type = payload["question_type"]

    # Merge into data JSON
    q_data = question.data
    if isinstance(q_data, str):
        q_data = json.loads(q_data)
    if not isinstance(q_data, dict):
        q_data = {}

    if "text" in payload:
        q_data["text"] = question.text
    if "question_type" in payload:
        q_data["type"] = payload["question_type"]
    if "options" in payload:
        q_data["options"] = payload["options"]
    if "correct_index" in payload:
        q_data["correct_index"] = payload["correct_index"]
    if "correct_answer" in payload:
        q_data["correct_answer"] = payload["correct_answer"]
    if "points" in payload:
        q_data["points"] = question.points

    question.data = q_data
    # Force SQLAlchemy to detect the JSON change
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(question, "data")
    session.commit()

    return jsonify(
        {
            "ok": True,
            "question": {
                "id": question.id,
                "text": question.text,
                "points": question.points,
                "question_type": question.question_type,
                "data": question.data,
            },
        }
    )


@quizzes_bp.route("/api/questions/<int:question_id>", methods=["DELETE"])
@login_required
def api_question_delete(question_id):
    """Delete a question from its quiz."""
    session = _get_session()
    question, error = _require_question_json(question_id)
    if error:
        return error
    session.delete(question)
    session.commit()
    return jsonify({"ok": True})


@quizzes_bp.route("/api/quizzes/<int:quiz_id>/reorder", methods=["PUT"])
@login_required
def api_quiz_reorder(quiz_id):
    """Reorder questions within a quiz."""
    session = _get_session()
    quiz, error = _require_quiz_json(quiz_id)
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    question_ids = payload.get("question_ids", [])

    # Validate: the IDs must exactly match the quiz's question IDs
    actual_ids = set(row[0] for row in session.query(Question.id).filter_by(quiz_id=quiz_id).all())
    if set(question_ids) != actual_ids:
        return jsonify({"ok": False, "error": "Question IDs do not match quiz"}), 400

    for idx, qid in enumerate(question_ids):
        session.query(Question).filter_by(id=qid).update({"sort_order": idx})
    session.commit()
    return jsonify({"ok": True})


def _get_upload_dir():
    """Return the absolute path to the image uploads directory, creating it if needed."""
    config = current_app.config["APP_CONFIG"]
    upload_dir = os.path.abspath(config.get("paths", {}).get("upload_dir", "uploads/images"))
    os.makedirs(upload_dir, exist_ok=True)
    return upload_dir


def _validate_image_file(field_name="image"):
    """Validate an uploaded image file from the request.

    Returns (file, ext) on success or (None, error_response) on failure.
    """
    if field_name not in request.files:
        return None, (jsonify({"ok": False, "error": "No image file provided"}), 400)
    file = request.files[field_name]
    if not file.filename:
        return None, (jsonify({"ok": False, "error": "No image file provided"}), 400)

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return None, (
            jsonify({"ok": False, "error": f"Invalid file type. Allowed: {', '.join(ALLOWED_IMAGE_EXTENSIONS)}"}),
            400,
        )
    return file, ext


def _save_uploaded_image(file, ext):
    """Save an uploaded file with a UUID filename. Returns the filename."""
    filename = f"{uuid.uuid4().hex}{ext}"
    upload_dir = _get_upload_dir()
    file.save(os.path.join(upload_dir, filename))
    return filename


@quizzes_bp.route("/api/upload-image", methods=["POST"])
@login_required
def api_upload_image():
    """Upload an image file and return its URL.

    Accepts multipart form data with an 'image' field.
    Returns JSON ``{"ok": true, "url": "/uploads/images/<uuid>.<ext>", "filename": "<uuid>.<ext>"}``.
    """
    file, ext_or_error = _validate_image_file()
    if file is None:
        return ext_or_error

    filename = _save_uploaded_image(file, ext_or_error)
    return jsonify({"ok": True, "url": f"/uploads/images/{filename}", "filename": filename})


@quizzes_bp.route("/api/questions/<int:question_id>/image", methods=["POST"])
@login_required
def api_question_image_upload(question_id):
    """Upload an image for a question."""
    session = _get_session()
    question, error = _require_question_json(question_id)
    if error:
        return error

    file, ext_or_error = _validate_image_file()
    if file is None:
        return ext_or_error

    filename = _save_uploaded_image(file, ext_or_error)

    # Update question data
    q_data = question.data
    if isinstance(q_data, str):
        q_data = json.loads(q_data)
    if not isinstance(q_data, dict):
        q_data = {}
    q_data["image_ref"] = filename
    q_data.pop("image_description", None)

    question.data = q_data
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(question, "data")
    session.commit()

    return jsonify({"ok": True, "image_ref": filename, "url": f"/uploads/images/{filename}"})


@quizzes_bp.route("/api/questions/<int:question_id>/image", methods=["DELETE"])
@login_required
def api_question_image_remove(question_id):
    """Remove image reference from a question (does not delete file)."""
    session = _get_session()
    question, error = _require_question_json(question_id)
    if error:
        return error

    q_data = question.data
    if isinstance(q_data, str):
        q_data = json.loads(q_data)
    if not isinstance(q_data, dict):
        q_data = {}
    q_data.pop("image_ref", None)

    question.data = q_data
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(question, "data")
    session.commit()

    return jsonify({"ok": True})


@quizzes_bp.route("/api/questions/<int:question_id>/image-description", methods=["DELETE"])
@login_required
def api_question_image_description_remove(question_id):
    """Clear the image_description field from a question's data."""
    session = _get_session()
    question, error = _require_question_json(question_id)
    if error:
        return error

    q_data = question.data
    if isinstance(q_data, str):
        q_data = json.loads(q_data)
    if not isinstance(q_data, dict):
        q_data = {}
    q_data.pop("image_description", None)

    question.data = q_data
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(question, "data")
    session.commit()

    return jsonify({"ok": True})


@quizzes_bp.route("/api/questions/<int:question_id>/regenerate", methods=["POST"])
@login_required
def api_question_regenerate(question_id):
    """Regenerate a single question using the configured model."""
    payload = request.get_json(silent=True) or {}
    try:
        result = quiz_services.regenerate_question(
            service_context(),
            quiz_services.RegenerateQuestionRequest(
                question_id=question_id, teacher_notes=str(payload.get("teacher_notes") or "")[:2000]
            ),
        )
    except ServiceError as err:
        return jsonify({"ok": False, "error": err.user_message}), err.http_status

    return jsonify(
        {
            "ok": True,
            "question": {
                "id": result.id,
                "text": result.text,
                "points": result.points,
                "question_type": result.type,
                "data": result.data,
            },
        }
    )


# --- Quiz Generation ---


@quizzes_bp.route("/generate")
@login_required
def generate_redirect():
    """Redirect /generate to the first class's generate page, or the new-class form."""
    classes = class_services.list_classes(service_context()).items
    if classes:
        return redirect(f"/classes/{classes[0].id}/generate")
    flash("Create a class first before generating a quiz.", "info")
    return redirect("/classes/new")


def _render_generate_form(class_obj, config, error=None):
    extra = {"error": error} if error else {}
    return render_template(
        "quizzes/generate.html",
        class_obj=class_obj,
        providers=get_provider_info(config),
        current_provider=config.get("llm", {}).get("provider", "mock"),
        last_provider=config.get("last_provider", {}).get("quiz", ""),
        context_packs=list_packs(_get_session(), class_obj.id),
        **extra,
    )


@quizzes_bp.route("/classes/<int:class_id>/generate", methods=["GET", "POST"])
@login_required
def quiz_generate(class_id):
    """Generate a quiz for a class via form POST or render the form on GET."""
    ctx = service_context()
    try:
        class_obj = access.require_class(ctx, class_id)
    except ServiceError:
        abort(404)

    config = ctx.config

    if request.method == "POST":
        try:
            num_questions = max(1, min(int(request.form.get("num_questions", 20)), 100))
        except (ValueError, TypeError):
            num_questions = 20
        grade_level = request.form.get("grade_level", "").strip() or None
        sol_raw = request.form.get("sol_standards", "").strip()
        sol_standards = [s.strip() for s in sol_raw.split(",") if s.strip()] if sol_raw else None

        # Parse independent question types (F6); default to multiple choice and true/false
        question_types = request.form.getlist("question_types") or ["mc", "tf"]

        # Parse cognitive framework fields
        cognitive_framework = request.form.get("cognitive_framework", "").strip() or None
        cognitive_distribution = None
        dist_raw = request.form.get("cognitive_distribution", "").strip()
        if dist_raw:
            try:
                cognitive_distribution = json.loads(dist_raw)
            except (json.JSONDecodeError, ValueError):
                cognitive_distribution = None
        try:
            difficulty = max(1, min(int(request.form.get("difficulty", 3)), 5))
        except (ValueError, TypeError):
            difficulty = 3

        # Per-quiz provider override
        provider_override = request.form.get("provider", "").strip() or None

        # Optional saved context pack (ADR 0004); it must belong to this class
        raw_pack_id = request.form.get("context_pack_id", "").strip()
        context_pack_id = int(raw_pack_id) if raw_pack_id.isdigit() else None
        if raw_pack_id and context_pack_id is None:
            abort(404)  # the service checks the pack belongs to this class

        try:
            quiz = quiz_services.generate_quiz(
                ctx,
                quiz_services.GenerateQuizRequest(
                    class_id=class_id,
                    num_questions=num_questions,
                    grade_level=grade_level,
                    standards=sol_standards,
                    topics=request.form.get("topics", "").strip(),
                    content_text=request.form.get("content_text", "").strip(),
                    question_types=question_types,
                    cognitive_framework=cognitive_framework,
                    cognitive_distribution=cognitive_distribution,
                    difficulty=difficulty,
                    provider=provider_override,
                    context_pack_id=context_pack_id,
                ),
            )
        except ServiceError as err:
            if err.code == "not_found":
                abort(404)
            flash(err.user_message, "error")
            return _render_generate_form(
                class_obj, config, error="Quiz generation failed. Check your provider settings and try again."
            )

        # Remember last-used provider for quiz generation
        if provider_override:
            config.setdefault("last_provider", {})["quiz"] = provider_override
            save_config(config)
        flash("Quiz generated successfully.", "success")
        return redirect(url_for("quizzes.quiz_detail", quiz_id=quiz.id), code=303)

    return _render_generate_form(class_obj, config)


# --- Cost Estimate API ---


@quizzes_bp.route("/api/estimate-cost")
@login_required
def estimate_cost():
    """Return estimated cost for quiz generation based on form parameters."""
    config = current_app.config["APP_CONFIG"]

    # Allow provider override from query param; fall back to config default
    provider_param = request.args.get("provider", "").strip()
    num_questions = request.args.get("num_questions", 10, type=int)
    num_questions = max(1, min(num_questions, 50))

    # Build a temporary config with the requested provider
    estimate_config = dict(config)
    estimate_config["llm"] = dict(config.get("llm", {}))
    if provider_param:
        estimate_config["llm"]["provider"] = provider_param

    try:
        pipeline = estimate_pipeline_cost(estimate_config)
    except Exception:
        return jsonify({"estimated_cost": "$0.00", "error": "Could not calculate estimate"})

    is_mock = pipeline["provider"] == "mock"

    if is_mock:
        return jsonify(
            {
                "estimated_cost": "$0.00",
                "estimated_tokens": 0,
                "model": "mock",
                "is_mock": True,
                "message": "Mock mode -- no API costs",
            }
        )

    # Scale estimate by question count (base estimate assumes ~10 questions)
    scale_factor = num_questions / 10.0
    base_cost = pipeline["estimated_max_cost"]
    scaled_cost = base_cost * scale_factor

    # Estimate tokens: ~200 input + ~100 output per question, times pipeline calls
    estimated_tokens = int((200 + 100) * num_questions * pipeline["max_calls"])

    return jsonify(
        {
            "estimated_cost": f"${scaled_cost:.4f}",
            "estimated_cost_raw": round(scaled_cost, 6),
            "estimated_tokens": estimated_tokens,
            "model": pipeline["model"],
            "provider": pipeline["provider"],
            "is_mock": False,
            "max_calls": pipeline["max_calls"],
        }
    )


# --- Costs ---


@quizzes_bp.route("/costs", methods=["GET", "POST"])
@login_required
def costs():
    """Show API cost tracking dashboard with provider info and budget."""
    config = current_app.config["APP_CONFIG"]

    if request.method == "POST":
        budget_raw = request.form.get("monthly_budget", "").strip()
        try:
            budget_val = float(budget_raw) if budget_raw else 0
        except ValueError:
            budget_val = 0
        config.setdefault("llm", {})["monthly_budget"] = budget_val
        save_config(config)
        flash("Monthly budget updated.", "success")
        return redirect(url_for("quizzes.costs"), code=303)

    provider = config.get("llm", {}).get("provider", "unknown")
    stats = get_cost_summary()
    budget = check_budget(config)
    monthly = get_monthly_total()
    return render_template(
        "costs.html",
        stats=stats,
        provider=provider,
        budget=budget,
        monthly=monthly,
    )


# --- Image Search API ---


@quizzes_bp.route("/api/image-search")
@login_required
def api_image_search():
    """Search Pixabay for images. Requires PIXABAY_API_KEY in .env."""
    api_key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not api_key:
        return jsonify(
            {
                "ok": False,
                "configured": False,
                "error": "Pixabay image search is not configured.",
                "setup_url": url_for("settings.pixabay_wizard"),
            }
        )

    query = (request.args.get("q") or "").strip()
    if not query:
        return jsonify({"ok": False, "error": "Search query is required."}), 400

    image_type = request.args.get("type", "illustration").strip()
    if image_type not in ("illustration", "photo", "vector", "all"):
        image_type = "illustration"

    import requests as http_requests

    try:
        resp = http_requests.get(
            "https://pixabay.com/api/",
            params={
                "key": api_key,
                "q": query,
                "image_type": image_type,
                "per_page": 12,
                "safesearch": "true",
            },
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        logger.exception("Pixabay API request failed")
        return jsonify({"ok": False, "error": "Image search request failed. Please try again."}), 502

    hits = [
        {
            "id": h.get("id"),
            "thumbnail": h.get("previewURL", ""),
            "medium": h.get("webformatURL", ""),
            "tags": h.get("tags", ""),
            "page_url": h.get("pageURL", ""),
            "width": h.get("webformatWidth", 0),
            "height": h.get("webformatHeight", 0),
        }
        for h in data.get("hits", [])
    ]

    return jsonify({"ok": True, "configured": True, "hits": hits})


@quizzes_bp.route("/api/questions/<int:question_id>/image-from-url", methods=["POST"])
@login_required
def api_question_image_from_url(question_id):
    """Download an image from a URL and attach it to a question."""
    session = _get_session()
    question, error = _require_question_json(question_id)
    if error:
        return error

    payload = request.get_json(silent=True) or {}
    image_url = (payload.get("url") or "").strip()
    if not image_url:
        return jsonify({"ok": False, "error": "Image URL is required"}), 400

    import requests as http_requests

    try:
        resp = http_requests.get(image_url, timeout=15, stream=True)
        resp.raise_for_status()
    except Exception:
        logger.exception("Failed to download image from URL")
        return jsonify({"ok": False, "error": "Failed to download image from the provided URL."}), 400

    content_type = resp.headers.get("Content-Type", "")
    if not content_type.startswith("image/"):
        return jsonify({"ok": False, "error": f"URL does not point to an image (content-type: {content_type})."}), 400

    # Check size limit (10 MB)
    content_length = resp.headers.get("Content-Length")
    if content_length and int(content_length) > 10 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Image is too large (max 10 MB)."}), 400

    # Determine extension from content type
    ext_map = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
    }
    ext = ext_map.get(content_type.split(";")[0].strip(), ".jpg")

    filename = f"{uuid.uuid4().hex}{ext}"
    upload_dir = _get_upload_dir()
    filepath = os.path.join(upload_dir, filename)

    # Stream to disk with size guard
    total = 0
    max_size = 10 * 1024 * 1024
    with open(filepath, "wb") as f:
        for chunk in resp.iter_content(chunk_size=8192):
            total += len(chunk)
            if total > max_size:
                f.close()
                os.remove(filepath)
                return jsonify({"ok": False, "error": "Image is too large (max 10 MB)."}), 400
            f.write(chunk)

    # Update question data
    q_data = question.data
    if isinstance(q_data, str):
        q_data = json.loads(q_data)
    if not isinstance(q_data, dict):
        q_data = {}
    q_data["image_ref"] = filename
    q_data.pop("image_description", None)

    question.data = q_data
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(question, "data")
    session.commit()

    return jsonify({"ok": True, "image_ref": filename, "url": f"/uploads/images/{filename}"})


# --- Server-Side TTS ---


@quizzes_bp.route("/api/quizzes/<int:quiz_id>/tts-status")
@login_required
def api_tts_status(quiz_id):
    """Check TTS availability and whether audio has been generated for a quiz."""
    reason = tts_unavailable_reason(current_app.config.get("APP_CONFIG"))
    if reason:
        return jsonify({"available": False, "has_audio": False, "message": reason})

    return jsonify({"available": True, "has_audio": has_audio(quiz_id)})


@quizzes_bp.route("/quizzes/<int:quiz_id>/generate-audio", methods=["POST"])
@login_required
def quiz_generate_audio(quiz_id):
    """Generate MP3 audio for the questions the privacy guard clears (ADR 0012)."""
    config = current_app.config.get("APP_CONFIG")
    reason = tts_unavailable_reason(config)
    if reason:
        return jsonify({"ok": False, "error": reason}), 400

    session = _get_session()
    quiz, error = _require_quiz_json(quiz_id)
    if error:
        return error

    questions = session.query(Question).filter_by(quiz_id=quiz_id).order_by(Question.sort_order, Question.id).all()

    if not questions:
        return jsonify({"ok": False, "error": "Quiz has no questions"}), 400

    # Build question dicts for the generator
    question_dicts = []
    for q in questions:
        data = q.data
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            data = {}
        question_dicts.append({"id": q.id, "text": q.text or data.get("text", ""), "options": data.get("options", [])})

    lang = request.json.get("lang", "en") if request.is_json else "en"
    audio_dir = get_quiz_audio_dir(quiz_id)

    try:
        result = generate_quiz_audio(question_dicts, audio_dir, lang=lang, config=config)
    except ProviderError as e:
        # The roster could not be read: nothing was sent.
        return jsonify({"ok": False, "error": e.user_message}), 503
    except Exception:
        logger.exception("Audio generation failed for quiz %s", quiz_id)
        return jsonify({"ok": False, "error": "Audio generation failed. Check the server log."}), 500

    numbers = {q["id"]: i for i, q in enumerate(question_dicts, start=1)}
    skipped = [{**s.to_public_dict(), "number": numbers.get(s.question_id)} for s in result.skipped]
    return jsonify(
        {
            "ok": True,
            "generated": len(result.generated),
            "total": len(question_dicts),
            "skipped": skipped,
            "failed": len(result.failed),
            "truncated": result.truncated,
        }
    )


@quizzes_bp.route("/quizzes/<int:quiz_id>/audio/<int:question_id>.mp3")
@login_required
def quiz_serve_audio(quiz_id, question_id):
    """Serve a single question's audio MP3 file."""
    _require_quiz_or_404(quiz_id)
    audio_dir = get_quiz_audio_dir(quiz_id)
    filepath = os.path.join(audio_dir, f"q{question_id}.mp3")
    if not os.path.isfile(filepath):
        abort(404)
    return send_file(filepath, mimetype="audio/mpeg")


@quizzes_bp.route("/quizzes/<int:quiz_id>/audio/download")
@login_required
def quiz_download_audio(quiz_id):
    """Download all audio files for a quiz as a ZIP archive."""
    quiz = _require_quiz_or_404(quiz_id)

    audio_dir = get_quiz_audio_dir(quiz_id)
    if not has_audio(quiz_id):
        abort(404)

    safe_title = re.sub(r"[^\w\s\-]", "", quiz.title or "quiz")
    safe_title = re.sub(r"\s+", "_", safe_title.strip())[:80] or "quiz"

    buf = bundle_audio_zip(audio_dir, quiz_title=safe_title)
    return send_file(buf, as_attachment=True, download_name=f"{safe_title}_audio.zip", mimetype="application/zip")
