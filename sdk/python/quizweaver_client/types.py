"""Response shapes for the QuizWeaver API, matching ``docs/api/openapi.json``.

Dates are ISO 8601 strings. Optional values may be ``None``.
"""

from __future__ import annotations

from typing import Any, TypedDict


class Me(TypedDict):
    user_id: int | None
    username: str | None
    display_name: str | None
    scopes: list[str]
    source: str


class ClassSummary(TypedDict):
    id: int
    name: str
    grade_level: str | None
    subject: str | None
    owned: bool
    quiz_count: int
    created_at: str | None


class ClassList(TypedDict):
    items: list[ClassSummary]


class QuestionOut(TypedDict):
    id: int
    type: str | None
    text: str | None
    points: float | None
    title: str | None
    data: dict[str, Any]
    saved_to_bank: bool


class QuizSummary(TypedDict):
    id: int
    title: str | None
    status: str | None
    class_id: int | None
    class_name: str
    question_count: int
    reading_level: str | None
    parent_quiz_id: int | None
    created_at: str | None


class QuizDetail(TypedDict):
    id: int
    title: str | None
    status: str | None
    class_id: int | None
    class_name: str
    reading_level: str | None
    parent_quiz_id: int | None
    created_at: str | None
    style_profile: dict[str, Any]
    generation_metadata: dict[str, Any] | None
    questions: list[QuestionOut]


class QuizList(TypedDict):
    items: list[QuizSummary]
    page: int
    per_page: int
    total: int
    total_pages: int


class LevelCount(TypedDict):
    number: int
    name: str
    count: int
    percent: float


class CognitiveDistribution(TypedDict):
    quiz_id: int
    total_questions: int
    blooms: list[LevelCount]
    dok: list[LevelCount]
    unclassified: int


class BankQuestion(TypedDict):
    question: QuestionOut
    quiz_id: int | None
    quiz_title: str


class QuestionBankResult(TypedDict):
    items: list[BankQuestion]
    total: int


class StandardOut(TypedDict):
    id: int
    code: str
    description: str
    subject: str | None
    grade_band: str | None
    strand: str | None
    standard_set: str
    source: str | None
    full_text: str | None
    essential_knowledge: list[str]
    essential_understandings: list[str]
    essential_skills: list[str]


class StandardSearchResult(TypedDict):
    results: list[StandardOut]
    total: int
    truncated: bool


class ReadabilityResult(TypedDict):
    grade_level: float
    total_words: int
    total_sentences: int
    total_syllables: int
    avg_words_per_sentence: float
    avg_syllables_per_word: float
    lexile_estimate: str
    target_lexile_min: int | None
    target_lexile_max: int | None
    target_label: str | None


class Placeholder(TypedDict):
    placeholder: str
    category: str
    reason: str


class RedactionPreview(TypedDict):
    text: str
    total: int
    by_category: dict[str, int]
    placeholders: list[Placeholder]
