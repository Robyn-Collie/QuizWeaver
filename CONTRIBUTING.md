# Contributing to QuizWeaver

Thank you for helping. QuizWeaver is a language-model-assisted teaching assistant that teachers use
with real classes, so a few rules here are strict. Please read **Privacy rules** before you change
anything that sends text to a model.

Coding agents should also read [AGENTS.md](AGENTS.md). [CLAUDE.md](CLAUDE.md) has the full project
conventions, including the web route security checklist.

## Development setup

You need Python 3.10 or newer. Dependencies are pinned and hash-locked, so install them from
`requirements.lock` with hash checking on:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install uv
uv pip install --require-hashes -r requirements.lock -r requirements-dev.lock
# Without uv: pip install --require-hashes -r requirements.lock -r requirements-dev.lock

python main.py --help
```

The committed `config.yaml` uses the Mock provider: free, no API key, no network. Keep
`llm.provider: mock` while you develop and don't commit local changes to `config.yaml`.
`config.yaml.example` shows every option. API keys go only in `.env` (see `.env.example`). Never
commit `.env` or `.venv/`.

## Running the tests

```bash
python -m pytest -q                 # whole suite: tests/ and sdk/python/tests/
python -m pytest tests/test_privacy_guard_policy.py -q    # one file
```

Tests never call a real model. Use `MockLLMProvider`, or the `fake_litellm` fixture in
`tests/conftest.py`, which replaces `litellm.completion`. Test data is synthetic.

### The eval gate

If you change a prompt, a generator, the critic or the Mock provider, run the evaluation gate. CI
runs it on every pull request (`.github/workflows/eval-gate.yml`):

```bash
python main.py eval gate --route mock
python main.py eval list                   # eval sets and stored results
```

If your change is meant to move the scores, run the set and refresh its baseline in the same pull
request. [docs/EVALUATION.md](docs/EVALUATION.md) explains how.

### Lint and format

CI runs ruff and mypy (versions pinned in `requirements-dev.lock`). Before you push:

```bash
ruff check .
ruff format .
mypy
```

The exact tool versions and any type checking are set by the project's tooling configuration
(`pyproject.toml` and the CI workflow). Use whatever those pin.

## Privacy rules (do not weaken)

These protect students, and CI enforces most of them.

- **Synthetic data only.** Never commit real student names, work, scores or rosters, in code, tests,
  fixtures, screenshots, issues or pull requests.
- **The privacy guard is not optional.** Every model call goes through
  `get_provider(config, task=...)` and `LLMProvider.generate()`, which redacts before sending and
  restores after. Never build an SDK client or a concrete provider elsewhere, never call
  `_generate()` directly, and never override `generate()`. `tests/test_privacy_guard_policy.py`
  fails if you do. There is no switch to turn redaction off, and none should be added.
- **The gateway policy only gets stricter.** Each task in `TASK_POLICIES` (`src/model_gateway.py`)
  has a data-policy floor. A new model-backed feature adds its own task, unless it reads student
  work (see the next rule). Configuration may tighten a floor but never loosen it. Don't lower an
  existing floor.
- **Student work never goes to a cloud model.** Anything that reads student work (essays, answers,
  writing samples) uses the `student_work` task, which only `local` routes may serve. Don't create a
  new task for it. Student performance data stays out of MCP tools for the same reason.
- New dependencies are pinned exactly and added to `requirements.lock` with hashes. Prefer releases
  at least a week old.
- **The teacher stays in control.** Generated content is a draft that the teacher reviews before
  students see it, and every model-backed feature works on the Mock provider at zero cost.

## Design decisions (ADRs)

Larger changes need an Architecture Decision Record in [docs/adr/](docs/adr/):

1. Read the ADRs for the area you are changing ([index](docs/adr/README.md)).
2. Add `docs/adr/NNNN-short-title.md` with the next free number. Copy the shape of
   [0001](docs/adr/0001-privacy-guard.md): Status, Context, Decision, **Options rejected**,
   Consequences.
3. Name the options you rejected and why. That section is how a later contributor learns not to
   reopen the same question.
4. Add a row to `docs/adr/README.md`. If you change an earlier decision, update that ADR's status
   instead of silently contradicting it.

## Adding a service

Services in `src/services/` are the single implementation behind the web UI, CLI, REST API and MCP
server ([ADR 0003](docs/adr/0003-service-layer.md)).

1. Write the function in a module under `src/services/`. It takes a `RequestContext` first and
   dataclasses for its request and result, never ORM objects or Flask requests. It raises only
   `ServiceError`.
2. Mark it with `@service(READS, ...)` or `@service(WRITES, ...)`, plus `request=` and `result=` set to
   its dataclasses (`src/services/registry.py`). This registers it in `SERVICES` under
   `module.function`. Mark anything that creates, changes or deletes data, or spends model budget, as
   `WRITES`. That marking is what makes API tokens need the `write` scope and what makes MCP ask for
   confirmation. If the service calls a model, pass `task=`. The task is fixed there so no front end
   can choose a looser data policy, and it must already exist in `TASK_POLICIES`. Leave `task` out
   for services that call no model. If your service is in a new module, also import that module in
   `load_all()` (`src/services/__init__.py`).
3. Check ownership. Use `access.require_class(ctx, class_id)`, `access.require_quiz(ctx, quiz_id)` or
   `access.require_question(...)` (`src/services/access.py`) before touching a class section's data.
4. **Classify it for MCP. This is mandatory.** Add its registry name to `EXPOSED_SERVICES` or to
   `EXCLUDED_SERVICES` with a reason, in `src/mcp_server.py`. The server is deny by default, and
   `tests/test_mcp_server.py` fails while any service is in neither list. Exclude credential
   management (creating, listing or revoking tokens) and anything that returns data built from
   student records. An assistant app may pass tool output on to a cloud model. If an exposed write replaces content in
   place, add it to `OVERWRITES`.
5. To expose it over REST, add one line to `ENDPOINTS` in `src/web/api_spec.py`, then run
   `python scripts/export_openapi.py`. `tests/test_api_v1.py` fails if `docs/api/openapi.json` is
   stale.
6. Test it in `tests/test_services.py` (or the feature's own test file), including a test that one
   teacher cannot reach another teacher's class section.

## Commits and pull requests

- One feature or fix per branch, opened as a pull request against `main`. Don't commit to `main`
  directly.
- Commit messages are in the imperative mood ("Add roster import", not "Added roster import"), with a
  body that explains why.
- Fill in the pull request template. Say which ADR applies, how you tested, and whether the eval
  gate moved.
- Keep the full test suite green. Every new CLI command needs a test in `tests/test_cli.py`, and
  every new web route needs one in `tests/test_web_*.py` (or the feature's own test file) plus the
  security checks listed in [CLAUDE.md](CLAUDE.md).
- Add a line under **Unreleased** in [CHANGELOG.md](CHANGELOG.md) for anything a user or API client
  would notice.
- In docs and the UI, write "language-model-assisted", not "AI-powered".

## Reporting security problems

Please don't open a public issue. See [SECURITY.md](SECURITY.md).

## License

By contributing you agree that your contribution is licensed under the [MIT License](LICENSE).
