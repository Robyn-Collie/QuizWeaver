"""
Research export CLI command: research-export (ADR 0009).

Mirrors the web page at /settings/research and GET /api/v1/research/export.
Aggregate-only: counts, shares and means over groups of at least the minimum
group size, with small groups suppressed. No model is called.
"""

import os

from src.cli import cli_context, get_db_session
from src.services import ServiceError
from src.services import research as research_services


def register_research_commands(subparsers):
    """Register the research-export subcommand."""
    p = subparsers.add_parser(
        "research-export",
        help="Write an aggregate-only research export (zip with data and manifest.json).",
    )
    p.add_argument(
        "--min-group-size",
        type=int,
        default=None,
        help="Smallest group that may be published (default 10, or the install floor; can only be raised).",
    )
    p.add_argument("--format", choices=["csv", "json"], default="csv", help="Data file format inside the zip.")
    p.add_argument("--output", type=str, help="Where to write the zip (default: ./<generated name>.zip).")
    p.add_argument("--summary", action="store_true", help="Print the tables instead of writing a file.")


def handle_research_export(config, args):
    engine, session = get_db_session(config)
    try:
        ctx = cli_context(config, session)
        try:
            if args.summary:
                export = research_services.research_summary(
                    ctx, research_services.ResearchExportRequest(min_group_size=args.min_group_size)
                )
                _print_summary(export)
                return
            result = research_services.export_research(
                ctx,
                research_services.ResearchFileRequest(min_group_size=args.min_group_size, format=args.format),
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
        path = args.output or result.filename
        if os.path.isdir(path):
            path = os.path.join(path, result.filename)
        with open(path, "wb") as f:
            f.write(result.content)
        k = args.min_group_size or research_services.min_group_size_floor(config)
        print(f"[OK] Research export written to {path} (minimum group size {k}).")
        print("     It holds aggregates only; manifest.json lists the rules and what was suppressed.")
    finally:
        session.close()


def _print_summary(export):
    m = export.manifest
    print(f"Research export summary (minimum group size {m.min_group_size}, {m.class_sections} class section(s))")
    if m.period_first_week:
        print(f"Period: {m.period_first_week} to {m.period_last_week}")
    for table in export.tables:
        print(f"\n{table.name} ({table.unit})")
        for row in table.rows:
            if row.suppressed:
                print(f"   {row.group}: [suppressed]")
            else:
                mean = f", mean {row.mean_score}" if row.mean_score is not None else ""
                print(f"   {row.group}: n={row.n} ({row.percent}%){mean}")
