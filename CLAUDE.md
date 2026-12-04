# QuizWeaver: a language-model-assisted teaching platform

## Project Overview

QuizWeaver is a local-first, open-source teaching assistant that helps teachers plan lessons, track
what each class has been taught, and generate quizzes, study materials, rubrics, variants and
re-teach suggestions, with the teacher reviewing everything before students see it.

It is built to be **safe for students by default**: every request to a language model passes a
deterministic privacy guard and a policy-routed gateway, student work never reaches a cloud
provider, and Mock mode lets anyone explore every feature at zero cost.

Say "language-model-assisted", never "AI-powered".

## AI Literacy & Responsible AI Principles

These guide every design and implementation decision:

1. **Human-in-the-Loop**: Teachers review and approve all generated content before it reaches students. *(U.S. Dept. of Education, 2023; UNESCO, 2024)*
2. **Glass Box, Not Black Box**: The system explains what it did and why: which lessons informed a quiz, which cognitive levels were targeted, what the privacy guard removed, what it cost. *(Khosravi et al., 2022)*
3. **Deterministic Layers**: Standards alignment, Bloom's/DOK, rubric criteria and privacy redaction are rule-based, not model-generated. *(ISTE Standards, 2024)*
4. **Verification Over Trust**: Generated output is a draft. The UI encourages editing, regeneration and critical review. *(Digital Promise, 2024)*
5. **Privacy by Design**: Local-first (SQLite). Roster names, emails, IDs, phones and addresses are redacted from every prompt (ADR 0001). *(UNESCO, 2024)*
6. **Cost Transparency**: Teachers see what each call costs, and per-teacher monthly caps are enforced in the gateway (ADR 0002). *(Digital Promise, 2024)*
7. **Equity & Access**: Free local models via Ollama, Mock mode, and reading-level variants keep the tool usable on any budget. *(ISTE, 2024; UNESCO, 2024)*
8. **Student Data Protection**: Student work (essays, answers, writing samples) must NEVER reach a cloud provider. Any feature that reads student work uses the `student_work` task, which the gateway restricts to `local` routes. *(FERPA, 20 U.S.C. § 1232g)*

### Sources
- UNESCO (2024). *AI Competency Framework for Teachers.* https://www.unesco.org/en/articles/ai-competency-framework-teachers
- U.S. Department of Education (2023). *AI and the Future of Teaching and Learning.* https://www.ed.gov/sites/ed/files/documents/ai-report/ai-report.pdf
- ISTE (2024). *ISTE Standards for Educators.* https://iste.org/standards/educators
- Digital Promise (2024). *AI Literacy: A Framework to Understand, Evaluate, and Use Emerging Technology.* https://digitalpromise.org/2024/06/18/ai-literacy-a-framework-to-understand-evaluate-and-use-emerging-technology/
- Khosravi, H. et al. (2022). *Explainable AI in Education.* Computers and Education: AI, 3. https://www.sciencedirect.com/science/article/pii/S2666920X22000297

## Tech Stack

- **Python 3.10+** (CI tests 3.10 and 3.12), Flask web UI, argparse CLI
- **SQLite** by default (PostgreSQL via `DATABASE_URL`), SQLAlchemy ORM, idempotent SQL migrations
- **Model access**: one `LiteLLMProvider` behind the policy-routed gateway (Gemini, Claude, OpenAI, Vertex AI, Ollama, any OpenAI-compatible server), plus `MockLLMProvider`
- **Dependencies**: pinned in `requirements.txt`, installed from the hash-locked `requirements.lock`
- **Testing**: pytest (several thousand tests; `pytest --collect-only -q` shows the count)
- **Exports**: PDF (reportlab), DOCX, CSV, QTI (Canvas), GIFT, Quizizz, TSV

## Critical Development Rules

### Cost control

1. **Use Mock during development.** `config.yaml` defaults to `llm.provider: mock`. Never switch to a paid provider without explicit permission.
2. Real API calls from the CLI in `development` mode ask for approval in `get_provider()`.
3. Tests never reach a real model: use `MockLLMProvider` or the `fake_litellm` fixture (`tests/conftest.py`), which replaces `litellm.completion`.
4. New features that call models document their estimated cost.

### Privacy and the model gateway (do not weaken)

- **Every** model call goes through `get_provider(config, task=...)` and `LLMProvider.generate()`. Never build SDK clients or concrete providers elsewhere, never call `_generate()` directly, never override `generate()`. `tests/test_privacy_guard_policy.py` fails CI if you do.
- Every `get_provider` call names its task. New request types get an entry in `TASK_POLICIES` (`src/model_gateway.py`). Anything that reads student work uses `student_work` (local only).
- Roster names and never-send terms live only in the local database. Glass-box summaries show placeholders and categories, never the original values.
- New dependencies are pinned exactly and added to `requirements.lock` with hashes (`uv pip compile requirements.txt --universal --generate-hashes --python-version 3.10 -o requirements.lock`). Prefer releases at least a week old.
- Test data is synthetic. Never commit real student data.

### Development guidelines

- **Test-driven**: write tests with the change. Keep the full suite green.
- **Backward compatibility**: existing configs (`llm.provider: gemini`, ...) and quiz generation keep working.
- **Class section isolation**: test that classes don't leak data into each other.
- **Idempotent migrations**: safe to run more than once; add new tables to `check_if_migration_needed()`.
- **Teacher in control**: generated content always needs teacher approval.

## How to Run

```bash
# Set up (uv recommended)
uv venv .venv --python 3.12
uv pip install --python .venv --require-hashes -r requirements.lock -r requirements-dev.lock
#   or: pip install --require-hashes -r requirements.lock -r requirements-dev.lock

# Web UI: teachers double-click run.bat / run.sh. By hand (needs config.yaml):
python -c "import yaml; from src.web.app import create_app; create_app(yaml.safe_load(open('config.yaml'))).run(host='127.0.0.1', port=5000)"

# CLI
python main.py --help
python main.py generate --count 10 --grade "8th Grade"      # Mock by default
python main.py privacy-check --text "Some text to check"

# Tests
.venv/Scripts/python -m pytest -q          # Windows
.venv/bin/python -m pytest -q              # macOS/Linux

# Lint, format, type check (all run in CI; see docs/adr/0011-modernize-tooling.md)
ruff check . && ruff format --check . && mypy
```

## Project Structure

```
QuizWeaver/
├── main.py                  # CLI entry point (thin wiring; commands live in src/cli/)
├── model_routes.yaml        # Named model routes and their data-policy tags (no keys)
├── config.yaml              # Tracked minimal Mock config; the app rewrites it locally
├── config.yaml.example      # Full annotated defaults
├── requirements.txt / requirements.lock
├── src/
│   ├── llm_provider.py      # LLMProvider (guarded generate), Mock, LiteLLMProvider, get_provider()
│   ├── model_gateway.py     # Routes, data policies per task, budgets, usage ledger
│   ├── privacy_guard.py     # Deterministic redaction and pseudonym restore
│   ├── privacy_terms.py     # Roster and never-send storage, fail-closed loader
│   ├── agents.py            # Generator + Critic pipeline (Orchestrator)
│   ├── *_generator.py       # Quiz, study, rubric, variant, lesson plan, exit ticket, reteach, ...
│   ├── database.py          # SQLAlchemy models
│   ├── migrations.py        # Idempotent migration runner
│   ├── services/            # Service layer shared by web, CLI, REST API, MCP (ADR 0003)
│   ├── evaluation/          # Eval harness: deterministic checks, runner, results/gate (ADR 0005)
│   ├── mcp_server.py        # MCP server over stdio: tools generated from the service registry (ADR 0007)
│   ├── cli/                 # CLI command modules
│   └── web/
│       ├── app.py           # Flask app factory
│       ├── api_spec.py      # /api/v1 endpoint table and generated OpenAPI document (ADR 0006)
│       ├── routes.py        # Thin shim; never add routes here
│       └── blueprints/      # 9 blueprints: auth, main, classes, quizzes, study, analytics, settings, content, api_v1
├── evals/                   # Versioned eval sets, stored results, Mock baselines
├── migrations/              # NNN_description.sql
├── prompts/                 # generator_prompt.txt, critic_prompt.txt
├── templates/ static/       # Jinja templates and assets
├── tests/                   # pytest suite; shared fixtures in conftest.py
├── sdk/python/              # quizweaver_client: typed REST API client (standard library only)
├── docs/                    # User and developer docs; docs/adr/ decisions, docs/api/ OpenAPI + quickstart
└── archive/                 # Retired planning material (including the old OpenSpec change)
```

## Key Modules

- **Model access** (`src/llm_provider.py`, `src/model_gateway.py`): `get_provider(config, web_mode, task, teacher_id)` picks a route (`llm.route` from `model_routes.yaml`, or the legacy `llm.provider`), refuses it if it is less private than the task allows (`RoutePolicyError`), checks the teacher's monthly cap (`BudgetExceededError`), attaches the privacy guard, and returns `MockLLMProvider` or `LiteLLMProvider`. All errors are `ProviderError` subclasses with a teacher-facing `user_message`.
- **Privacy guard** (`src/privacy_guard.py`): redacts every text part, records a summary for the Glass Box panel, restores pseudonyms in the reply.
- **Service layer** (`src/services/`): every service takes a `RequestContext` (teacher, session, config, source) and dataclasses, is marked `@service(READS|WRITES, task=...)`, raises only `ServiceError`, and checks class-section ownership (`access.py`; `classes.owner_id` NULL = shared). Web routes, CLI commands and `/api/v1` call these, not generators. New API endpoints: add the service, one line in `ENDPOINTS` (`src/web/api_spec.py`), then `python scripts/export_openapi.py`.
- **Agentic pipeline** (`src/agents.py`): Generator and Critic agents coordinated by `Orchestrator`, with deterministic pre-validation and per-question critic verdicts.
- **Database** (`src/database.py`): lessons, classes, lesson logs, quizzes, questions, study sets, rubrics, standards, lesson plans, users, roster entries, never-send terms, gateway usage, and more.

## Design decisions

Larger features get an Architecture Decision Record in `docs/adr/` (Context, Decision, Options
rejected, Consequences). Read the relevant ADR before changing a feature, and update it when the
decision changes. Index: `docs/adr/README.md`.

## Common Tasks

### Adding a web route
1. Pick the blueprint in `src/web/blueprints/`; add `@<bp>.route(...)` and `@login_required`.
2. Use `_get_session()` from `helpers.py`; cross-blueprint links use `url_for("blueprint.endpoint")`.
3. In tests, patch `src.web.blueprints.<module>.<function>`, not `src.web.routes`.
4. Add tests in the matching `tests/test_web_*.py`.

### Adding a CLI command
1. Add a module or function in `src/cli/<area>_commands.py` with `register_*` and `handle_*`.
2. Wire it in `main.py`. Add tests in `tests/test_cli.py`.

### Adding a database table
1. Model in `src/database.py`; SQL in `migrations/NNN_description.sql` (`CREATE TABLE IF NOT EXISTS`).
2. Add it to `check_if_migration_needed()` and to the fixture in `tests/test_migrations_core.py`.

### Adding a model-backed feature
1. Add its task to `TASK_POLICIES` with the right floor (`student_work` for anything that reads student work).
2. Call `get_provider(config, web_mode=True, task="...")` and `provider.generate(...)`.
3. Test with Mock and `fake_litellm`; document the estimated cost.

### Checking generation quality
Run `python main.py eval run --set <name>` (Mock) before and after a prompt or generator change.
If the change is meant to move the scores, refresh the baseline in the same PR (`docs/EVALUATION.md`).

## Known Issues / Edge Cases

- **Windows**: use `[PASS]`, `[FAIL]`, `[OK]` instead of emoji in CLI output. SQLite files lock aggressively, so call `engine.dispose()` before cleanup. Git Bash heredocs can mangle backslash escapes in inline Python; prefer writing files directly.
- **Migrations**: the runner skips "duplicate column" errors; `CREATE TABLE IF NOT EXISTS` keeps SQL idempotent.

## Naming Conventions

- Files `snake_case.py`, classes `PascalCase`, functions `snake_case()`, constants `UPPER_SNAKE_CASE`
- CLI commands `kebab-case` (`new-class`, `privacy-check`); database tables `snake_case`

## Repository Conventions

### File organization
- Documentation `.md` files go in `docs/`. Never create `.md` files at the repo root (exceptions: `README.md`, `CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, `LICENSE`).
- Launchers (`run.bat`, `run.sh`) stay at the root; utility scripts go in `scripts/`.
- Archive finished planning material to `archive/`.
- Binary content (PDFs, DOCX, images) stays out of git.

### Code organization
- Shared helpers go in `src/export_utils.py` or an `src/utils_*.py` module. Check before writing a new one.
- Route handlers stay thin; business logic lives in `src/` modules.
- `src/web/routes.py` is a shim; never add routes there.

### Config and secrets
- `config.yaml` is tracked as a minimal Mock config (database path, `llm.provider: mock`), so a fresh clone runs. The settings page and `set-class` rewrite it locally; never commit those changes. It uses relative paths only. Document new safe defaults in `config.yaml.example`.
- Secrets go in `.env` only (`save_api_key_to_env()`), never in `config.yaml`, `model_routes.yaml` or source.

### Testing
- Descriptive test file names (`test_form_autofill.py`), no ticket or session numbers.
- Shared fixtures in `tests/conftest.py`. Every new CLI command gets a test in `tests/test_cli.py`; every new route gets one in `tests/test_web_*.py`.

### CLI parity
- Every web feature has a CLI equivalent in `src/cli/`. CLI output uses `[OK]`, `[PASS]`, `[FAIL]`.

### Security (mandatory)

**CSRF**
- Every `<form method="POST">` includes `<input type="hidden" name="csrf_token" value="{{ csrf_token() }}"/>` right after the opening tag.
- Every JavaScript POST/PUT/DELETE sends the `X-CSRFToken` header from the `<meta name="csrf-token">` tag.
- Never disable `CSRFProtect` except in test fixtures.

**Authentication and sessions**
- No default or hardcoded credentials; `/setup` handles first-time registration.
- Validate any `next` URL with `_is_safe_url()`.
- Call `flask_session.clear()` before setting session data at login; clear the session after a password change.
- Every route that serves user content has `@login_required`. Logout is POST-only.

**Secrets and config**
- API keys only in `.env`. `SECRET_KEY` is generated on first run and saved to `.env`; never hardcode a fallback.
- Never use `debug=True` in docs or production code.

**Route checklist**
1. `@login_required`  2. CSRF token on POST forms  3. `_is_safe_url()` for redirects
4. `secure_filename()` + extension allowlist for uploads  5. no user input in file paths
6. generic error messages to users, details in logs  7. a security test in `tests/test_security.py`

### Git hygiene
- Never commit binaries, temp files, build artifacts, local changes to `config.yaml`, `.env` or `.venv/`.
- Keep `.gitignore` current.

## Git Workflow

- **One feature per branch**, opened as a pull request against `main`. Small fixes may go straight to a branch and PR too; don't commit directly to `main`.
- **Commit messages**: imperative mood, with a body explaining why.
- **Co-authoring trailer** for commits made with Claude Code: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
- **Remote**: public repo `Robyn-Collie/QuizWeaver` on GitHub. CI (`.github/workflows/ci.yml`) runs ruff (lint + format check), mypy (strict, scoped in `pyproject.toml`) and the test suite on 3.10 and 3.12; `security.yml` runs bandit and pip-audit weekly (and on manual dispatch), report-only: both steps end in `|| true`, so findings never fail a build. Check its logs.
- **Public repo**: never put personal details, employers or real student data in code, docs, commits or PRs.

## Documentation

- Update `README.md` when adding a major feature, and write or update its ADR.
- Docstrings on public functions and classes; comments for non-obvious logic.

## Origin

QuizWeaver began as a quiz retake generator during the Agentic SDLC Intensive (instructor: Liz Howard).

---

**Remember**: when in doubt, use Mock. Every model call goes through the guard and the gateway.
