"""Run an eval set against one model route.

Stage 1 (always): the Generator agent writes a quiz for each case, once, and
the deterministic checks in ``checks.py`` score it.

Stage 2 (optional, ``critic=True``): the existing Critic agent reviews the
structurally valid questions. Its verdict is recorded next to the
deterministic score and can only lower a case's final result: a case that
failed a deterministic check never passes because the critic liked it.

Every model call goes through ``get_provider(config, task="evaluation")``, so
the privacy guard, the route's data policy and the teacher's budget cap all
apply exactly as they do for teachers.
"""

from __future__ import annotations

import copy
import hashlib
import random
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.evaluation.checks import DETERMINISTIC_METRICS, score_quiz
from src.evaluation.sets import REPO_ROOT, EvalCase, EvalSet

EVAL_TASK = "evaluation"
RESULT_SCHEMA = 1
PROMPTS_DIR = REPO_ROOT / "prompts"
# Stop a run early when the route keeps failing (server down, bad key):
# retrying every remaining case would only repeat the same error.
MAX_CONSECUTIVE_ERRORS = 2


def prompt_version(prompts_dir: Path | None = None) -> dict[str, Any]:
    """Hash of every prompt file the generator and critic read.

    Line endings are normalised so a Windows checkout and CI agree.
    """
    prompts_dir = prompts_dir or PROMPTS_DIR
    files = {}
    paths = sorted(prompts_dir.glob("*.txt"))
    guidelines = prompts_dir.parent / "qa_guidelines.txt"
    if guidelines.exists():
        paths.append(guidelines)
    for path in paths:
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        key = path.relative_to(prompts_dir.parent).as_posix()
        files[key] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    combined = hashlib.sha256("".join(f"{k}:{v};" for k, v in sorted(files.items())).encode()).hexdigest()[:12]
    return {"hash": combined, "files": files}


def build_config(
    base_config: dict | None,
    route: str,
    model: str | None = None,
    settings: dict[str, Any] | None = None,
) -> dict:
    """A copy of *base_config* that sends every request to *route*.

    ``route="mock"`` selects the free Mock provider. Any other name must be a
    route from model_routes.yaml or ``llm.routes``. *model* and *settings*
    (temperature, seed, ...) override that route for this run only; the
    route's data-policy tag is kept, and Route validation still refuses a
    cloud model tagged local.
    """
    from src.model_gateway import ALLOWED_ROUTE_SETTINGS, available_routes

    unknown = set(settings or {}) - ALLOWED_ROUTE_SETTINGS
    if unknown:
        raise ValueError(
            f"Settings not allowed for a route: {', '.join(sorted(unknown))}. "
            f"Allowed: {', '.join(sorted(ALLOWED_ROUTE_SETTINGS))}."
        )
    cfg = copy.deepcopy(base_config or {})
    llm = dict(cfg.get("llm") or {})
    if route == "mock":
        if model or settings:
            raise ValueError("--model and route settings do not apply to the mock route.")
        llm.pop("route", None)
        llm["provider"] = "mock"
        cfg["llm"] = llm
        return cfg
    routes = available_routes(cfg)
    if route not in routes:
        raise ValueError(f"Unknown model route '{route}'. Known routes: mock, {', '.join(sorted(routes))}.")
    llm["route"] = route
    if model or settings:
        base = routes[route]
        data = {
            **base.extra,
            **(settings or {}),
            "model": model or base.model,
            "policy": base.policy,
            "label": base.label,
            **({"api_base": base.api_base} if base.api_base else {}),
            **({"api_key_env": base.api_key_env} if base.api_key_env else {}),
        }
        llm["routes"] = {**(llm.get("routes") or {}), route: data}
    cfg["llm"] = llm
    return cfg


def _git_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10
        )
        return out.stdout.strip() or None
    except Exception:
        return None


def case_context(case: EvalCase, eval_set: EvalSet) -> dict[str, Any]:
    """The generation context a teacher's request would produce for this case."""
    standards = []
    for code in case.standards:
        desc = (eval_set.standards.get(code) or {}).get("description", "")
        standards.append(f"{code}: {desc}" if desc else code)
    return {
        "content_summary": case.passage,
        "user_provided_content": True,
        "num_questions": case.num_questions,
        "grade_level": case.grade_level,
        "sol_standards": standards,
        "question_types": list(case.question_types or []),
        "cognitive_framework": case.cognitive_framework,
        "cognitive_distribution": {str(k): v for k, v in (case.cognitive_distribution or {}).items()} or None,
        "difficulty": case.difficulty,
        "images": [],
        "image_ratio": 0.0,
        "retake_text": "",
    }


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def aggregate(case_results: list[dict[str, Any]]) -> dict[str, float]:
    """Mean of each metric over all cases (failed cases count as zeros)."""
    out = {m: _mean([c["metrics"].get(m, 0.0) for c in case_results]) for m in DETERMINISTIC_METRICS}
    if any("critic" in c for c in case_results):
        out["critic_question_pass_rate"] = _mean(
            [(c.get("critic") or {}).get("question_pass_rate", 0.0) for c in case_results]
        )
        out["final_pass"] = _mean([c.get("final_pass", 0.0) for c in case_results])
    return out


def _route_record(provider) -> dict[str, Any]:
    route = provider.route
    return {
        "name": route.name,
        "model": route.model,
        "policy": route.policy,
        "api_base": route.api_base,
        "settings": {k: v for k, v in route.extra.items() if v is not None},
        "timeout_seconds": getattr(provider, "timeout", None),
        "num_retries": getattr(provider, "num_retries", None),
    }


def run_eval(
    config: dict,
    eval_set: EvalSet,
    *,
    route: str = "mock",
    model: str | None = None,
    settings: dict[str, Any] | None = None,
    critic: bool = False,
    limit: int | None = None,
    case_ids: list[str] | None = None,
    web_mode: bool = False,
    progress: Callable[[str], None] | None = print,
) -> dict[str, Any]:
    """Run *eval_set* on *route* and return a result record (not yet saved).

    Args:
        config: Application config (paths, budgets, routes).
        eval_set: A loaded EvalSet.
        route: "mock" or a route name.
        model: Optional model override for the route (e.g. another Ollama model).
        settings: Optional route settings for this run (temperature, seed, max_tokens).
        critic: Also run the Critic agent as a second, separate stage.
        limit: Only run the first N cases.
        case_ids: Only run these cases.
        web_mode: Skip the interactive "spend real money?" prompt.
        progress: Called with one line per case; None for silence.
    """
    from src.agents import CriticAgent, GeneratorAgent, get_qa_guidelines
    from src.llm_provider import get_provider

    say = progress or (lambda _line: None)
    cfg = build_config(config, route, model=model, settings=settings)
    provider = get_provider(cfg, web_mode=web_mode, task=EVAL_TASK)
    is_mock = provider.route.is_mock
    generator = GeneratorAgent(cfg, provider=provider)
    critic_agent = CriticAgent(cfg, provider=provider) if critic else None
    guidelines = get_qa_guidelines() if critic else ""

    cases = eval_set.cases
    if case_ids:
        wanted = set(case_ids)
        unknown = wanted - {c.id for c in cases}
        if unknown:
            raise ValueError(f"Unknown case id(s) in {eval_set.label}: {', '.join(sorted(unknown))}.")
        cases = [c for c in cases if c.id in wanted]
    if limit is not None:
        if limit < 1:
            raise ValueError("--limit must be at least 1.")
        cases = cases[:limit]

    started = datetime.now(timezone.utc)
    t0 = time.time()
    results: list[dict[str, Any]] = []
    saved_random_state = random.getstate()
    try:
        aborted = _run_cases(
            cases,
            eval_set,
            generator,
            critic_agent,
            guidelines,
            is_mock,
            results,
            say,
        )
    finally:
        random.setstate(saved_random_state)

    finished = datetime.now(timezone.utc)
    return {
        "schema": RESULT_SCHEMA,
        "set": {
            "name": eval_set.name,
            "version": eval_set.version,
            "hash": eval_set.content_hash,
            "cases_total": len(eval_set.cases),
            "cases_run": len(results),
        },
        "route": _route_record(provider),
        "task": EVAL_TASK,
        "prompt_version": prompt_version(),
        "critic_stage": bool(critic),
        "code_commit": _git_commit(),
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "runtime_seconds": round(time.time() - t0, 1),
        "aborted": aborted,
        "metrics": aggregate(results),
        "cases": results,
    }


def critic_stage(
    critic_agent,
    questions: list[dict],
    *,
    question_types: list[str] | None,
    passage: str,
    guidelines: str,
    cognitive_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Run the Critic agent on the structurally valid questions.

    Returns ``(record, approved)``. ``record`` holds the verdict status, the
    share of valid questions the critic passed, and its feedback; ``approved``
    is True only for an APPROVED verdict. Questions that fail pre-validation
    are never shown to the critic. Shared by the eval runner and the Model Lab.
    """
    from src.critic_validation import pre_validate_questions
    from src.llm_provider import ProviderError

    valid = [
        questions[r["index"]]
        for r in pre_validate_questions(questions, {"allowed_types": question_types})
        if r["passed"]
    ]
    if not valid:
        return {"status": "SKIPPED", "question_pass_rate": 0.0, "reason": "no valid questions"}, False
    try:
        verdict = critic_agent.critique(valid, guidelines, passage, cognitive_config=cognitive_config or {})
    except Exception as exc:
        message = exc.user_message if isinstance(exc, ProviderError) else f"{type(exc).__name__}: {exc}"
        return {"status": "ERROR", "question_pass_rate": 0.0, "error": message}, False
    passed = len({i for i in verdict.get("passed_indices", []) if isinstance(i, int) and 0 <= i < len(valid)})
    record = {
        "status": verdict.get("status"),
        "question_pass_rate": round(passed / len(valid), 4),
        "failed_indices": verdict.get("failed_indices", []),
        "feedback": verdict.get("feedback"),
    }
    return record, verdict.get("status") == "APPROVED"


def _run_cases(cases, eval_set, generator, critic_agent, guidelines, is_mock, results, say) -> str | None:
    """Generate and score each case, appending to *results*. Returns an abort reason or None."""
    from src.llm_provider import ProviderError, get_api_audit_log
    from src.privacy_guard import get_redaction_log, summarize_redactions

    consecutive_errors = 0
    for n, case in enumerate(cases, 1):
        if is_mock:
            # Mock answers are random; seed per case so a Mock run is repeatable.
            random.seed(f"{eval_set.label}:{case.id}")
        audit_start = len(get_api_audit_log())
        redaction_start = len(get_redaction_log())
        case_t0 = time.time()
        error = None
        questions: list[dict] = []
        try:
            questions = generator.generate(case_context(case, eval_set))
            consecutive_errors = 0
        except ProviderError as exc:
            error = exc.user_message
            consecutive_errors += 1
        except Exception as exc:  # unexpected failure: record it and move on to the next case
            error = f"{type(exc).__name__}: {exc}"
            consecutive_errors += 1

        score = score_quiz(
            questions,
            num_questions=case.num_questions,
            question_types=case.question_types,
            grade_band=case.grade_band,
            standards=case.standards,
            coverage_keywords=case.coverage_keywords,
            cognitive_framework=case.cognitive_framework,
            cognitive_distribution=case.cognitive_distribution,
            passage=case.passage,
        )

        record: dict[str, Any] = {
            "id": case.id,
            "metrics": score.metrics,
            "deterministic_pass": score.passed,
            "failed_checks": score.failed_checks,
            "details": score.details,
            "error": error,
        }

        if critic_agent is not None:
            record["critic"], approved = critic_stage(
                critic_agent,
                questions,
                question_types=case.question_types,
                passage=case.passage,
                guidelines=guidelines,
                cognitive_config={
                    "cognitive_framework": case.cognitive_framework,
                    "cognitive_distribution": case.cognitive_distribution,
                    "difficulty": case.difficulty,
                },
            )
            # The critic can only take a pass away, never grant one.
            record["final_pass"] = 1.0 if score.passed and approved else 0.0

        calls = get_api_audit_log()[audit_start:]
        record["usage"] = {
            "calls": len(calls),
            "input_tokens": sum(c.get("input_tokens", 0) for c in calls),
            "output_tokens": sum(c.get("output_tokens", 0) for c in calls),
        }
        record["seconds"] = round(time.time() - case_t0, 2)
        record["privacy_redactions"] = summarize_redactions(get_redaction_log()[redaction_start:])
        record["questions"] = questions
        if not questions and calls:
            record["reply_preview"] = calls[0].get("response_preview", "")
        results.append(record)

        status = "PASS" if score.passed else "FAIL"
        why = f" ({', '.join(score.failed_checks)})" if not score.passed else ""
        say(f"   [{status}] {n}/{len(cases)} {case.id}{why}{' - ' + error if error else ''}")

        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS and n < len(cases):
            aborted = f"Stopped after {consecutive_errors} errors in a row: {error}"
            say(f"   [FAIL] {aborted}")
            return aborted
    return None
