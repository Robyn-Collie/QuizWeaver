"""
Privacy guard CLI commands: roster, never-send, privacy-check.

Mirrors the web pages at /classes/<id>/roster and /settings/privacy.
"""

from src.classroom import get_class
from src.cli import cli_context, get_db_session
from src.privacy_terms import add_never_send, get_roster, list_never_send, remove_never_send, set_roster
from src.services import ServiceError
from src.services import privacy as privacy_services


def register_privacy_commands(subparsers):
    """Register privacy guard subcommands."""
    p = subparsers.add_parser("roster", help="Show or set the roster the privacy guard redacts for a class.")
    p.add_argument("class_id", type=int, help="Class ID.")
    p.add_argument("--set-file", type=str, help="Replace the roster with names from this file (one per line).")

    p = subparsers.add_parser("never-send", help="Show or edit the never-send list.")
    p.add_argument("--add", type=str, help="Term to add.")
    p.add_argument("--remove", type=str, help="Term to remove.")

    p = subparsers.add_parser("privacy-check", help="Show what the privacy guard would send for some text.")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--text", type=str, help="Text to check.")
    group.add_argument("--file", type=str, help="File whose text to check.")


def handle_roster(config, args):
    engine, session = get_db_session(config)
    try:
        class_obj = get_class(session, args.class_id)
        if not class_obj:
            print(f"Error: Class with ID {args.class_id} not found.")
            return
        if args.set_file:
            with open(args.set_file, encoding="utf-8") as f:
                saved = set_roster(session, args.class_id, f.read().splitlines())
            print(f"[OK] Roster for {class_obj.name}: {len(saved)} name(s) saved. They stay on this computer.")
        else:
            names = get_roster(session, args.class_id)
            print(f"Roster for {class_obj.name}: {len(names)} name(s)")
            for name in names:
                print(f"   {name}")
    finally:
        session.close()


def handle_never_send(config, args):
    engine, session = get_db_session(config)
    try:
        if args.add:
            added = add_never_send(session, args.add)
            print("[OK] Added." if added else "Already on the list (or blank).")
        if args.remove:
            removed = remove_never_send(session, args.remove)
            print("[OK] Removed." if removed else "Not on the list.")
        terms = list_never_send(session)
        print(f"Never-send list: {len(terms)} term(s)")
        for term in terms:
            print(f"   {term}")
    finally:
        session.close()


def handle_privacy_check(config, args):
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
    else:
        text = args.text
    engine, session = get_db_session(config)
    try:
        try:
            result = privacy_services.preview_redaction(
                cli_context(config, session), privacy_services.RedactionPreviewRequest(text=text)
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
    finally:
        session.close()
    print("What the model would see:")
    print(result.text)
    print()
    if result.total:
        print(f"[OK] {result.total} value(s) replaced:")
        for p in result.placeholders:
            print(f"   {p.placeholder}: {p.reason}")
    else:
        print("[OK] Nothing private found.")
