"""
Model Lab CLI commands (ADR 0010): model-lab plan | run | list | show | delete.

Mirrors the web Model Lab at /classes/<id>/model-lab.
"""

from src.classroom import get_class
from src.cli import get_db_session
from src.context_pack import get_pack
from src.critic_validation import VALID_TYPES
from src.model_lab import (
    DEFAULT_TYPES,
    STATUS_LABELS,
    STATUS_OK,
    LabSettings,
    ModelLabError,
    check_request,
    delete_comparison,
    get_comparison,
    list_comparisons,
    plan,
    run_comparison,
    save_comparison,
)


def register_model_lab_commands(subparsers):
    """Register the model-lab command and its subcommands."""
    p = subparsers.add_parser(
        "model-lab",
        help="Run the same context pack on 2-3 model routes and compare the quizzes side by side.",
    )
    sub = p.add_subparsers(dest="lab_command", required=True)

    def settings_args(s):
        s.add_argument("--count", type=int, default=5, help="Questions per route (1-20).")
        s.add_argument("--types", nargs="+", choices=sorted(VALID_TYPES), default=list(DEFAULT_TYPES))
        s.add_argument("--framework", choices=["blooms", "dok"], help="Cognitive framework to label levels with.")
        s.add_argument("--difficulty", type=int, default=3, help="Difficulty 1-5.")
        s.add_argument("--critic", action="store_true", help="Also run the Critic on each route (about 2x cost).")

    s = sub.add_parser("plan", help="List routes with their data policy, refusals and estimated cost.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--pack", dest="pack_id", type=int, required=True, help="Saved context pack ID.")
    settings_args(s)

    s = sub.add_parser("run", help="Run a comparison and save it for the class.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--pack", dest="pack_id", type=int, required=True, help="Saved context pack ID.")
    s.add_argument("--routes", nargs="+", required=True, help="2 or 3 route names (see 'model-lab plan').")
    s.add_argument("--yes", action="store_true", help="Run paid routes without asking.")
    settings_args(s)

    s = sub.add_parser("list", help="List saved comparisons for a class.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")

    s = sub.add_parser("show", help="Show a saved comparison.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--comparison", dest="comparison_id", type=int, required=True, help="Comparison ID.")

    s = sub.add_parser("delete", help="Delete a saved comparison.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--comparison", dest="comparison_id", type=int, required=True, help="Comparison ID.")


def _settings(args) -> LabSettings:
    return LabSettings(
        num_questions=args.count,
        question_types=list(args.types),
        cognitive_framework=args.framework,
        difficulty=args.difficulty,
        critic=args.critic,
    )


def _print_plan(lab_plan, only=None):
    print(f"Policy floor for this request: {lab_plan['required_policy']} ({lab_plan['required_description']})")
    budget = lab_plan["budget"]
    if budget["cap"]:
        print(f"Monthly budget: ${budget['spent']:.2f} of ${budget['cap']:.2f} spent.")
    for r in lab_plan["routes"]:
        if only and r["name"] not in only:
            continue
        est = r["estimate"] or {}
        cost = "$0 (free)" if r["free"] else f"~${est.get('cost_usd', 0):.4f}"
        if not r["allowed"]:
            state = "[REFUSED] " + r["refusal"]
        elif r["needs_key"]:
            state = f"[NOT SET UP] needs {r['key_env']} in .env"
        elif r["local_problem"]:
            state = "[NOT AVAILABLE] " + r["local_problem"]
        else:
            state = "[OK] available"
        print(f"   {r['name']}: {r['label']} ({r['model']}) | policy {r['policy']} | {cost}")
        print(f"      {state}")


def _fmt(v):
    return "-" if v is None else f"{v * 100:.0f}%"


def _print_comparison(c):
    print(
        f"Comparison {c.get('id', '')}: pack '{c.get('pack_name') or c['pack']['name']}', {c['settings']['num_questions']} questions"
    )
    for r in c["routes"]:
        print(f"\nRoute {r['letter']}: {r['label']} ({r['model']}, policy {r['policy']})")
        print(
            f"   Status: {STATUS_LABELS.get(r['status'], r['status'])}" + (f" - {r['message']}" if r["message"] else "")
        )
        if r["status"] != STATUS_OK:
            continue
        m, d = r["metrics"], r["details"]
        print(f"   Cost: ${r['cost_usd']:.4f} ({r['cost_source']}) | Time: {r['latency_seconds']:.1f} s")
        grade = d.get("reading_grade")
        print(
            f"   Questions: {d.get('question_count', 0)} | answer keys {_fmt(m.get('answer_key_valid_rate'))} | "
            f"types {_fmt(m.get('type_compliance_rate'))} | reading grade {'-' if grade is None else f'{grade:.1f}'} | "
            f"standards {_fmt(m.get('standard_coverage'))} | grounded {_fmt(m.get('grounding_rate'))}"
        )
        if r.get("critic"):
            print(f"   Critic: {r['critic'].get('status')} {_fmt(r['critic'].get('question_pass_rate'))}")
        for i, q in enumerate(r["questions"], 1):
            print(f"   {i}. {q.get('text', '(no text)')} [{q.get('type', '?')}]")
    print("\nWhy the outputs differ:")
    for note in c["notes"]:
        print(f"   - {note}")


def handle_model_lab(config, args):
    """Dispatch model-lab subcommands."""
    engine, session = get_db_session(config)
    try:
        class_obj = get_class(session, args.class_id)
        if not class_obj:
            print(f"Error: Class with ID {args.class_id} not found.")
            return
        command = args.lab_command
        if command in ("plan", "run"):
            pack = get_pack(session, args.pack_id, args.class_id)
            if pack is None:
                print(f"Error: Context pack {args.pack_id} not found for this class.")
                return
            settings = _settings(args)
            # One look at each local model server for the whole command.
            probe_cache: dict = {}
            lab_plan = plan(config, pack, settings, probe_cache=probe_cache)
            if command == "plan":
                _print_plan(lab_plan)
                return
            problems = check_request(config, args.routes, settings, probe_cache)
            if problems:
                print("[FAIL] Comparison not run:")
                for problem in problems:
                    print(f"   - {problem}")
                return
            _print_plan(lab_plan, only=args.routes)
            paid = [
                r
                for r in lab_plan["routes"]
                if r["name"] in args.routes and r["allowed"] and not r["free"] and not r["needs_key"]
            ]
            if paid and not args.yes:
                print("\n[WARNING] Paid routes will be called: " + ", ".join(r["name"] for r in paid))
                print("   Continue? (yes/no): ", end="")
                try:
                    answer = input().strip().lower()
                except (EOFError, KeyboardInterrupt):
                    answer = ""
                if answer != "yes":
                    print("[FAIL] Nothing was run.")
                    return
            try:
                result = run_comparison(
                    config,
                    pack,
                    args.routes,
                    settings,
                    grade_level=class_obj.grade_level or "",
                    progress=print,
                    probe_cache=probe_cache,
                )
            except ModelLabError as exc:
                print("[FAIL] Comparison not run:")
                for problem in exc.problems:
                    print(f"   - {problem}")
                return
            comparison_id = save_comparison(session, args.class_id, result, pack_id=pack.id, user_id=None)
            result["id"] = comparison_id
            _print_comparison(result)
            print(f"\n[OK] Saved comparison {comparison_id} for {class_obj.name}.")
        elif command == "list":
            rows = list_comparisons(session, args.class_id)
            print(f"Model Lab comparisons for {class_obj.name}: {len(rows)}")
            for row in rows:
                routes = "; ".join(f"{r['letter']}: {r['label']} ({r['status']})" for r in row["routes"])
                print(f"   [{row['id']}] {row['saved_at']} pack '{row['pack_name']}': {routes}")
        elif command == "show":
            c = get_comparison(session, args.comparison_id, args.class_id)
            if c is None:
                print(f"Error: Comparison {args.comparison_id} not found for this class.")
                return
            _print_comparison(c)
        elif command == "delete":
            if delete_comparison(session, args.comparison_id, args.class_id):
                print(f"[OK] Deleted comparison {args.comparison_id}.")
            else:
                print(f"Error: Comparison {args.comparison_id} not found for this class.")
    finally:
        session.close()
        engine.dispose()
