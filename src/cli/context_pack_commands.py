"""
Context pack CLI commands (ADR 0004): context-pack list | show | save | delete.

Mirrors the web Context Builder at /classes/<id>/context-packs.
"""

from src.classroom import get_class
from src.cli import get_db_session
from src.context_pack import (
    PIECE_NEEDS,
    PIECE_NOTES,
    PIECE_ORDER,
    PIECE_STANDARDS,
    ContextPackError,
    delete_pack,
    describe_standards,
    draft_pack,
    get_pack,
    list_packs,
    meter,
    parse_codes,
    preview,
    save_pack,
)
from src.llm_provider import ProviderError


def register_context_pack_commands(subparsers):
    """Register the context-pack command and its subcommands."""
    p = subparsers.add_parser(
        "context-pack",
        help="Build, inspect and save the classroom context sent to the model.",
    )
    sub = p.add_subparsers(dest="pack_command", required=True)

    s = sub.add_parser("list", help="List saved context packs for a class.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")

    s = sub.add_parser("show", help="Show a pack (or a fresh draft) with meters and the text the model receives.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--pack", dest="pack_id", type=int, help="Saved pack ID (omit for a draft from class data).")
    s.add_argument("--standards", type=str, help="Comma-separated standard codes for a draft.")

    s = sub.add_parser("save", help="Save a pack drafted from class data, with your own needs and notes.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--name", type=str, required=True, help="Pack name (unique within the class).")
    s.add_argument("--pack", dest="pack_id", type=int, help="Update this saved pack instead of creating one.")
    s.add_argument("--standards", type=str, help="Comma-separated standard codes.")
    s.add_argument("--needs", type=str, help="Whole-class needs (never per student).")
    s.add_argument("--notes", type=str, help="Your notes for the model.")
    s.add_argument("--exclude", nargs="+", choices=PIECE_ORDER, default=[], help="Pieces to leave out.")

    s = sub.add_parser("delete", help="Delete a saved pack.")
    s.add_argument("--class", dest="class_id", type=int, required=True, help="Class ID.")
    s.add_argument("--pack", dest="pack_id", type=int, required=True, help="Pack ID.")


def _print_pack(pack, config):
    totals = meter(pack, config)
    route = totals["route"]
    print(f"Context pack: {pack.name}" + (f" (ID: {pack.id})" if pack.id else " (draft, not saved)"))
    if route:
        print(f"   Route: {route['label']} ({route['policy']}{', no cost' if route['free'] else ''})")
    for row, piece in zip(totals["pieces"], pack.pieces, strict=True):
        state = "sent" if row["sent"] else ("empty" if piece.included else "excluded")
        print(f"\n[{state}] {row['label']}: ~{row['tokens']} tokens, ${row['cost']:.5f} per request")
        print(f"   Why: {row['why']}")
        for line in piece.text.strip().splitlines() or ["(empty)"]:
            print(f"   | {line}")
    print(f"\nTotal: ~{totals['total_tokens']} tokens, ${totals['total_cost']:.5f} per request")
    print("   (Quiz generation sends this to the question writer and the reviewer, so usually 2+ times.)")
    try:
        sent = preview(pack, config)
    except ProviderError as exc:
        print(f"\n[FAIL] {exc.user_message}")
        return
    print("\nExactly what the model receives (after the privacy guard):")
    print(sent["sent"] or "(nothing: no pieces included)")
    if sent["redactions"]["total"]:
        print(f"[OK] {sent['redactions']['total']} value(s) replaced before sending.")


def handle_context_pack(config, args):
    """Dispatch context-pack subcommands."""
    engine, session = get_db_session(config)
    try:
        class_obj = get_class(session, args.class_id)
        if not class_obj:
            print(f"Error: Class with ID {args.class_id} not found.")
            return
        command = args.pack_command
        if command == "list":
            packs = list_packs(session, args.class_id)
            print(f"Context packs for {class_obj.name}: {len(packs)}")
            for pack in packs:
                s = pack.summary()
                used = ", ".join(u["label"] for u in s["used"]) or "none"
                print(f"   [{pack.id}] {pack.name}: ~{s['total_tokens']} tokens ({used})")
        elif command == "show":
            if args.pack_id is not None:
                pack = get_pack(session, args.pack_id, args.class_id)
                if pack is None:
                    print(f"Error: Context pack {args.pack_id} not found for this class.")
                    return
            else:
                codes = parse_codes(args.standards) if args.standards else None
                pack = draft_pack(session, args.class_id, standard_codes=codes)
            _print_pack(pack, config)
        elif command == "save":
            codes = parse_codes(args.standards) if args.standards else None
            if args.pack_id is not None:
                # Update: start from the saved pack and change only what was given.
                pack = get_pack(session, args.pack_id, args.class_id)
                if pack is None:
                    print(f"Error: Context pack {args.pack_id} not found for this class.")
                    return
                pack.name = args.name
                if codes is not None:
                    pack.standard_codes = codes
                    pack.piece(PIECE_STANDARDS).text = describe_standards(session, codes)
            else:
                pack = draft_pack(session, args.class_id, standard_codes=codes, name=args.name)
            if args.needs is not None:
                pack.piece(PIECE_NEEDS).text = args.needs
            if args.notes is not None:
                pack.piece(PIECE_NOTES).text = args.notes
            for kind in args.exclude:
                pack.piece(kind).included = False
            try:
                saved = save_pack(session, pack)
            except ContextPackError as exc:
                print("[FAIL] Pack not saved:")
                for problem in exc.problems:
                    print(f"   - {problem}")
                return
            print(f"[OK] Saved context pack '{saved.name}' (ID: {saved.id}) for {class_obj.name}.")
        elif command == "delete":
            if delete_pack(session, args.pack_id, args.class_id):
                print(f"[OK] Deleted context pack {args.pack_id}.")
            else:
                print(f"Error: Context pack {args.pack_id} not found for this class.")
    finally:
        session.close()
        engine.dispose()
