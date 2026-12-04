"""A thin, typed client for QuizWeaver's REST API (``/api/v1``).

Standard library only. Each method maps to one endpoint in
``docs/api/openapi.json``; results are plain dicts typed with ``TypedDict``.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Literal

from quizweaver_client.types import (
    ClassList,
    ClassSummary,
    CognitiveDistribution,
    Me,
    QuestionBankResult,
    QuestionOut,
    QuizDetail,
    QuizList,
    ReadabilityResult,
    RedactionPreview,
    StandardOut,
    StandardSearchResult,
)

ExportFormat = Literal["csv", "docx", "gift", "pdf", "qti", "quizizz"]


class QuizWeaverError(Exception):
    """An error response from the API.

    Attributes:
        status: HTTP status code.
        code: Machine-readable code, e.g. ``not_found``, ``route_policy``, ``budget_exceeded``.
        message: Plain-language message, safe to show a teacher.
    """

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class Response:
    """What a transport returns: status, headers and body bytes."""

    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body


Transport = Callable[[str, str, dict, bytes | None], Response]


def urllib_transport(timeout: float = 120.0) -> Transport:
    """The default transport: ``urllib.request``. Generation can take a while, hence the long timeout."""

    def send(method: str, url: str, headers: dict, body: bytes | None) -> Response:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (caller chooses the URL)
                return Response(resp.status, dict(resp.headers), resp.read())
        except urllib.error.HTTPError as err:
            return Response(err.code, dict(err.headers or {}), err.read())

    return send


class QuizWeaverClient:
    """Client for one QuizWeaver server.

    Args:
        base_url: Where QuizWeaver runs, e.g. ``http://127.0.0.1:5000``.
        token: A personal access token (``qw_...``) from Settings > API tokens
            or ``python main.py api-token create``.
        transport: Optional function that sends requests (used by tests).

    Example::

        qw = QuizWeaverClient("http://127.0.0.1:5000", token="qw_...")
        cls = qw.create_class("Period 3", grade_level="8th Grade")
        quiz = qw.generate_quiz(cls["id"], num_questions=5, topics="photosynthesis")
    """

    def __init__(self, base_url: str, token: str, transport: Transport | None = None):
        if not token:
            raise ValueError("A token is required. Create one in Settings > API tokens.")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._send = transport or urllib_transport()

    def __repr__(self) -> str:  # never show the token
        return f"QuizWeaverClient({self.base_url!r})"

    # --- plumbing ---------------------------------------------------------------

    def _request(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        url = f"{self.base_url}/api/v1{path}"
        clean = {k: _query(v) for k, v in (params or {}).items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps({k: v for k, v in body.items() if v is not None}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        resp = self._send(method, url, headers, data)
        if resp.status >= 400:
            try:
                err = json.loads(resp.body.decode("utf-8"))["error"]
                raise QuizWeaverError(resp.status, err.get("code", "error"), err.get("message", ""))
            except (ValueError, KeyError, TypeError, AttributeError):
                raise QuizWeaverError(resp.status, "http_error", resp.body[:200].decode("utf-8", "replace")) from None
        return resp

    def _json(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> Any:
        return json.loads(self._request(method, path, params, body).body.decode("utf-8"))

    # --- account and classes ---------------------------------------------------

    def me(self) -> Me:
        """Which teacher this token belongs to, and its scopes."""
        return self._json("GET", "/me")

    def list_classes(self) -> ClassList:
        """Your class sections and shared ones."""
        return self._json("GET", "/classes")

    def create_class(self, name: str, grade_level: str | None = None, subject: str | None = None) -> ClassSummary:
        """Create a class section you own (needs a write token)."""
        return self._json("POST", "/classes", body={"name": name, "grade_level": grade_level, "subject": subject})

    # --- quizzes ----------------------------------------------------------------

    def list_quizzes(
        self,
        q: str | None = None,
        status: str | None = None,
        class_id: int | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> QuizList:
        return self._json(
            "GET",
            "/quizzes",
            params={"q": q, "status": status, "class_id": class_id, "page": page, "per_page": per_page},
        )

    def generate_quiz(
        self,
        class_id: int,
        num_questions: int = 10,
        *,
        grade_level: str | None = None,
        standards: list[str] | None = None,
        topics: str = "",
        content_text: str = "",
        question_types: list[str] | None = None,
        cognitive_framework: Literal["blooms", "dok"] | None = None,
        cognitive_distribution: dict[str, int] | None = None,
        difficulty: int = 3,
        provider: str | None = None,
    ) -> QuizDetail:
        """Generate a draft quiz (needs a write token). Review it before students see it."""
        return self._json(
            "POST",
            "/quizzes",
            body={
                "class_id": class_id,
                "num_questions": num_questions,
                "grade_level": grade_level,
                "standards": standards,
                "topics": topics,
                "content_text": content_text,
                "question_types": question_types,
                "cognitive_framework": cognitive_framework,
                "cognitive_distribution": cognitive_distribution,
                "difficulty": difficulty,
                "provider": provider,
            },
        )

    def get_quiz(self, quiz_id: int) -> QuizDetail:
        return self._json("GET", f"/quizzes/{int(quiz_id)}")

    def export_quiz(self, quiz_id: int, format: ExportFormat = "csv", student_mode: bool = False) -> tuple[str, bytes]:
        """Download a quiz file. Returns ``(filename, content)``."""
        resp = self._request(
            "GET", f"/quizzes/{int(quiz_id)}/export", params={"format": format, "student_mode": student_mode}
        )
        disposition = resp.headers.get("content-disposition", "")
        filename = f"quiz.{format}"
        if "filename=" in disposition:
            filename = disposition.split("filename=", 1)[1].strip().strip('"')
        return filename, resp.body

    def cognitive_distribution(self, quiz_id: int) -> CognitiveDistribution:
        """Questions per Bloom's and DOK level (deterministic)."""
        return self._json("GET", f"/quizzes/{int(quiz_id)}/cognitive-distribution")

    def regenerate_question(self, question_id: int, teacher_notes: str = "") -> QuestionOut:
        """Replace one question (needs a write token)."""
        return self._json("POST", f"/questions/{int(question_id)}/regenerate", body={"teacher_notes": teacher_notes})

    def search_question_bank(self, q: str = "", type: str | None = None, limit: int = 50) -> QuestionBankResult:
        return self._json("GET", "/question-bank", params={"q": q, "type": type, "limit": limit})

    # --- standards and tools ---------------------------------------------------

    def search_standards(
        self,
        q: str,
        subject: str | None = None,
        grade_band: str | None = None,
        standard_set: str | None = None,
        limit: int = 50,
    ) -> StandardSearchResult:
        return self._json(
            "GET",
            "/standards/search",
            params={"q": q, "subject": subject, "grade_band": grade_band, "standard_set": standard_set, "limit": limit},
        )

    def lookup_standard(self, code: str) -> StandardOut:
        return self._json("GET", "/standards/lookup", params={"code": code})

    def readability(self, text: str, grade_level: str | None = None) -> ReadabilityResult:
        """Flesch-Kincaid estimate (deterministic; the text stays on the server)."""
        return self._json("POST", "/tools/readability", body={"text": text, "grade_level": grade_level})

    def preview_redaction(self, text: str) -> RedactionPreview:
        """What the privacy guard would send for some text. Nothing is sent to a model."""
        return self._json("POST", "/privacy/preview", body={"text": text})


def _query(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
