"""Evaluation harness CLI: ``python main.py eval run|compare|baseline|list``.

See docs/EVALUATION.md and docs/adr/0005-evaluation-harness.md.
"""

from __future__ import annotations

from pathlib import Path

from src.evaluation import results as store
from src.evaluation.checks import DETERMINISTIC_METRICS
from src.evaluation.runner import run_eval
from src.evaluation.sets import REPO_ROOT, EvalSetError, list_sets, load_set


def register_eval_commands(subparsers):
    """Register the ``eval`` command and its subcommands."""
    p = subparsers.add_parser("eval", help="Evaluate generated quizzes against versioned eval sets.")
    sub = p.add_subparsers(dest="eval_command", required=True)

    run = sub.add_parser("run", help="Run an eval set on one model route and store the result.")
    run.add_argument("--set", dest="set_name", required=True, help="Eval set name (see `eval list`).")
    run.add_argument("--version", type=int, help="Set version (default: latest).")
    run.add_argument("--route", default="mock", help="mock, or a route from model_routes.yaml / llm.routes.")
    run.add_argument("--model", help="Use another model on this route for this run (e.g. ollama_chat/qwen3:8b).")
    run.add_argument("--temperature", type=float, help="Sampling temperature for this run.")
    run.add_argument("--seed", type=int, help="Sampling seed for this run, if the model supports one.")
    run.add_argument("--max-tokens", type=int, help="Output token limit for this run.")
    run.add_argument(
        "--timeout", type=float, help="Seconds to wait for each model reply (default: llm.timeout_seconds)."
    )
    run.add_argument("--retries", type=int, help="Retries per failed call (default: llm.num_retries).")
    run.add_argument("--critic", action="store_true", help="Also run the Critic agent as a second stage.")
    run.add_argument("--limit", type=int, help="Only run the first N cases.")
    run.add_argument("--case", action="append", dest="cases", help="Only run this case id (repeatable).")
    run.add_argument("--out", help="Write the result here instead of evals/results/...")
    run.add_argument("--no-save", action="store_true", help="Print the summary only.")
    run.add_argument("--gate", action="store_true", help="Fail (exit 1) if a metric regressed against the baseline.")

    cmp_ = sub.add_parser("compare", help="Compare two result files, or a result against its baseline.")
    cmp_.add_argument("before", help="Result file (or baseline file).")
    cmp_.add_argument("after", nargs="?", help="Second result file. Omit to compare `before` with its baseline.")

    base = sub.add_parser("baseline", help="Make a result file the baseline for its set and route.")
    base.add_argument("result", help="Result file to promote.")
    base.add_argument("--tolerance", type=float, default=store.DEFAULT_TOLERANCE, help="Allowed drop per metric.")

    gate = sub.add_parser("gate", help="Run every set that has a baseline on one route; fail on any regression.")
    gate.add_argument("--route", default="mock", help="Route whose baselines to check (default: mock).")

    sub.add_parser("list", help="List eval sets and stored results.")


def _fmt(value) -> str:
    return "-" if value is None else f"{value:.3f}"


def _print_metrics(metrics: dict) -> None:
    for m in DETERMINISTIC_METRICS:
        print(f"   {m:<30} {_fmt(metrics.get(m))}")
    for m in ("critic_question_pass_rate", "final_pass"):
        if m in metrics:
            print(f"   {m:<30} {_fmt(metrics[m])}  (critic stage)")


def _print_gate(outcome: dict) -> None:
    for note in outcome["notes"]:
        print(f"   [NOTE] {note}")
    for problem in outcome["problems"]:
        print(f"   [FAIL] {problem}")
    for r in outcome["regressions"]:
        print(f"   [FAIL] {r['metric']}: {r['baseline']:.3f} -> {r['current']:.3f} (drop {r['drop']:.3f})")
    print("[PASS] No regressions against the baseline." if outcome["passed"] else "[FAIL] Regression gate failed.")


def _rel(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def handle_eval(config, args) -> int:
    """Dispatch ``eval`` subcommands. Returns a process exit code."""
    try:
        return {
            "run": _handle_run,
            "compare": _handle_compare,
            "baseline": _handle_baseline,
            "gate": _handle_gate,
            "list": _handle_list,
        }[args.eval_command](config, args)
    except (EvalSetError, ValueError, FileNotFoundError) as exc:
        print(f"[FAIL] {exc}")
        return 2


def _handle_run(config, args) -> int:
    from src.llm_provider import ProviderError

    eval_set = load_set(args.set_name, args.version)
    settings = {
        k: v
        for k, v in {"temperature": args.temperature, "seed": args.seed, "max_tokens": args.max_tokens}.items()
        if v is not None
    }
    if args.timeout is not None or args.retries is not None:
        config = dict(config or {})
        llm = dict(config.get("llm") or {})
        if args.timeout is not None:
            llm["timeout_seconds"] = args.timeout
        if args.retries is not None:
            llm["num_retries"] = args.retries
        config["llm"] = llm
    print(f"Eval {eval_set.label}: {len(eval_set.cases)} cases on route '{args.route}'")
    try:
        result = run_eval(
            config,
            eval_set,
            route=args.route,
            model=args.model,
            settings=settings or None,
            critic=args.critic,
            limit=args.limit,
            case_ids=args.cases,
        )
    except ProviderError as exc:
        print(f"[FAIL] {exc.user_message}")
        return 2

    print(f"\nRoute {result['route']['name']} ({result['route']['model']}, {result['route']['policy']})")
    print(f"Prompt version {result['prompt_version']['hash']}, {result['runtime_seconds']}s")
    _print_metrics(result["metrics"])

    if not args.no_save:
        path = store.save_result(result, path=Path(args.out) if args.out else None)
        print(f"[OK] Result saved to {_rel(path)}")

    if args.gate:
        baseline = store.load_baseline(eval_set.name, eval_set.version, result["route"]["name"])
        if baseline is None:
            print(f"[FAIL] No baseline for {eval_set.label} on route {result['route']['name']}.")
            return 1
        outcome = store.gate(result, baseline)
        _print_gate(outcome)
        return 0 if outcome["passed"] else 1
    return 0


def _handle_compare(config, args) -> int:
    before = _load_any(args.before)
    if args.after:
        after = _load_any(args.after)
        print(f"Before: {args.before}\nAfter:  {args.after}\n")
    else:
        if "set" not in before:
            print("[FAIL] To compare with a baseline, pass a result file, not the baseline itself.")
            return 2
        after = before
        before_baseline = store.load_baseline(after["set"]["name"], after["set"]["version"], after["route"]["name"])
        if before_baseline is None:
            print("[FAIL] No baseline for this result's set and route.")
            return 1
        before = {"metrics": before_baseline["metrics"]}
        print(f"Baseline vs {args.before}\n")
    print(f"   {'metric':<30} {'before':>8} {'after':>8} {'change':>8}")
    for row in store.compare_metrics(before["metrics"], after["metrics"]):
        delta = row["delta"]
        mark = "" if delta is None or abs(delta) < 1e-9 else ("  better" if delta > 0 else "  worse")
        change = "-" if delta is None else f"{delta:+.3f}"
        print(f"   {row['metric']:<30} {_fmt(row['before']):>8} {_fmt(row['after']):>8} {change:>8}{mark}")
    if not args.after:
        print()
        outcome = store.gate(after, before_baseline)
        _print_gate(outcome)
        return 0 if outcome["passed"] else 1
    return 0


def _load_any(path: str) -> dict:
    """A result file, or a baseline file shaped like one for comparison."""
    import json

    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if "set_hash" in data:  # baseline
        return {"metrics": data["metrics"]}
    return store.load_result(path)


def _handle_baseline(config, args) -> int:
    result = store.load_result(args.result)
    s = result["set"]
    if not s.get("cases_run") or s.get("cases_run") != s.get("cases_total") or result.get("aborted"):
        print("[FAIL] Only a complete run can become a baseline.")
        return 1
    if not (0 <= args.tolerance < 1):  # also rejects NaN
        print("[FAIL] --tolerance must be at least 0 and below 1.")
        return 2
    path = store.write_baseline(result, tolerance=args.tolerance, source=_rel(Path(args.result)))
    print(f"[OK] Baseline for {s['name']}@v{s['version']} on {result['route']['name']} written to {_rel(path)}")
    return 0


def _handle_gate(config, args) -> int:
    """Every baselined set on one route. New sets without a baseline fail too."""
    failed = False
    baselined = set(store.baselined_sets(args.route))
    for s in list_sets():
        if (s["name"], s["latest"]) not in baselined:
            print(f"[FAIL] {s['name']}@v{s['latest']} has no baseline for route {args.route}.")
            failed = True
    from src.llm_provider import ProviderError

    for name, version in sorted(baselined):
        eval_set = load_set(name, version)
        print(f"\n{eval_set.label} on {args.route}:")
        baseline = store.load_baseline(name, version, args.route)
        try:
            result = run_eval(config, eval_set, route=args.route, progress=None)
        except ProviderError as exc:
            print(f"   [FAIL] {exc.user_message}")
            failed = True
            continue
        if baseline is None:
            print("   [FAIL] The baseline file disappeared during the run.")
            failed = True
            continue
        outcome = store.gate(result, baseline)
        _print_gate(outcome)
        failed = failed or not outcome["passed"]
    if not baselined:
        print(f"[FAIL] No baselines for route {args.route}.")
        failed = True
    print("\n[FAIL] Eval gate failed." if failed else "\n[PASS] Eval gate passed for every set.")
    return 1 if failed else 0


def _handle_list(config, args) -> int:
    sets = list_sets()
    if not sets:
        print("No eval sets found in evals/sets/.")
        return 0
    for s in sets:
        latest = load_set(s["name"], s["latest"])
        versions = ", ".join(f"v{v}" for v in s["versions"])
        print(f"{s['name']} ({versions}): {len(latest.cases)} cases. {latest.title}")
        for path in store.list_results(s["name"]):
            print(f"   {_rel(path)}")
    return 0
