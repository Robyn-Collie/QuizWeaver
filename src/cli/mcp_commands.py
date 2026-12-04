"""
The ``mcp`` command: serve QuizWeaver's tools to an MCP client over stdio (ADR 0007).

    python main.py mcp --user alice            # act as a local teacher account
    QUIZWEAVER_MCP_TOKEN=qw_... python main.py mcp   # act as an API token's teacher

stdout is the protocol channel, so this command prints only to stderr.
"""

import sys

from src.mcp_server import TOKEN_ENV, identity_from, serve_stdio


def register_mcp_commands(subparsers):
    """Register the mcp subcommand."""
    p = subparsers.add_parser(
        "mcp",
        help="Serve QuizWeaver to an MCP client (Claude Desktop, Claude Code, ...) over stdio.",
        description=(
            f"Run the MCP server over stdin/stdout. Identify the teacher with --user, or set {TOKEN_ENV} "
            "to an API token from Settings > API tokens (a read token gives a read-only server)."
        ),
    )
    p.add_argument("--user", type=str, help="Username of the local teacher account the server acts as.")
    p.add_argument("--read-only", action="store_true", help="Offer only read access, even with a write token.")


def handle_mcp(config, args):
    """Start the stdio server. Returns a process exit code."""
    try:
        identity = identity_from(args.user, read_only=args.read_only)
    except ValueError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    print("[OK] QuizWeaver MCP server running on stdio. Stop it from your MCP client.", file=sys.stderr)
    serve_stdio(config, identity)
    return 0
