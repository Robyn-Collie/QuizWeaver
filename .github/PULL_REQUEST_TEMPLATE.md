## What and why

<!-- What does this change, and why? Link the issue if there is one. -->

## Design

<!-- Which ADR applies (docs/adr/)? Does this need a new ADR or an update to an existing one? -->

## Checklist

- [ ] Tests added or updated, and `python -m pytest -q` passes
- [ ] `ruff check .` and `ruff format --check .` pass
- [ ] If prompts, generators, the critic or the Mock provider changed: `python main.py eval gate --route mock` passes, or the baseline is refreshed with an explanation
- [ ] If a service was added: it is classified in `EXPOSED_SERVICES` or `EXCLUDED_SERVICES` (`src/mcp_server.py`), checks ownership, and `docs/api/openapi.json` is regenerated if it is in the API
- [ ] The privacy guard and gateway policy are not weakened, and anything that reads student work uses the `student_work` task
- [ ] Only synthetic data in code, tests, screenshots and this description
- [ ] User-visible changes are noted under **Unreleased** in `CHANGELOG.md`

## How I tested it

<!-- Commands run, and what you checked by hand (Mock provider). -->
