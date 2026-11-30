"""
CLI command modules for QuizWeaver.

Provides shared helpers and imports for all CLI command modules.
"""

import os

from src.database import get_engine, get_session, init_db


def get_db_session(config):
    """Helper to get a database engine and session.

    Uses DATABASE_URL environment variable if set (PostgreSQL support),
    otherwise falls back to the SQLite path in config.
    """
    database_url = os.environ.get("DATABASE_URL")
    engine = get_engine(url=database_url) if database_url else get_engine(config["paths"]["database_file"])
    init_db(engine)
    session = get_session(engine)
    return engine, session


def cli_context(config, session, teacher_id=None):
    """A service-layer ``RequestContext`` for the CLI (ADR 0003).

    With no ``teacher_id`` the CLI acts as the local operator: whoever runs it
    already has the database file, so class ownership is not checked.
    """
    from src.services import RequestContext

    return RequestContext(teacher_id=teacher_id, session=session, config=config, source="cli")


def confirm_paid_route(config, provider=None):
    """Ask before a CLI command spends money on a cloud model.

    Returns ``(config, provider)`` to use: unchanged if no money is at stake or
    the user agrees, otherwise a Mock config and no provider override.

    Services call the gateway with ``web_mode=True`` (no prompt), so CLI
    commands that generate ask here first, as ``get_provider`` does for the
    older commands. Declining, or no input, switches to Mock.
    """
    import copy

    from src.llm_provider import _select_route

    run_config = copy.deepcopy(config)
    if provider:
        run_config.setdefault("llm", {})["provider"] = provider
        run_config["llm"].pop("route", None)
    try:
        route = _select_route(run_config)
    except ValueError:
        return config, provider  # the service reports the problem in plain language
    mode = run_config.get("llm", {}).get("mode", "development")
    if route.is_free or mode != "development":
        return config, provider
    print("\n[WARNING] Using real API - costs will be incurred!")
    print(f"   Provider: {route.name}")
    print("   Continue with real API? (yes/no): ", end="")
    try:
        answer = input().strip().lower()
    except EOFError:
        answer = ""  # no terminal: never spend money; Ctrl-C still cancels the command
    if answer == "yes":
        return config, provider
    print("\n   Switching to mock provider for cost-free development.")
    mock_config = copy.deepcopy(config)
    mock_config.setdefault("llm", {})["provider"] = "mock"
    mock_config["llm"].pop("route", None)
    return mock_config, None


def resolve_class_id(config, args, session):
    """Resolve class_id from --class flag, config, or default to 1."""
    class_id = getattr(args, "class_id", None)
    if class_id is not None:
        return int(class_id)

    active = config.get("active_class_id")
    if active is not None:
        return int(active)

    # Default to legacy class
    return 1
