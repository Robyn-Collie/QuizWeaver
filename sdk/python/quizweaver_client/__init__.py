"""Python client for QuizWeaver's REST API. See docs/api/QUICKSTART.md."""

from quizweaver_client.client import QuizWeaverClient, QuizWeaverError, Response, urllib_transport

__all__ = ["QuizWeaverClient", "QuizWeaverError", "Response", "urllib_transport"]
__version__ = "1.0.0"
