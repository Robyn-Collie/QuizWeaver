"""REST API ``/api/v1``: a thin JSON adapter over the service layer (ADR 0006).

Routes are registered from ``src.web.api_spec.ENDPOINTS``, the same table the
OpenAPI document is generated from.

Authentication, checked before every route except ``/api/v1/openapi.json``:

* ``Authorization: Bearer qw_...`` (a personal access token). Browsers never
  attach this header on their own, so these requests skip CSRF. A bad or
  revoked token is refused outright; it never falls back to the cookie.
* Otherwise a signed-in web session. Session requests keep CSRF protection:
  POSTs need the ``X-CSRFToken`` header, as for the rest of the web UI.

Every model call still goes through the privacy guard and the route policy,
which sit below the service layer (ADR 0001, ADR 0002).
"""

from __future__ import annotations

import dataclasses
import logging
import typing
from io import BytesIO

from flask import Blueprint, current_app, g, jsonify, request, send_file
from flask import session as flask_session
from werkzeug.exceptions import HTTPException

from src.services import RequestContext, ServiceError
from src.services.errors import invalid
from src.services.schema import _is_optional, from_dict, to_jsonable
from src.services.tokens import authenticate
from src.web.api_spec import API_PREFIX, ENDPOINTS, build_openapi
from src.web.blueprints.helpers import _get_session

logger = logging.getLogger(__name__)

api_v1_bp = Blueprint("api_v1", __name__)

PUBLIC_ENDPOINTS = {"api_v1.openapi"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _error(code: str, message: str, status: int, headers: dict | None = None):
    response = jsonify({"error": {"code": code, "message": message}})
    response.status_code = status
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


@api_v1_bp.before_request
def _authenticate():
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    auth = request.headers.get("Authorization", "")
    if auth:
        scheme, _, token = auth.partition(" ")
        identity = authenticate(_get_session(), token.strip()) if scheme.lower() == "bearer" else None
        if identity is None:
            return _error(
                "unauthorized",
                "That API token is not valid. Create a new one in Settings > API tokens.",
                401,
                {"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        g.api_ctx_args = {"teacher_id": identity.user_id, "scopes": identity.scopes}
        return None
    if flask_session.get("logged_in"):
        if request.method in UNSAFE_METHODS and current_app.config.get("WTF_CSRF_ENABLED", True):
            from flask_wtf.csrf import CSRFError

            from src.web.app import csrf

            try:
                csrf.protect()
            except CSRFError:
                return _error("forbidden", "Missing or invalid CSRF token.", 403)
        g.api_ctx_args = {"teacher_id": flask_session.get("user_id"), "scopes": frozenset({"read", "write"})}
        return None
    return _error(
        "unauthorized",
        "Sign in, or send an API token as 'Authorization: Bearer <token>'.",
        401,
        {"WWW-Authenticate": "Bearer"},
    )


def _context() -> RequestContext:
    args = g.api_ctx_args
    return RequestContext(
        teacher_id=args["teacher_id"],
        session=_get_session(),
        config=current_app.config["APP_CONFIG"],
        source="api",
        scopes=args["scopes"],
    )


def _query_value(raw: str, tp, name: str):
    _, inner = _is_optional(tp)
    if inner is bool:
        if raw.lower() in ("1", "true", "yes"):
            return True
        if raw.lower() in ("0", "false", "no"):
            return False
        raise invalid(f"'{name}' must be true or false.")
    if inner is int:
        try:
            return int(raw)
        except ValueError:
            raise invalid(f"'{name}' must be a whole number.") from None
    return raw


def _build_request(ep, path_args: dict):
    cls = ep.info.request_type
    if cls is None:
        return None
    hints = typing.get_type_hints(cls)
    if ep.in_query:
        known = {f.name for f in dataclasses.fields(cls)}
        data = {}
        for key in request.args:
            if key not in known:
                raise invalid(f"Unknown query parameter: {key}.")
            data[key] = _query_value(request.args[key], hints[key], key)
    else:
        raw = request.get_data(cache=True)  # also covers chunked bodies with no Content-Length
        if raw and not request.is_json:
            raise invalid("Send a JSON body with Content-Type: application/json.")
        data = request.get_json(silent=True) if raw else {}
        if not isinstance(data, dict):
            raise invalid("The request body must be a JSON object.")
        for name in path_args:
            if name in data:
                raise invalid(f"'{name}' belongs in the URL path, not the body.")
    data.update(path_args)
    return from_dict(cls, data)


def _make_view(ep):
    def view(**path_args):
        try:
            ctx = _context()
            req = _build_request(ep, path_args)
            result = ep.service(ctx) if req is None else ep.service(ctx, req)
        except ServiceError as err:
            return _error(err.code, err.user_message, err.http_status)
        if ep.binary:
            return send_file(
                BytesIO(result.content), as_attachment=True, download_name=result.filename, mimetype=result.mimetype
            )
        response = jsonify(to_jsonable(result))
        response.status_code = ep.status
        return response

    view.__name__ = ep.operation_id
    view.__doc__ = ep.info.summary
    return view


for _ep in ENDPOINTS:
    api_v1_bp.add_url_rule(_ep.flask_rule, endpoint=_ep.operation_id, view_func=_make_view(_ep), methods=[_ep.method])


@api_v1_bp.route(f"{API_PREFIX}/openapi.json")
def openapi():
    """The OpenAPI 3.1 document (public: it describes the API, not anyone's data)."""
    return jsonify(build_openapi())


@api_v1_bp.errorhandler(HTTPException)
def _http_error(exc: HTTPException):
    code = {404: "not_found", 401: "unauthorized", 403: "forbidden"}.get(exc.code, "invalid_request")
    return _error(code, exc.description or exc.name, exc.code or 400)


@api_v1_bp.errorhandler(Exception)
def _unexpected(exc: Exception):
    logger.exception("Unhandled error in %s", request.path)
    return _error("internal_error", "Something went wrong. The details are in the server log.", 500)
