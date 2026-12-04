"""Deterministic analysis: Bloom's/DOK distribution and readability. No model is called."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.cognitive_frameworks import BLOOMS_LEVELS, DOK_LEVELS
from src.deterministic_layers import estimate_text_complexity, get_lexile_band
from src.export_utils import parse_json_field
from src.services.access import require_quiz
from src.services.context import RequestContext
from src.services.errors import invalid
from src.services.quizzes import _questions
from src.services.registry import READS, service
from src.services.schema import meta


@dataclass
class LevelCount:
    """How many questions sit at one cognitive level."""

    number: int
    name: str
    count: int
    percent: float


@dataclass
class CognitiveDistributionRequest:
    """Which quiz."""

    quiz_id: int


@dataclass
class CognitiveDistribution:
    """Questions per Bloom's and DOK level, counted from each question's tagged level."""

    quiz_id: int
    total_questions: int
    blooms: list[LevelCount]
    dok: list[LevelCount]
    unclassified: int


@dataclass
class ReadabilityRequest:
    """Text to measure, and optionally the grade it is meant for."""

    text: str = field(metadata=meta("Text to measure; it never leaves this computer", min_length=1, max_length=50000))
    grade_level: str | None = field(default=None, metadata=meta("e.g. '8th Grade', to compare against", max_length=100))


@dataclass
class ReadabilityResult:
    """Flesch-Kincaid grade, counts and the Lexile band for the target grade."""

    grade_level: float
    total_words: int
    total_sentences: int
    total_syllables: int
    avg_words_per_sentence: float
    avg_syllables_per_word: float
    lexile_estimate: str
    target_lexile_min: int | None = None
    target_lexile_max: int | None = None
    target_label: str | None = None


def _level_of(data: dict[str, Any], levels: list[dict[str, Any]], framework: str) -> int | None:
    """The question's level number in *framework*, or None."""
    if (data.get("cognitive_framework") or "").lower() != framework:
        return None
    number = data.get("cognitive_level_number")
    try:
        number = int(number) if number is not None else None
    except (TypeError, ValueError):
        number = None
    if number is None:
        name = str(data.get("cognitive_level") or "").strip().lower()
        for lvl in levels:
            if lvl["name"].lower() == name:
                return int(lvl["number"])
        return None
    return number if any(lvl["number"] == number for lvl in levels) else None


def _counts(datas: list[dict[str, Any]], levels: list[dict[str, Any]], framework: str) -> tuple[list[LevelCount], int]:
    tally = {lvl["number"]: 0 for lvl in levels}
    classified = 0
    for data in datas:
        number = _level_of(data, levels, framework)
        if number is not None:
            tally[number] += 1
            classified += 1
    total = len(datas) or 1
    return (
        [
            LevelCount(lvl["number"], lvl["name"], tally[lvl["number"]], round(100 * tally[lvl["number"]] / total, 1))
            for lvl in levels
        ],
        classified,
    )


@service(READS, request=CognitiveDistributionRequest, result=CognitiveDistribution)
def cognitive_distribution(ctx: RequestContext, req: CognitiveDistributionRequest) -> CognitiveDistribution:
    """Count a quiz's questions by Bloom's and DOK level."""
    quiz = require_quiz(ctx, req.quiz_id)
    datas = []
    for q in _questions(ctx, quiz.id):
        data = parse_json_field(q.data, {})
        datas.append(data if isinstance(data, dict) else {})
    blooms, n_blooms = _counts(datas, BLOOMS_LEVELS, "blooms")
    dok, n_dok = _counts(datas, DOK_LEVELS, "dok")
    return CognitiveDistribution(
        quiz_id=quiz.id,
        total_questions=len(datas),
        blooms=blooms,
        dok=dok,
        unclassified=len(datas) - n_blooms - n_dok,
    )


@service(READS, request=ReadabilityRequest, result=ReadabilityResult)
def readability(ctx: RequestContext, req: ReadabilityRequest) -> ReadabilityResult:
    """Estimate reading level (Flesch-Kincaid) of a text."""
    try:
        stats = estimate_text_complexity(req.text or "")
    except ValueError as exc:
        raise invalid(str(exc)) from None
    result = ReadabilityResult(**stats)
    band = get_lexile_band(req.grade_level) if req.grade_level else None
    if band:
        result.target_lexile_min = band["min"]
        result.target_lexile_max = band["max"]
        result.target_label = band["label"]
    return result
