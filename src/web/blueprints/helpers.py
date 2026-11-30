"""Shared utilities for QuizWeaver blueprint modules."""

import functools
import logging

from flask import current_app, flash, g, redirect, request, url_for
from flask import session as flask_session

from src.database import get_session

logger = logging.getLogger(__name__)

# Default credentials for backward-compatible config-based auth
DEFAULT_USERNAME = "teacher"
DEFAULT_PASSWORD = "quizweaver"

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _get_session():
    """Get a database session from the shared app engine."""
    if "db_session" not in g:
        engine = current_app.config["DB_ENGINE"]
        g.db_session = get_session(engine)
    return g.db_session


def service_context():
    """A service-layer ``RequestContext`` for the signed-in web user (ADR 0003)."""
    from src.services import RequestContext

    return RequestContext(
        teacher_id=flask_session.get("user_id"),
        session=_get_session(),
        config=current_app.config["APP_CONFIG"],
        source="web",
    )


def enforce_view_arg_ownership():
    """``before_request`` hook: 404 any page whose ``class_id`` or ``quiz_id`` the teacher may not use.

    Covers every web blueprint in one place (ADR 0003: a teacher may only act on
    their own class sections). The REST API checks ownership in the services
    with the token's teacher, so its blueprint is skipped here.
    """
    if not flask_session.get("logged_in") or (request.blueprint or "") == "api_v1":
        return None  # login_required handles signed-out visitors
    args = request.view_args or {}
    if "class_id" not in args and "quiz_id" not in args:
        return None
    from src.services import ServiceError, access

    ctx = service_context()
    try:
        if "class_id" in args:
            access.require_class(ctx, args["class_id"])
        if "quiz_id" in args:
            access.require_quiz(ctx, args["quiz_id"])
    except ServiceError:
        from flask import abort

        abort(404)
    return None


def flash_generation_error(task_label, exception):
    """Log the full exception and flash a safe, generic error message.

    Prevents leaking internal details (file paths, SQL, tracebacks) to the UI
    while still logging the full error for debugging.
    """
    logger.exception("%s failed: %s", task_label, exception)
    flash(
        f"{task_label} failed. Check your provider settings and try again.",
        "error",
    )


def login_required(f):
    """Decorator to require login for a route."""

    @functools.wraps(f)
    def decorated_function(*args, **kwargs):
        if not flask_session.get("logged_in"):
            return redirect(url_for("auth.login", next=request.url), code=303)
        # Populate g.current_user for templates
        g.current_user = {
            "id": flask_session.get("user_id"),
            "username": flask_session.get("username"),
            "display_name": flask_session.get("display_name"),
            "role": flask_session.get("role", "teacher"),
        }
        return f(*args, **kwargs)

    return decorated_function
