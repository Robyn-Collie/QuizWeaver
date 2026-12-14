"""Model Lab: the same context pack on two or three model routes, side by side.

A teacher picks a saved context pack (ADR 0004) and two or three routes from
the gateway (ADR 0002). The lab asks each route for the same quiz and scores
every answer with the evaluation harness's own deterministic checks
(ADR 0005): structure and answer keys, reading level, standard coverage,
Bloom's/DOK levels and grounding in the pack. It records cost and latency,
optionally runs the Critic, and writes plain-language notes on why the
outputs differ. The notes are built from the numbers only, never from a
model, so the same results always give the same notes.

Every request goes through ``get_provider(..., task="quiz_generation")``:
the privacy guard, the task's data-policy floor and the teacher's monthly
budget apply exactly as they do for an ordinary quiz. A route below the
floor is shown as refused, not hidden. Design notes:
``docs/adr/0010-model-lab.md``.

The module takes and returns plain data (dicts, dataclasses, ids) and holds
no Flask state, so the web page, the CLI and a later service layer can all
call it.
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from src.context_pack import PIECE_STANDARDS, ContextPack

logger = logging.getLogger(__name__)

# The lab writes the same quiz a teacher would generate, so it is held to the
# same policy floor as quiz generation (including any stricter district
# override), rather than to a task of its own that could drift looser.
LAB_TASK = "quiz_generation"
RESULT_SCHEMA = 1

MIN_ROUTES = 2
MAX_ROUTES = 3
MAX_QUESTIONS = 20
DEFAULT_TYPES = ("mc", "tf")
LETTERS = "ABC"

# Rough output size of one question, for the cost estimate shown before a run.
OUTPUT_TOKENS_PER_QUESTION = 150
CRITIC_OUTPUT_TOKENS_PER_QUESTION = 60
KEYWORDS_PER_STANDARD = 15

STATUS_OK = "ok"
STATUS_REFUSED = "refused"
STATUS_BUDGET = "budget_stopped"
STATUS_UNAVAILABLE = "unavailable"
STATUS_ERROR = "error"

STATUS_LABELS = {
    STATUS_OK: "Ran",
    STATUS_REFUSED: "Refused by data policy",
    STATUS_BUDGET: "Stopped by budget",
    STATUS_UNAVAILABLE: "Not set up",
    STATUS_ERROR: "Error",
}

# Words that appear in almost every standard and so prove nothing about coverage.
_STANDARD_BOILERPLATE = frozenset(
    ["stude", "under", "inves", "demon", "inclu", "knowl", "essen", "skill", "conce", "learn", "relat", "using"]
)


class ModelLabError(ValueError):
    """A comparison request could not be run. ``problems`` are teacher-facing sentences."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# --- Settings ----------------------------------------------------------------------


@dataclass
class LabSettings:
    """What to ask every route for. Plain data; round-trips through ``to_dict``."""

    num_questions: int = 5
    question_types: list[str] = field(default_factory=lambda: list(DEFAULT_TYPES))
    cognitive_framework: str | None = None
    cognitive_distribution: dict[str, int] | None = None
    difficulty: int = 3
    critic: bool = False

    def problems(self) -> list[str]:
        from src.cognitive_frameworks import validate_distribution
        from src.critic_validation import VALID_TYPES

        out = []
        if not 1 <= int(self.num_questions) <= MAX_QUESTIONS:
            out.append(f"Ask for between 1 and {MAX_QUESTIONS} questions.")
        if not self.question_types:
            out.append("Choose at least one question type.")
        unknown = [t for t in self.question_types if t not in VALID_TYPES]
        if unknown:
            out.append(f"Unknown question type: {', '.join(unknown)}.")
        if self.cognitive_framework not in (None, "blooms", "dok"):
            out.append("Cognitive framework must be Bloom's (blooms), Webb's DOK (dok), or none.")
        if not 1 <= int(self.difficulty) <= 5:
            out.append("Difficulty must be from 1 to 5.")
        if self.cognitive_distribution:
            if not self.cognitive_framework:
                out.append("A level distribution needs a cognitive framework.")
            else:
                ok, message = validate_distribution(
                    self.cognitive_framework, self.cognitive_distribution, int(self.num_questions)
                )
                if not ok:
                    out.append(message)
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LabSettings:
        dist = data.get("cognitive_distribution") or None
        return cls(
            num_questions=int(data.get("num_questions", 5)),
            question_types=[str(t) for t in data.get("question_types") or DEFAULT_TYPES],
            cognitive_framework=data.get("cognitive_framework") or None,
            cognitive_distribution={str(k): int(v) for k, v in dist.items()} if dist else None,
            difficulty=int(data.get("difficulty", 3)),
            critic=str(data.get("critic", False)).strip().lower() in ("1", "true", "yes", "on"),
        )


# --- Routes and estimates ----------------------------------------------------------


def lab_routes(config: dict | None, probe_cache: dict | None = None) -> list[dict[str, Any]]:
    """Every route the lab can offer: Mock first, then model_routes.yaml and ``llm.routes``.

    Each row says whether the task's policy floor allows it (and, if not, the
    gateway's own refusal message), whether its API key is present and, for a
    local Ollama route, whether the server answers and the model is pulled
    (``local_problem``). Refused routes are listed, not hidden, so teachers
    can see what the policy blocks. ``probe_cache`` lets callers that list
    routes more than once in a request ask each Ollama server only once.
    """
    from src.llm_provider import RoutePolicyError
    from src.model_gateway import (
        POLICY_DESCRIPTIONS,
        available_routes,
        legacy_route,
        local_model_problem,
        policy_allows,
        required_policy,
    )

    required = required_policy(LAB_TASK, config)
    mock = legacy_route({"llm": {"provider": "mock"}}, {})
    routes = [mock, *(r for r in available_routes(config).values() if r.name != mock.name)]
    rows = []
    cache = {} if probe_cache is None else probe_cache
    for route in routes:
        allowed = policy_allows(route.policy, required)
        needs_key = bool(route.api_key_env) and not route.resolved_api_key()
        # A refused route is never sent anything, so its server is not asked either.
        local_problem = local_model_problem(route, cache) if allowed else None
        rows.append(
            {
                "name": route.name,
                "label": route.label or route.name,
                "model": route.model,
                "policy": route.policy,
                "policy_description": POLICY_DESCRIPTIONS[route.policy],
                "free": route.is_free,
                "mock": route.is_mock,
                "allowed": allowed,
                "refusal": None if allowed else RoutePolicyError(route, LAB_TASK, required).user_message,
                "needs_key": needs_key,
                "key_env": route.api_key_env if needs_key else None,
                "local_problem": local_problem,
            }
        )
    return rows


def estimate(config: dict | None, pack: ContextPack, settings: LabSettings, route_row: dict[str, Any]) -> dict:
    """Estimated tokens and cost of one route's run, shown before anything is sent.

    Input is the generator prompt, the quality guidelines and the rendered
    pack (about four characters per token); output is a fixed allowance per
    question. Mock and local routes cost $0.
    """
    from src.agents import get_qa_guidelines, load_prompt
    from src.cost_tracking import estimate_cost, estimate_tokens

    base = estimate_tokens(load_prompt("generator_prompt.txt") + get_qa_guidelines() + pack.render())
    n = int(settings.num_questions)
    input_tokens = base
    output_tokens = n * OUTPUT_TOKENS_PER_QUESTION
    if settings.critic:
        input_tokens += base + output_tokens
        output_tokens += n * CRITIC_OUTPUT_TOKENS_PER_QUESTION
    cost = (
        0.0 if route_row["free"] else estimate_cost(route_row["model"].split("/", 1)[-1], input_tokens, output_tokens)
    )
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": round(cost, 6)}


def plan(
    config: dict | None,
    pack: ContextPack | None,
    settings: LabSettings,
    teacher_id: int | None = None,
    probe_cache: dict | None = None,
) -> dict[str, Any]:
    """Everything the teacher sees before running: routes, policy tags, estimates and budget."""
    from src.model_gateway import POLICY_DESCRIPTIONS, month_spend, monthly_cap, required_policy

    required = required_policy(LAB_TASK, config)
    rows = lab_routes(config, probe_cache)
    for row in rows:
        row["estimate"] = estimate(config, pack, settings, row) if pack is not None else None
    cap = monthly_cap(config, teacher_id)
    spent = month_spend(config, teacher_id) if cap > 0 else 0.0
    return {
        "task": LAB_TASK,
        "required_policy": required,
        "required_description": POLICY_DESCRIPTIONS[required],
        "routes": rows,
        "budget": {"cap": cap, "spent": round(spent, 4), "remaining": round(max(cap - spent, 0.0), 4) if cap else None},
    }


# --- What the harness should expect -----------------------------------------------


def standard_keywords(pack: ContextPack) -> tuple[dict[str, list[str]], list[str]]:
    """Coverage keywords for each standard, taken from the standard's own text in the pack.

    Returns ``(keywords_by_code, unchecked_codes)``. A standard is checked
    only when the pack holds its wording; a bare code (not in the standards
    database) or an excluded standards piece leaves it unchecked rather than
    counted as missed. Keywords are the standard's content words, cut to five
    letters by the harness's own rule, minus words every standard uses.
    """
    from src.evaluation.checks import content_word_stems

    piece = pack.piece(PIECE_STANDARDS)
    codes = list(pack.standard_codes)
    if not piece.is_sent:
        return {}, codes
    blocks = [b.strip() for b in piece.text.split("\n\n") if b.strip()]
    keywords: dict[str, list[str]] = {}
    unchecked: list[str] = []
    for code in codes:
        # The code must be followed by ":" or a space, so "SOL 7.1" never picks up "SOL 7.10".
        block = next((b for b in blocks if b.startswith(code) and b[len(code) : len(code) + 1] in (":", " ")), "")
        body = block[len(code) :]
        if "not in the standards database" in body.split("\n", 1)[0]:
            body = ""
        code_stems = set(content_word_stems(code))
        words = [w for w in content_word_stems(body) if w not in _STANDARD_BOILERPLATE and w not in code_stems]
        if words:
            keywords[code] = words[:KEYWORDS_PER_STANDARD]
        else:
            unchecked.append(code)
    return keywords, unchecked


def expectations(pack: ContextPack, settings: LabSettings, grade_level: str = "") -> dict[str, Any]:
    """Keyword arguments for ``score_quiz`` (everything except the questions)."""
    keywords, _ = standard_keywords(pack)
    return {
        "num_questions": int(settings.num_questions),
        "question_types": list(settings.question_types),
        "grade_band": grade_level or "",
        "standards": list(keywords),
        "coverage_keywords": keywords,
        "cognitive_framework": settings.cognitive_framework,
        "cognitive_distribution": settings.cognitive_distribution,
        # Grounding is measured against the pack: questions should be about
        # what this class has covered.
        "passage": pack.render(),
    }


def generation_context(pack: ContextPack, settings: LabSettings, grade_level: str = "") -> dict[str, Any]:
    """The generator context: the same shape quiz generation builds for a pack."""
    codes = list(pack.standard_codes) if pack.piece(PIECE_STANDARDS).is_sent else []
    return {
        "content_summary": "",
        "user_provided_content": False,
        "num_questions": int(settings.num_questions),
        "grade_level": grade_level or "7th Grade",
        "sol_standards": codes,
        "question_types": list(settings.question_types),
        "cognitive_framework": settings.cognitive_framework,
        "cognitive_distribution": settings.cognitive_distribution,
        "difficulty": int(settings.difficulty),
        "images": [],
        "image_ratio": 0.0,
        "retake_text": "",
        "context_pack": pack.to_dict(),
    }


# --- Running -----------------------------------------------------------------------


def check_request(
    config: dict | None, route_names: list[str], settings: LabSettings, probe_cache: dict | None = None
) -> list[str]:
    """Teacher-facing problems with a request; empty if it can run."""
    problems = settings.problems()
    known = {r["name"] for r in lab_routes(config, probe_cache)}
    if len(set(route_names)) != len(route_names):
        problems.append("Pick each route only once.")
    if not MIN_ROUTES <= len(route_names) <= MAX_ROUTES:
        problems.append(f"Pick {MIN_ROUTES} or {MAX_ROUTES} routes to compare.")
    unknown = [n for n in route_names if n not in known]
    if unknown:
        problems.append(f"Unknown route: {', '.join(unknown)}.")
    return problems


def run_comparison(
    config: dict,
    pack: ContextPack,
    route_names: list[str],
    settings: LabSettings,
    *,
    grade_level: str = "",
    teacher_id: int | None = None,
    progress=None,
    probe_cache: dict | None = None,
) -> dict[str, Any]:
    """Generate the same quiz on each route, score it, and explain the differences.

    Routes run one after another (never in parallel), so a local model has the
    GPU to itself. A refused, unavailable or over-budget route is recorded
    with its reason and the others still run.

    Returns a plain dict ready for ``save_comparison``. It holds the generated
    questions, metrics, cost, latency, the privacy guard's summary (categories
    and counts) and the notes, but never prompt text.

    Raises:
        ModelLabError: the request itself is invalid (routes, settings).
    """
    probe_cache = {} if probe_cache is None else probe_cache
    problems = check_request(config, route_names, settings, probe_cache)
    if problems:
        raise ModelLabError(problems)
    from src.model_gateway import required_policy

    say = progress or (lambda _line: None)
    rows = {r["name"]: r for r in lab_routes(config, probe_cache)}
    exp = expectations(pack, settings, grade_level)
    _, unchecked = standard_keywords(pack)
    results = []
    for letter, name in zip(LETTERS, route_names, strict=False):
        row = dict(rows[name], letter=letter, estimate=estimate(config, pack, settings, rows[name]))
        say(f"   Route {letter}: {row['label']} ({row['policy']})...")
        result = _run_route(config, pack, settings, row, exp, grade_level, teacher_id)
        say(
            f"   [{'OK' if result['status'] == STATUS_OK else 'FAIL'}] Route {letter}: {STATUS_LABELS[result['status']]}"
        )
        results.append(result)
    return {
        "schema": RESULT_SCHEMA,
        "task": LAB_TASK,
        "required_policy": required_policy(LAB_TASK, config),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pack": pack.summary(),
        "grade_level": grade_level,
        "settings": settings.to_dict(),
        "standards_checked": exp["standards"],
        "standards_unchecked": unchecked,
        "routes": results,
        "notes": explain_differences(results, settings, grade_band=grade_level),
    }


def _blank_result(row: dict[str, Any]) -> dict[str, Any]:
    keep = ("letter", "name", "label", "model", "policy", "policy_description", "free", "mock", "estimate")
    return {
        **{k: row.get(k) for k in keep},
        "status": STATUS_OK,
        "message": None,
        "questions": [],
        "metrics": {},
        "details": {},
        "cost_usd": 0.0,
        "cost_source": "free" if row.get("free") else "none",
        "latency_seconds": 0.0,
        "model_seconds": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "calls": 0,
        "critic": None,
        "privacy_redactions": {},
    }


def _run_route(config, pack, settings, row, exp, grade_level, teacher_id) -> dict[str, Any]:
    from src.agents import CriticAgent, GeneratorAgent, get_qa_guidelines
    from src.evaluation.checks import score_quiz
    from src.evaluation.runner import build_config, critic_stage
    from src.llm_provider import ProviderError, get_api_audit_log, get_provider
    from src.model_gateway import last_usage_id, usage_after
    from src.privacy_guard import get_redaction_log, summarize_redactions

    result = _blank_result(row)
    if not row["allowed"]:
        result.update(status=STATUS_REFUSED, message=row["refusal"])
        return result
    if row.get("local_problem"):
        result.update(status=STATUS_UNAVAILABLE, message=row["local_problem"])
        return result

    cfg = build_config(config, row["name"])
    try:
        provider = get_provider(cfg, web_mode=True, task=LAB_TASK, teacher_id=teacher_id)
    except ProviderError as exc:
        result.update(status=_status_for(exc), message=exc.user_message)
        return result
    except (ValueError, ImportError) as exc:
        # Missing API key or route setting: these messages are written for teachers.
        result.update(status=STATUS_UNAVAILABLE, message=str(exc))
        return result

    ledger_start = last_usage_id(cfg)
    audit_start = len(get_api_audit_log())
    redaction_start = len(get_redaction_log())
    saved_random = random.getstate()
    if provider.route.is_mock:
        # Mock answers are random; seed so a Mock comparison is repeatable.
        random.seed(f"model-lab:{row['name']}:{settings.num_questions}")
    t0 = time.perf_counter()
    questions: list[dict] = []
    try:
        questions = GeneratorAgent(cfg, provider=provider).generate(generation_context(pack, settings, grade_level))
        if settings.critic:
            result["critic"], _ = critic_stage(
                CriticAgent(cfg, provider=provider),
                questions,
                question_types=settings.question_types,
                passage=exp["passage"],
                guidelines=get_qa_guidelines(),
                cognitive_config={
                    "cognitive_framework": settings.cognitive_framework,
                    "cognitive_distribution": settings.cognitive_distribution,
                    "difficulty": settings.difficulty,
                },
            )
    except ProviderError as exc:
        result.update(status=_status_for(exc), message=exc.user_message)
    except Exception:
        logger.exception("Model Lab: route %s failed", row["name"])
        result.update(status=STATUS_ERROR, message="The model's reply could not be turned into questions.")
    finally:
        random.setstate(saved_random)
    result["latency_seconds"] = round(time.perf_counter() - t0, 2)

    calls = get_api_audit_log()[audit_start:]
    result["model_seconds"] = round(sum(c.get("duration_ms", 0) for c in calls) / 1000, 2)
    result["input_tokens"] = sum(c.get("input_tokens", 0) for c in calls)
    result["output_tokens"] = sum(c.get("output_tokens", 0) for c in calls)
    result["calls"] = len(calls)
    result["privacy_redactions"] = summarize_redactions(get_redaction_log()[redaction_start:])
    _fill_cost(result, cfg, ledger_start, teacher_id, usage_after)

    if result["status"] == STATUS_OK:
        score = score_quiz(questions, **exp)
        result["questions"] = questions
        result["metrics"] = score.metrics
        result["details"] = score.details
    return result


def _status_for(exc) -> str:
    code = getattr(exc, "error_code", "")
    if code == "route_policy":
        return STATUS_REFUSED
    if code == "budget":
        return STATUS_BUDGET
    return STATUS_ERROR


def _fill_cost(result, cfg, ledger_start, teacher_id, usage_after) -> None:
    """Cost from the gateway's usage ledger when there is one, else an estimate from tokens."""
    from src.cost_tracking import estimate_cost

    if result["free"]:
        result["cost_usd"], result["cost_source"] = 0.0, "free"
        return
    used = usage_after(cfg, ledger_start, result["name"], LAB_TASK, teacher_id) if ledger_start is not None else None
    if used is not None:
        result["cost_usd"], result["cost_source"] = round(used["cost_usd"], 6), "ledger"
        # The ledger is filtered by route, task and teacher, so prefer its token counts
        # to the process-wide audit log.
        result["input_tokens"], result["output_tokens"] = used["input_tokens"], used["output_tokens"]
        return
    if result["calls"]:
        cost = estimate_cost(result["model"].split("/", 1)[-1], result["input_tokens"], result["output_tokens"])
        result["cost_usd"], result["cost_source"] = round(cost, 6), "estimate"


# --- Notes -------------------------------------------------------------------------


def _name(r: dict[str, Any]) -> str:
    return f"Route {r['letter']} ({r['label']})"


def _count(r: dict[str, Any]) -> int:
    return int((r.get("details") or {}).get("question_count", 0))


def _short(rate: float, total: int) -> int:
    """How many of *total* questions a rate below 1.0 leaves out."""
    return total - round(rate * total)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _framework_label(framework: str | None) -> str:
    return {"blooms": "Bloom's", "dok": "DOK"}.get(framework or "", "cognitive")


def _mean_level(levels: dict[str, int]) -> float | None:
    total = sum(levels.values())
    if not total:
        return None
    return sum(int(k) * v for k, v in levels.items()) / total


def explain_differences(routes: list[dict[str, Any]], settings: LabSettings | dict, grade_band: str = "") -> list[str]:
    """Plain-language notes on why the routes' outputs differ, built only from the metrics.

    Deterministic: the same results always give the same notes, in the same
    order. Thresholds are fixed (reading level differs by 1+ grade, a mix
    match differs by 20+ points, one route takes at least twice as long).
    """
    from src.evaluation.checks import READING_LEVEL_ALLOWANCE, grade_band_top

    s = settings if isinstance(settings, LabSettings) else LabSettings.from_dict(settings)
    notes: list[str] = []
    ran = [r for r in routes if r.get("status") == STATUS_OK]

    for r in routes:
        status = r.get("status")
        if status == STATUS_REFUSED:
            notes.append(
                f"{_name(r)} was not run. Its data policy is {r['policy']}, which is below what this kind of request "
                "allows, so the gateway refused it before anything was sent."
            )
        elif status == STATUS_BUDGET:
            notes.append(f"{_name(r)} was stopped by your monthly budget before its request was sent.")
        elif status in (STATUS_UNAVAILABLE, STATUS_ERROR):
            notes.append(f"{_name(r)} did not produce a quiz: {r.get('message') or 'unknown error'}")

    produced = [r for r in ran if _count(r) > 0]
    if not produced:
        notes.append("No route produced a quiz, so there is nothing to compare.")
    elif len(produced) == 1:
        notes.append("Only one route produced a quiz, so there is nothing to compare side by side.")

    for r in ran:
        k = _count(r)
        m = r.get("metrics") or {}
        if k == 0:
            notes.append(f"{_name(r)} returned no usable questions.")
            continue
        if k != s.num_questions:
            notes.append(f"{_name(r)} wrote {_plural(k, 'question')}; you asked for {s.num_questions}.")
        bad_keys = _short(m.get("answer_key_valid_rate", 0.0), k)
        if bad_keys:
            notes.append(
                f"{_name(r)}: {bad_keys} of {k} questions have a structure or answer-key problem "
                "(missing, out of range or ambiguous). Check those first."
            )
        off_type = _short(m.get("type_compliance_rate", 0.0), k)
        if off_type:
            notes.append(f"{_name(r)} used question types you did not ask for in {off_type} of {k} questions.")
        dupes = len((r.get("details") or {}).get("duplicate_pairs") or [])
        if dupes:
            notes.append(f"{_name(r)} repeated itself: {_plural(dupes, 'question')} nearly duplicate an earlier one.")

    # Reading level: compare the hardest and easiest wording.
    graded = [r for r in ran if (r.get("details") or {}).get("reading_grade") is not None]
    if len(graded) >= 2:
        hi = max(graded, key=lambda r: r["details"]["reading_grade"])
        lo = min(graded, key=lambda r: r["details"]["reading_grade"])
        diff = hi["details"]["reading_grade"] - lo["details"]["reading_grade"]
        if diff >= 1.0:
            grades = round(diff)
            notes.append(
                f"{_name(hi)}'s questions read about {_plural(grades, 'grade')} higher than {_name(lo)}'s "
                f"(Flesch-Kincaid grade {hi['details']['reading_grade']:.1f} vs {lo['details']['reading_grade']:.1f}). "
                "Reading formulas are rough on short questions, so read a few aloud."
            )
    top = grade_band_top(grade_band) if grade_band else None
    for r in graded:
        if top is not None and (r.get("metrics") or {}).get("reading_level_ok") == 0.0:
            notes.append(
                f"{_name(r)}'s wording reads at grade {r['details']['reading_grade']:.1f}, above this class "
                f"(grade {top}, with {READING_LEVEL_ALLOWANCE:.0f} grades of leeway)."
            )

    # Standards: which ones each route's wording touches.
    for r in ran:
        covered = (r.get("details") or {}).get("standards_covered") or {}
        missed = [code for code, ok in covered.items() if not ok]
        if covered and _count(r) and missed:
            notes.append(
                f"{_name(r)}'s questions never use the key words of {', '.join(missed)}, "
                "so they may not address that standard."
            )

    # Cognitive levels.
    if s.cognitive_framework:
        label = _framework_label(s.cognitive_framework)
        for r in ran:
            k = _count(r)
            untagged = _short((r.get("metrics") or {}).get("cognitive_tag_rate", 0.0), k) if k else 0
            if untagged:
                notes.append(f"{_name(r)} did not label the {label} level of {untagged} of {k} questions.")
        levelled = [(r, _mean_level((r.get("details") or {}).get("cognitive_levels") or {})) for r in ran]
        levelled = [(r, v) for r, v in levelled if v is not None]
        if len(levelled) >= 2:
            hi_r, hi_v = max(levelled, key=lambda x: x[1])
            lo_r, lo_v = min(levelled, key=lambda x: x[1])
            if hi_v - lo_v >= 1.0:
                notes.append(
                    f"{_name(hi_r)} aimed at higher {label} levels than {_name(lo_r)} "
                    f"(average level {hi_v:.1f} vs {lo_v:.1f}), as the models labeled them."
                )
        if s.cognitive_distribution and len(ran) >= 2:
            hi_r = max(ran, key=lambda r: (r.get("metrics") or {}).get("cognitive_distribution_match", 0.0))
            lo_r = min(ran, key=lambda r: (r.get("metrics") or {}).get("cognitive_distribution_match", 0.0))
            a = hi_r["metrics"].get("cognitive_distribution_match", 0.0)
            b = lo_r["metrics"].get("cognitive_distribution_match", 0.0)
            if a - b >= 0.2:
                notes.append(f"{_name(hi_r)} matched the {label} mix you asked for more closely ({a:.0%} vs {b:.0%}).")

    # Grounding in the pack.
    for r in ran:
        k = _count(r)
        loose = _short((r.get("metrics") or {}).get("grounding_rate", 0.0), k) if k else 0
        if loose:
            notes.append(
                f"{loose} of {_name(r)}'s {k} questions share almost no vocabulary with your context pack; "
                "they may go beyond what this class has covered."
            )

    # Critic.
    judged = [
        r
        for r in ran
        if isinstance(r.get("critic"), dict) and r["critic"].get("status") not in (None, "ERROR", "SKIPPED")
    ]
    if len(judged) >= 2:
        hi = max(judged, key=lambda r: r["critic"].get("question_pass_rate", 0.0))
        lo = min(judged, key=lambda r: r["critic"].get("question_pass_rate", 0.0))
        a, b = hi["critic"].get("question_pass_rate", 0.0), lo["critic"].get("question_pass_rate", 0.0)
        if a - b >= 0.2:
            notes.append(
                f"The reviewing model passed more of {_name(hi)}'s questions ({a:.0%}) than {_name(lo)}'s ({b:.0%}). "
                "The critic is itself a language model, so treat this as a second opinion, not a verdict."
            )

    # Cost and time.
    if ran and any(not r.get("free") for r in ran):
        parts = []
        for r in ran:
            if r.get("free"):
                parts.append(f"{_name(r)} $0 (runs on this computer or is Mock)")
            else:
                how = {"ledger": "recorded by the gateway", "estimate": "estimated"}.get(r.get("cost_source"), "")
                parts.append(f"{_name(r)} ${r.get('cost_usd', 0.0):.4f}" + (f" ({how})" if how else ""))
        notes.append("Cost: " + "; ".join(parts) + ".")
    timed = [r for r in ran if r.get("latency_seconds")]
    if len(timed) >= 2:
        slow = max(timed, key=lambda r: r["latency_seconds"])
        fast = min(timed, key=lambda r: r["latency_seconds"])
        if (
            slow["latency_seconds"] >= 2 * fast["latency_seconds"]
            and slow["latency_seconds"] - fast["latency_seconds"] >= 2
        ):
            notes.append(
                f"{_name(slow)} took {slow['latency_seconds']:.1f} s, about "
                f"{slow['latency_seconds'] / fast['latency_seconds']:.0f} times as long as {_name(fast)} "
                f"({fast['latency_seconds']:.1f} s). Local models depend on this computer's hardware; "
                "cloud models on the network and the provider's load."
            )

    if any(r.get("mock") for r in routes):
        notes.append(
            "Mock returns canned sample questions, not a real model's work. Use it to learn the Model Lab, "
            "not to judge models."
        )
    notes.append(
        "Each route ran once. Language models vary from run to run, so run the comparison again "
        "before deciding one route is better."
    )
    notes.append(
        "These are rule-based checks, not a judgment of quality: a quiz can pass every check and still "
        "contain a wrong fact. Read every question before students see it."
    )
    return notes


# --- Storage -----------------------------------------------------------------------


def save_comparison(
    session: Session, class_id: int, result: dict[str, Any], *, pack_id: int | None, user_id: int | None
) -> int:
    """Store a comparison for a class and return its id.

    The stored record is the result of ``run_comparison``: questions, metrics,
    notes and the pack's summary (labels and token counts), never prompt text.
    """
    from src.database import Class, ContextPackRecord, ModelLabComparison

    if session.query(Class).filter_by(id=class_id).first() is None:
        raise ModelLabError(["Class not found."])
    if (
        pack_id is not None
        and session.query(ContextPackRecord).filter_by(id=pack_id, class_id=class_id).first() is None
    ):
        raise ModelLabError(["Context pack not found for this class."])
    record = ModelLabComparison(
        class_id=class_id,
        user_id=user_id,
        context_pack_id=pack_id,
        pack_name=str((result.get("pack") or {}).get("name") or "")[:200],
        data=json.dumps(result),
    )
    session.add(record)
    session.commit()
    return record.id


def _record_dict(record) -> dict[str, Any]:
    data = json.loads(record.data or "{}")
    data["id"] = record.id
    data["class_id"] = record.class_id
    data["context_pack_id"] = record.context_pack_id
    data["pack_name"] = record.pack_name
    data["saved_at"] = record.created_at.isoformat(timespec="seconds") if record.created_at else None
    return data


def list_comparisons(session: Session, class_id: int) -> list[dict[str, Any]]:
    """Saved comparisons for one class, newest first, as short summaries."""
    from src.database import ModelLabComparison

    records = (
        session.query(ModelLabComparison)
        .filter_by(class_id=class_id)
        .order_by(ModelLabComparison.created_at.desc(), ModelLabComparison.id.desc())
        .all()
    )
    out = []
    for record in records:
        data = _record_dict(record)
        out.append(
            {
                "id": data["id"],
                "pack_name": data["pack_name"],
                "saved_at": data["saved_at"],
                "routes": [
                    {"letter": r.get("letter"), "label": r.get("label"), "status": r.get("status")}
                    for r in data.get("routes") or []
                ],
            }
        )
    return out


def get_comparison(session: Session, comparison_id: int, class_id: int) -> dict[str, Any] | None:
    """A saved comparison, only if it belongs to *class_id* (classes never share comparisons)."""
    from src.database import ModelLabComparison

    record = session.query(ModelLabComparison).filter_by(id=comparison_id, class_id=class_id).first()
    return _record_dict(record) if record else None


def delete_comparison(session: Session, comparison_id: int, class_id: int) -> bool:
    from src.database import ModelLabComparison

    record = session.query(ModelLabComparison).filter_by(id=comparison_id, class_id=class_id).first()
    if record is None:
        return False
    session.delete(record)
    session.commit()
    return True
