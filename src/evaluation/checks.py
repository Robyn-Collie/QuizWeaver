"""Deterministic quality checks for a generated quiz.

Pure functions: no model calls, no database, no randomness. The same
questions and expectations always give the same scores, which is what makes
them usable as a regression gate and for comparing models side by side.

Every metric is a number from 0 to 1 where higher is better, so one
tolerance rule ("did it drop by more than X?") works for all of them.

The checks reuse QuizWeaver's own rule-based layers where they exist:

- structure and answer keys: ``critic_validation.pre_validate_questions``
  (the same pre-validation the generation pipeline runs),
- reading level: ``deterministic_layers.estimate_text_complexity``
  (Flesch-Kincaid),
- cognitive levels: ``cognitive_frameworks`` (Bloom's and Webb's DOK).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from src.cognitive_frameworks import get_framework
from src.critic_validation import pre_validate_questions
from src.deterministic_layers import estimate_text_complexity

# Metrics that decide whether a case passes. A case passes the deterministic
# stage only if every one of these is 1.0. The other metrics are reported
# and gated for regressions, but a single low value does not fail a case.
HARD_METRICS = (
    "parse_ok",
    "schema_valid_rate",
    "answer_key_valid_rate",
    "count_match",
    "type_compliance_rate",
    "duplicate_free_rate",
)

SOFT_METRICS = (
    "reading_level_ok",
    "standard_coverage",
    "cognitive_tag_rate",
    "cognitive_distribution_match",
    "grounding_rate",
)

DETERMINISTIC_METRICS = HARD_METRICS + SOFT_METRICS + ("deterministic_pass",)

# How far above the top of the grade band the question wording may read
# (Flesch-Kincaid grade levels) before reading_level_ok fails. FK is noisy on
# short texts, so the allowance is generous.
READING_LEVEL_ALLOWANCE = 2.0

# Two question stems are near-duplicates when their word sets overlap this much.
DUPLICATE_JACCARD = 0.8

_STOPWORDS = frozenset(
    [
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "me",
        "more",
        "most",
        "my",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
        "true",
        "false",
        "following",
        "best",
        "according",
        "passage",
        "text",
        "answer",
        "question",
        "statement",
        "describes",
        "describe",
        "which",
    ]
)


@dataclass
class CaseScore:
    """Scores for one generated quiz against one eval case."""

    metrics: dict[str, float]
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.metrics.get("deterministic_pass", 0.0) == 1.0

    @property
    def failed_checks(self) -> list[str]:
        return [m for m in HARD_METRICS if self.metrics.get(m, 0.0) < 1.0]


# --- Text helpers ----------------------------------------------------------------


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9'-]*", text.lower())


def content_word_stems(text: str) -> list[str]:
    """Content words of *text* in order of first use, lower-case and cut to 5 letters.

    The same rule grounding uses, so 'cells' matches 'cell'. Public so other
    tools (the Model Lab's standard keywords) apply exactly this rule.
    """
    stems: dict[str, None] = {}  # ordered set
    for w in _words(text):
        if len(w) >= 4 and w not in _STOPWORDS:
            stems.setdefault(w[:5], None)
    return list(stems)


def _content_words(text: str) -> set[str]:
    """Lower-case content words, cut to 5 letters so 'cells' matches 'cell'."""
    return set(content_word_stems(text))


def question_text(q: dict[str, Any]) -> str:
    """Everything a student would read in a question, as one string."""
    parts: list[str] = []
    for key in ("text", "stimulus_text", "correct_answer", "expected_answer"):
        if q.get(key):
            parts.append(str(q[key]))
    for key in ("options", "items", "acceptable_answers", "word_bank"):
        value = q.get(key)
        if isinstance(value, list):
            parts.extend(str(v) for v in value)
    for sub in q.get("sub_questions") or []:
        if isinstance(sub, dict):
            parts.append(question_text(sub))
    return " ".join(parts)


def _stem(q: dict[str, Any]) -> str:
    return str(q.get("text") or "").strip()


# --- Individual checks -------------------------------------------------------------


def check_structure(questions: list[dict], allowed_types: list[str] | None) -> dict[str, Any]:
    """Schema and answer-key validity, using the pipeline's own pre-validation."""
    # Pre-validation runs without the type allowlist; type compliance is
    # scored on its own by check_types().
    results = pre_validate_questions(questions, None)
    n = len(questions)
    schema_ok = 0
    key_ok = 0
    issues: list[str] = []
    for r, q in zip(results, questions, strict=True):
        own = r["issues"]
        if not own:
            schema_ok += 1
            key_problems = list(r["fact_warnings"]) + _answer_key_problems(q)
            if not key_problems:
                key_ok += 1
            else:
                issues.extend(f"Q{r['index']}: {p}" for p in key_problems)
        else:
            issues.extend(f"Q{r['index']}: {i}" for i in own)
    return {
        "schema_valid_rate": schema_ok / n if n else 0.0,
        "answer_key_valid_rate": key_ok / n if n else 0.0,
        "issues": issues,
    }


def _answer_key_problems(q: dict[str, Any]) -> list[str]:
    """Answer-key problems pre-validation does not look for."""
    problems = []
    options = q.get("options")
    if q.get("type") in ("mc", "ma") and isinstance(options, list):
        normalised = [str(o).strip().lower() for o in options]
        if len(set(normalised)) != len(normalised):
            problems.append("repeated answer options make the key ambiguous")
        if any(not o for o in normalised):
            problems.append("empty answer option")
    return problems


def check_count(questions: list[dict], expected: int) -> float:
    return 1.0 if len(questions) == expected else 0.0


def check_types(questions: list[dict], allowed_types: list[str] | None) -> float:
    if not questions:
        return 0.0
    if not allowed_types:
        return 1.0
    allowed = set(allowed_types)
    return sum(1 for q in questions if q.get("type") in allowed) / len(questions)


def find_duplicates(questions: list[dict]) -> list[tuple[int, int]]:
    """Pairs (earlier, later) of questions whose stems are the same or nearly so."""
    word_sets = [set(_words(_stem(q))) for q in questions]
    pairs = []
    for j in range(len(questions)):
        for i in range(j):
            a, b = word_sets[i], word_sets[j]
            if not a or not b:
                continue
            if a == b or len(a & b) / len(a | b) >= DUPLICATE_JACCARD:
                pairs.append((i, j))
                break
    return pairs


def check_duplicates(questions: list[dict]) -> tuple[float, list[tuple[int, int]]]:
    if not questions:
        return 0.0, []
    pairs = find_duplicates(questions)
    return 1.0 - len(pairs) / len(questions), pairs


def grade_band_top(grade_band: str) -> int | None:
    """'6-8' -> 8, '9-12' -> 12, '7' -> 7, 'K-2' -> 2, 'K' -> 0."""
    numbers = re.findall(r"\d+", re.sub(r"\bK\b", "0", str(grade_band), flags=re.IGNORECASE))
    return int(numbers[-1]) if numbers else None


def check_reading_level(questions: list[dict], grade_band: str) -> tuple[float, float | None]:
    """1.0 if the question stems read at or below the band (plus allowance)."""
    stems = []
    for q in questions:
        stem = _stem(q)
        if stem:
            stems.append(stem if stem[-1] in ".?!" else stem + ".")
    top = grade_band_top(grade_band)
    if not str(grade_band).strip():
        return (1.0 if stems else 0.0), None  # no band given: nothing to check against
    if not stems or top is None:
        return 0.0, None
    try:
        grade = estimate_text_complexity(" ".join(stems))["grade_level"]
    except ValueError:
        return 0.0, None
    return (1.0 if grade <= top + READING_LEVEL_ALLOWANCE else 0.0), grade


def check_standard_coverage(
    questions: list[dict], standards: list[str], coverage_keywords: dict[str, list[str]]
) -> tuple[float, dict[str, bool]]:
    """A standard counts as covered when any of its keywords appears in the quiz.

    The keywords are chosen by the eval-set author for each case, so the rule
    is transparent and can be argued with, unlike a model's judgement.
    """
    if not standards:
        return 1.0, {}
    blob = " ".join(question_text(q) for q in questions).lower()
    covered = {}
    for code in standards:
        keywords = [k.lower() for k in coverage_keywords.get(code, [])]
        covered[code] = any(re.search(r"\b" + re.escape(k), blob) for k in keywords)
    return sum(covered.values()) / len(standards), covered


def _level_number(q: dict[str, Any], framework: str) -> int | None:
    levels = get_framework(str(framework).lower()) or []
    numbers = {lvl["number"] for lvl in levels}
    names = {lvl["name"].lower(): lvl["number"] for lvl in levels}
    tagged = q.get("cognitive_framework")
    if tagged and str(tagged).lower() != str(framework).lower():
        return None
    raw = q.get("cognitive_level_number")
    try:
        if raw is not None and not isinstance(raw, bool) and int(raw) in numbers:
            return int(raw)
    except (TypeError, ValueError):
        pass
    name = str(q.get("cognitive_level") or "").strip().lower()
    return names.get(name)


def check_cognitive(
    questions: list[dict], framework: str | None, distribution: dict | None
) -> tuple[float, float, dict[int, int]]:
    """(tag rate, distribution match, actual counts by level).

    Distribution match is the share of questions that fall in a level that
    still had room in the target distribution: 1.0 means the counts match.
    """
    if not framework:
        return 1.0, 1.0, {}
    if not questions:
        return 0.0, 0.0, {}
    actual: dict[int, int] = {}
    tagged = 0
    for q in questions:
        level = _level_number(q, framework)
        if level is not None:
            tagged += 1
            actual[level] = actual.get(level, 0) + 1
    tag_rate = tagged / len(questions)
    if not distribution:
        return tag_rate, 1.0, actual
    target = {int(k): (v.get("count", 0) if isinstance(v, dict) else int(v)) for k, v in distribution.items()}
    overlap = sum(min(target.get(level, 0), count) for level, count in actual.items())
    denominator = max(sum(target.values()), len(questions))
    return tag_rate, (overlap / denominator if denominator else 0.0), actual


def check_grounding(questions: list[dict], passage: str, min_shared: int = 2) -> float:
    """Share of questions that share at least *min_shared* content words with the passage."""
    if not questions:
        return 0.0
    source = _content_words(passage)
    grounded = sum(1 for q in questions if len(_content_words(question_text(q)) & source) >= min_shared)
    return grounded / len(questions)


# --- Whole quiz --------------------------------------------------------------------


def score_quiz(
    questions: list[dict] | None,
    *,
    num_questions: int,
    question_types: list[str] | None = None,
    grade_band: str = "",
    standards: list[str] | None = None,
    coverage_keywords: dict[str, list[str]] | None = None,
    cognitive_framework: str | None = None,
    cognitive_distribution: dict | None = None,
    passage: str = "",
) -> CaseScore:
    """Score one generated quiz against what the eval case expects.

    Args:
        questions: The generator's questions (after its own normalisation),
            or None/[] when nothing usable came back.
        num_questions: How many questions were asked for.
        question_types: Allowed question types, e.g. ["mc", "tf"].
        grade_band: Target grade band, e.g. "6-8".
        standards: Standard codes the quiz should address.
        coverage_keywords: For each standard code, words that show it was addressed.
        cognitive_framework: "blooms", "dok" or None.
        cognitive_distribution: Target count per level number.
        passage: The source passage the quiz was generated from.

    Returns:
        A CaseScore with every metric in DETERMINISTIC_METRICS.
    """
    items = list(questions or [])
    # Anything that is not a question object stays in the count and fails
    # every per-question check, rather than silently disappearing.
    questions = [q if isinstance(q, dict) else {} for q in items]
    structure = check_structure(questions, question_types)
    duplicate_free, duplicate_pairs = check_duplicates(questions)
    reading_ok, reading_grade = check_reading_level(questions, grade_band)
    coverage, covered = check_standard_coverage(questions, standards or [], coverage_keywords or {})
    tag_rate, distribution_match, levels = check_cognitive(questions, cognitive_framework, cognitive_distribution)

    metrics = {
        "parse_ok": 1.0 if any(isinstance(q, dict) for q in items) else 0.0,
        "schema_valid_rate": structure["schema_valid_rate"],
        "answer_key_valid_rate": structure["answer_key_valid_rate"],
        "count_match": check_count(questions, num_questions),
        "type_compliance_rate": check_types(questions, question_types),
        "duplicate_free_rate": duplicate_free,
        "reading_level_ok": reading_ok,
        "standard_coverage": coverage,
        "cognitive_tag_rate": tag_rate,
        "cognitive_distribution_match": distribution_match,
        "grounding_rate": check_grounding(questions, passage),
    }
    metrics["deterministic_pass"] = 1.0 if all(metrics[m] == 1.0 for m in HARD_METRICS) else 0.0
    metrics = {k: round(v, 4) for k, v in metrics.items()}
    details = {
        "question_count": len(questions),
        "types": [q.get("type") for q in questions],
        "issues": structure["issues"],
        "duplicate_pairs": duplicate_pairs,
        "reading_grade": reading_grade,
        "standards_covered": covered,
        "cognitive_levels": {str(k): v for k, v in sorted(levels.items())},
    }
    return CaseScore(metrics=metrics, details=details)
