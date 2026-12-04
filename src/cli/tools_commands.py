"""
Deterministic tool and account CLI commands: readability, search-bank, api-token, oauth-links.

Each calls the same service as its REST API endpoint (ADR 0003, ADR 0006).
"""

from src.cli import cli_context, get_db_session
from src.database import User
from src.services import ServiceError
from src.services import analysis as analysis_services
from src.services import question_bank as bank_services
from src.services import tokens as token_services


def register_tools_commands(subparsers):
    """Register readability, search-bank, api-token and oauth-links subcommands."""
    p = subparsers.add_parser("readability", help="Estimate the reading level of some text (no model call).")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--text", type=str, help="Text to measure.")
    group.add_argument("--file", type=str, help="File whose text to measure.")
    p.add_argument("--grade", type=str, help='Target grade, e.g. "8th Grade", to compare Lexile bands.')

    p = subparsers.add_parser("search-bank", help="Search the question bank.")
    p.add_argument("--search", type=str, default="", help="Text to match in questions.")
    p.add_argument("--type", dest="q_type", type=str, help="Question type, e.g. mc, tf.")
    p.add_argument("--limit", type=int, default=50, help="Most results to show (default 50).")

    p = subparsers.add_parser("api-token", help="Create, list or revoke REST API tokens for a teacher.")
    p.add_argument("action", choices=["create", "list", "revoke"], help="What to do.")
    p.add_argument("--user", required=True, help="Username of the teacher the token belongs to.")
    p.add_argument("--name", type=str, help="Token name (create).")
    p.add_argument("--scope", choices=["read", "write"], default="read", help="Token scope (create; default read).")
    p.add_argument("--id", dest="token_id", type=int, help="Token ID (revoke).")

    p = subparsers.add_parser("oauth-links", help="List or remove a teacher's linked Google/Microsoft sign-ins.")
    p.add_argument("action", choices=["list", "unlink"], help="What to do.")
    p.add_argument("--user", required=True, help="Username of the teacher.")
    p.add_argument("--provider", choices=["google", "microsoft"], help="Provider to unlink (unlink).")


def handle_readability(config, args):
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
    else:
        text = args.text
    engine, session = get_db_session(config)
    try:
        try:
            r = analysis_services.readability(
                cli_context(config, session),
                analysis_services.ReadabilityRequest(text=text, grade_level=args.grade or None),
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
    finally:
        session.close()
    print(f"[OK] Flesch-Kincaid grade level: {r.grade_level}  (Lexile estimate {r.lexile_estimate})")
    print(f"   {r.total_words} words, {r.total_sentences} sentences, {r.avg_words_per_sentence} words per sentence")
    if r.target_label:
        print(f"   {r.target_label} Lexile band: {r.target_lexile_min}L-{r.target_lexile_max}L")


def handle_search_bank(config, args):
    engine, session = get_db_session(config)
    try:
        try:
            result = bank_services.search_question_bank(
                cli_context(config, session),
                bank_services.QuestionBankSearchRequest(
                    q=args.search or "", type=args.q_type or None, limit=max(1, min(args.limit, 500))
                ),
            )
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
            return
        if not result.items:
            print("No saved questions found.")
            return
        for item in result.items:
            q = item.question
            print(f"{q.id:>5}  [{(q.type or '?').upper():<5}] {(q.text or '')[:70]}  (quiz: {item.quiz_title[:30]})")
        print(f"\nTotal: {result.total} saved question(s)")
    finally:
        session.close()


def handle_api_token(config, args):
    engine, session = get_db_session(config)
    try:
        user = session.query(User).filter_by(username=args.user).first()
        if user is None:
            print(f"[FAIL] No user named '{args.user}'.")
            return
        ctx = cli_context(config, session, teacher_id=user.id)
        try:
            if args.action == "create":
                if not args.name:
                    print("[FAIL] --name is required to create a token.")
                    return
                created = token_services.create_token(
                    ctx, token_services.CreateTokenRequest(name=args.name, scope=args.scope)
                )
                print(f"[OK] Created {created.details.scope} token {created.details.id} ({created.details.name}).")
                print("   Copy it now; QuizWeaver keeps only a hash and cannot show it again:")
                print(f"   {created.token}")
            elif args.action == "list":
                tokens = token_services.list_tokens(ctx).items
                if not tokens:
                    print("No tokens.")
                for t in tokens:
                    state = "revoked" if t.revoked else "active"
                    used = t.last_used_at.strftime("%Y-%m-%d") if t.last_used_at else "never"
                    print(f"{t.id:>4}  {t.token_prefix}...  {t.scope:<5}  {state:<7}  last used {used}  {t.name}")
            else:
                if args.token_id is None:
                    print("[FAIL] --id is required to revoke a token.")
                    return
                t = token_services.revoke_token(ctx, token_services.RevokeTokenRequest(token_id=args.token_id))
                print(f"[OK] Revoked token {t.id} ({t.name}).")
        except ServiceError as err:
            print(f"[FAIL] {err.user_message}")
    finally:
        session.close()


def handle_oauth_links(config, args):
    """List or remove a teacher's OAuth identities (ADR 0008). Linking needs the browser sign-in."""
    from src.oauth_login import PROVIDER_LABELS, OAuthLoginError, list_identities, load_oauth_settings, unlink_identity

    engine, session = get_db_session(config)
    try:
        user = session.query(User).filter_by(username=args.user).first()
        if user is None:
            print(f"[FAIL] No user named '{args.user}'.")
            return
        if args.action == "unlink":
            if not args.provider:
                print("[FAIL] --provider is required to unlink.")
                return
            try:
                removed = unlink_identity(session, user.id, args.provider)
            except OAuthLoginError as err:
                print(f"[FAIL] {err.user_message}")
                return
            if removed:
                print(f"[OK] Unlinked {PROVIDER_LABELS[args.provider]} from {user.username}.")
            else:
                print(f"[FAIL] {user.username} has no linked {PROVIDER_LABELS[args.provider]} account.")
            return
        settings = load_oauth_settings(config)
        status = ", ".join(settings.providers) if settings.enabled else "off"
        print(f"OAuth sign-in: {status}")
        rows = list_identities(session, user.id)
        if not rows:
            print("No linked accounts.")
        for row in rows:
            last = row.last_login_at.strftime("%Y-%m-%d") if row.last_login_at else "never"
            label = PROVIDER_LABELS.get(row.provider, row.provider)
            print(f"   {label:<10} {row.email or ''}  last sign-in {last}")
    finally:
        session.close()
