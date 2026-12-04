# AGENTS.md

Guidance for coding agents working in this repository. Humans should start with
[CONTRIBUTING.md](CONTRIBUTING.md). [CLAUDE.md](CLAUDE.md) has the full conventions, and the
design decisions are in [docs/adr/](docs/adr/README.md).

QuizWeaver is a language-model-assisted teaching assistant (Flask web UI, argparse CLI, REST API,
MCP server). Write "language-model-assisted", never "AI-powered".

## Repo map

| Path | What it is |
|------|------------|
| `main.py` | CLI entry point. The commands live in `src/cli/*_commands.py`. |
| `src/llm_provider.py` | `LLMProvider` (guarded `generate()`), `MockLLMProvider`, `LiteLLMProvider`, `get_provider()` |
| `src/model_gateway.py` | Routes, `TASK_POLICIES`, budgets, usage ledger |
| `src/privacy_guard.py`, `src/privacy_terms.py` | Deterministic redaction and restore. Roster and never-send storage. |
| `src/services/` | Service layer shared by the web UI, CLI, API and MCP (`registry.py`, `access.py`, `context.py`, `schema.py`) |
| `src/mcp_server.py` | MCP stdio server: `EXPOSED_SERVICES`, `EXCLUDED_SERVICES`, `OVERWRITES` |
| `src/web/app.py` | Flask app factory. Registers the `enforce_view_arg_ownership` hook. |
| `src/web/blueprints/` | Blueprints, including `api_v1`. `helpers.py` holds `login_required` and the ownership hook. |
| `src/web/api_spec.py` | `/api/v1` endpoint table (`ENDPOINTS`) and the generated OpenAPI document |
| `src/evaluation/`, `evals/` | Eval harness. Eval sets, stored results and Mock baselines. |
| `src/database.py`, `src/migrations.py`, `migrations/` | ORM models, idempotent migration runner, `NNN_description.sql` |
| `model_routes.yaml` | Named model routes and their data-policy tags (no keys) |
| `sdk/python/` | `quizweaver_client` REST SDK and its tests |
| `docs/adr/` | Architecture Decision Records |
| `tests/` | pytest suite. Shared fixtures in `tests/conftest.py`. |

## Commands

```bash
python -m venv .venv
source .venv/bin/activate                              # Windows: .venv\Scripts\activate
pip install --require-hashes -r requirements.lock      # or, with uv: uv pip install --require-hashes -r requirements.lock

python -m pytest -q                         # tests/ and sdk/python/tests/
python main.py eval gate --route mock       # eval gate (CI runs this on every PR)
python scripts/export_openapi.py            # after changing ENDPOINTS or a service dataclass
ruff check . && ruff format .               # lint and format
python main.py --help                       # every CLI command
```

The committed `config.yaml` uses the Mock provider (no network, no cost). Never switch it to a paid
provider or commit local changes to it. Tests must not reach a real model: use
`MockLLMProvider` or the `fake_litellm` fixture.

## Invariants (CI enforces these; do not weaken them)

1. **The privacy guard runs on every model call.** Get a provider with `get_provider(config, task=...)`
   and call `generate()`. Never build SDK clients or providers elsewhere, never call `_generate()`,
   and never override `generate()`. Enforced by `tests/test_privacy_guard_policy.py`.
2. **Gateway policy.** Every `get_provider` call names a task that is in `TASK_POLICIES`. Floors may
   be tightened, never loosened. Anything that reads student work uses `student_work`, which allows
   `local` routes only. Don't edit the guard or the gateway to make a test pass.
3. **Ownership.** Services check access with `access.require_class(ctx, class_id)` and
   `access.require_quiz(ctx, quiz_id)` (and `require_question`). On the web, the
   `enforce_view_arg_ownership` `before_request` hook returns 404 for any `class_id` or `quiz_id`
   view argument the teacher may not use. It skips `api_v1`, which relies on the services, and it
   checks only those two URL arguments. New routes should use those names. A route that takes any
   other id (`question_id`, a form or query value) must check ownership itself, through a service or
   `access.require_*`.
4. **MCP is deny by default.** Every registered service must be in `EXPOSED_SERVICES` or in
   `EXCLUDED_SERVICES` with a reason (`tests/test_mcp_server.py`). Never expose token management or
   anything built from student records. Writes return a preview until `confirm: true`. The MCP
   module only calls registered services, never generators or `get_provider`.
5. **Services** take a `RequestContext` plus dataclasses and raise only `ServiceError`. Each is
   marked `@service(READS, ...)` or `@service(WRITES, ...)`. `WRITES` is what makes a token need the
   `write` scope and MCP ask for confirmation, so mark anything that changes data or spends model
   budget as a write. Model-calling services fix their `task=` there. Non-model services leave it out.
6. **Data.** Synthetic data only. Secrets go only in `.env`. Migrations use
   `CREATE TABLE IF NOT EXISTS`. Add new tables to `check_if_migration_needed()` and to the fixture in
   `tests/test_migrations_core.py`.
7. **Web security.** POST forms carry the CSRF token, routes use `@login_required`, and redirects go
   through `_is_safe_url()`. See the checklist in CLAUDE.md.

## Where tests live

- `tests/test_privacy_guard*.py`, `tests/test_model_gateway.py`: the guard and gateway policy
- `tests/test_services.py`, `tests/test_api_v1.py`, `tests/test_mcp_server.py`: services, REST API
  (including the OpenAPI staleness check) and MCP
- `tests/test_web_*.py`, `tests/test_security.py`, `tests/test_cli.py`: web routes, security
  checks, CLI
- `tests/test_evaluation.py`, `tests/test_model_lab.py`, `tests/test_research_export.py`,
  `tests/test_oauth_login.py`, `tests/test_context_pack.py`: individual features
- `sdk/python/tests/`: the SDK client

## Working conventions

- Read the relevant ADR before changing a feature. A larger change adds an ADR that names the
  options it rejected.
- Commits use the imperative mood and have a body that explains why. One feature per branch, as a
  pull request against `main`.
- Add user-visible changes under **Unreleased** in `CHANGELOG.md`.
- On Windows, CLI output uses `[OK]`, `[PASS]` and `[FAIL]`, not emoji.
