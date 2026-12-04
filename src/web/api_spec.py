"""The REST API's endpoint table and its OpenAPI 3.1 document (ADR 0006).

``ENDPOINTS`` is the single list the ``/api/v1`` blueprint registers routes
from and the OpenAPI document is generated from. Request and response schemas
come from the service dataclasses (``src.services.schema``), so the routes,
the spec and the services cannot drift apart. ``docs/api/openapi.json`` is a
committed copy; ``scripts/export_openapi.py`` regenerates it and a test fails
if it is stale.
"""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Callable
from dataclasses import dataclass

from src.services import analysis, classes, privacy, question_bank, quizzes, research, standards, tokens
from src.services.errors import ERROR_STATUS
from src.services.registry import WRITES
from src.services.schema import _field_schema, add_component

API_PREFIX = "/api/v1"
API_VERSION = "1.0.0"


@dataclass(frozen=True)
class Endpoint:
    method: str  # GET or POST
    path: str  # OpenAPI style, e.g. /quizzes/{quiz_id}
    service: Callable
    operation_id: str
    tag: str
    status: int = 200
    binary: bool = False  # response is a file, not JSON

    @property
    def info(self):
        return self.service.service_info

    @property
    def path_params(self) -> list[str]:
        return [part[1:-1] for part in self.path.split("/") if part.startswith("{")]

    @property
    def flask_rule(self) -> str:
        rule = self.path
        for name in self.path_params:
            rule = rule.replace("{" + name + "}", f"<int:{name}>")
        return API_PREFIX + rule

    @property
    def in_query(self) -> bool:
        return self.method == "GET"


ENDPOINTS: list[Endpoint] = [
    Endpoint("GET", "/me", tokens.whoami, "getMe", "Account"),
    Endpoint("GET", "/classes", classes.list_classes, "listClasses", "Classes"),
    Endpoint("POST", "/classes", classes.create_class, "createClass", "Classes", status=201),
    Endpoint("GET", "/quizzes", quizzes.list_quizzes, "listQuizzes", "Quizzes"),
    Endpoint("POST", "/quizzes", quizzes.generate_quiz, "generateQuiz", "Quizzes", status=201),
    Endpoint("GET", "/quizzes/{quiz_id}", quizzes.get_quiz, "getQuiz", "Quizzes"),
    Endpoint("GET", "/quizzes/{quiz_id}/export", quizzes.export_quiz, "exportQuiz", "Quizzes", binary=True),
    Endpoint(
        "GET",
        "/quizzes/{quiz_id}/cognitive-distribution",
        analysis.cognitive_distribution,
        "getCognitiveDistribution",
        "Analysis",
    ),
    Endpoint(
        "POST", "/questions/{question_id}/regenerate", quizzes.regenerate_question, "regenerateQuestion", "Quizzes"
    ),
    Endpoint("GET", "/question-bank", question_bank.search_question_bank, "searchQuestionBank", "Quizzes"),
    Endpoint("GET", "/standards/search", standards.search_standards, "searchStandards", "Standards"),
    Endpoint("GET", "/standards/lookup", standards.lookup_standard, "lookupStandard", "Standards"),
    Endpoint("POST", "/tools/readability", analysis.readability, "readability", "Analysis"),
    Endpoint("POST", "/privacy/preview", privacy.preview_redaction, "previewRedaction", "Privacy"),
    Endpoint("GET", "/research/summary", research.research_summary, "getResearchSummary", "Research"),
    Endpoint("GET", "/research/export", research.export_research, "exportResearch", "Research", binary=True),
]


def _request_fields(ep: Endpoint):
    cls = ep.info.request_type
    if cls is None:
        return []
    hints = typing.get_type_hints(cls)
    return [(f, hints[f.name]) for f in dataclasses.fields(cls)]


def _is_required(f: dataclasses.Field) -> bool:
    return f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING  # type: ignore[misc]


def _operation(ep: Endpoint, components: dict) -> dict:
    info = ep.info
    scope = "write" if info.access == WRITES else "read"
    description = info.summary + "."
    if info.task:
        description += (
            f" Calls a language model (task `{info.task}`): the privacy guard redacts the request and the"
            " task's data policy and the teacher's monthly budget are enforced by the model gateway."
        )
    else:
        description += " Deterministic: no language model is called."
    op: dict = {
        "operationId": ep.operation_id,
        "summary": info.summary,
        "description": description,
        "tags": [ep.tag],
        "security": [{"bearerAuth": []}, {"sessionCookie": []}],
        "x-quizweaver-access": info.access,
        "x-required-scope": scope,
    }
    if info.task:
        op["x-model-task"] = info.task

    params = []
    body_props, body_required = {}, []
    for f, tp in _request_fields(ep):
        schema = _field_schema(f, tp, components)
        if f.name in ep.path_params:
            params.append({"name": f.name, "in": "path", "required": True, "schema": schema})
        elif ep.in_query:
            param = {"name": f.name, "in": "query", "required": _is_required(f), "schema": schema}
            if schema.get("description"):
                param["description"] = schema["description"]
            params.append(param)
        else:
            body_props[f.name] = schema
            if _is_required(f):
                body_required.append(f.name)
    if params:
        op["parameters"] = params
    if not ep.in_query and ep.info.request_type is not None:
        cls = ep.info.request_type
        if not ep.path_params:
            add_component(cls, components)
            body_schema = {"$ref": f"#/components/schemas/{cls.__name__}"}
        else:
            body_schema = {"type": "object", "properties": body_props, "additionalProperties": False}
            if body_required:
                body_schema["required"] = body_required
        op["requestBody"] = {
            "required": bool(body_required) or not ep.path_params,
            "content": {"application/json": {"schema": body_schema}},
        }

    responses: dict = {}
    if ep.binary:
        responses[str(ep.status)] = {
            "description": "The exported file (Content-Disposition gives the file name).",
            "content": {
                mime: {"schema": {"type": "string", "contentMediaType": mime}}
                for mime in (
                    "text/csv",
                    "text/plain",
                    "application/pdf",
                    "application/zip",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        }
    else:
        result = info.result_type
        add_component(result, components)
        responses[str(ep.status)] = {
            "description": (result.__doc__ or result.__name__).strip().splitlines()[0],
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{result.__name__}"}}},
        }
    for code in sorted({400, 401, 403, 404} | ({429, 500, 502} if info.task else set())):
        responses[str(code)] = {"$ref": f"#/components/responses/E{code}"}
    op["responses"] = responses
    return op


def build_openapi() -> dict:
    """The OpenAPI 3.1 document for ``/api/v1``."""
    components: dict = {}
    paths: dict = {}
    for ep in ENDPOINTS:
        paths.setdefault(API_PREFIX + ep.path, {})[ep.method.lower()] = _operation(ep, components)

    components["ErrorBody"] = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "enum": sorted(ERROR_STATUS)},
            "message": {"type": "string", "description": "Plain-language message safe to show a teacher"},
        },
        "required": ["code", "message"],
        "additionalProperties": False,
    }
    components["Error"] = {
        "type": "object",
        "properties": {"error": {"$ref": "#/components/schemas/ErrorBody"}},
        "required": ["error"],
        "additionalProperties": False,
    }
    descriptions = {
        400: "The request was not valid.",
        401: "No valid token or signed-in session.",
        403: "The token lacks the needed scope, or the route policy refused the model.",
        404: "Not found, or it belongs to another teacher.",
        429: "The teacher's monthly model budget is used up.",
        500: "Generation failed.",
        502: "The model provider failed.",
    }
    responses = {
        f"E{code}": {
            "description": text,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
        }
        for code, text in descriptions.items()
    }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "QuizWeaver API",
            "version": API_VERSION,
            "summary": "Language-model-assisted teaching tools, safe for students by default.",
            "description": (
                "A thin adapter over QuizWeaver's service layer (ADR 0003, ADR 0006). Every model call goes "
                "through the privacy guard and the policy-routed gateway. A teacher can only reach their own "
                "class sections (and shared ones). Generated content is a draft for the teacher to review."
            ),
            "license": {"name": "MIT", "identifier": "MIT"},
        },
        "servers": [{"url": "http://127.0.0.1:5000", "description": "Local QuizWeaver"}],
        "tags": [
            {"name": t} for t in ("Account", "Classes", "Quizzes", "Analysis", "Standards", "Privacy", "Research")
        ],
        "paths": paths,
        "components": {
            "schemas": dict(sorted(components.items())),
            "responses": responses,
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Personal access token (qw_...), from Settings > API tokens or `api-token create`.",
                },
                "sessionCookie": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "session",
                    "description": "Signed-in web session; POST requests also need the X-CSRFToken header.",
                },
            },
        },
    }
