# ADR 0011: Modern tooling: ruff, mypy on the core modules, uv with hashed locks

**Status:** Accepted, 2026-12

## Context

QuizWeaver grew quickly through features 1 to 9, and the tooling did not keep up:

- **Lint was red on `main`.** CI ran `pip install ruff` with no version, so a new ruff release
  could fail a branch that had not changed. Eight errors already failed the lint job, and about
  20 files were not formatted.
- **The ruff target lagged the code.** `requires-python` became `>=3.10` with the model gateway
  (ADR 0002), but ruff still targeted py39 and ignored `UP006`/`UP035`, so annotations stayed in the
  `Optional[...]` / `List[...]` style.
- **Nothing checked types.** The service layer (ADR 0003) is shared by the web UI, CLI, REST API
  and MCP server, and its request and result dataclasses generate the OpenAPI and MCP schemas.
  A type mistake there reaches every front end. The privacy guard and the gateway are the two
  modules that must never break quietly.
- **Two install paths.** The docs and `CLAUDE.md` already recommended `uv`, while CI, Docker and the
  launchers use `pip install --require-hashes -r requirements.lock`. Development tools were
  installed by hand and unpinned.

`docs/TOOLING_RECOMMENDATIONS.md` (February 2026) deferred type checking because the code had no
annotations. Since then the service layer, gateway and guard were written with annotations
throughout, so a strict check on those modules now costs little.

## Decision

1. **ruff for lint, import order and formatting.** `pyproject.toml` targets `py310` and selects
   `E`, `W`, `F`, `I`, `UP`, `B` and `SIM`. `E501` is left to the formatter. `SIM105` and `SIM115`
   stay off as style preferences. Every per-file ignore is justified in a comment, and stale ones
   were removed after checking each with `ruff check --isolated`. The pyupgrade rewrite and the
   `ruff format` pass are separate commits, and the format commit is listed in
   `.git-blame-ignore-revs`.
2. **mypy `--strict` on the core, widened over time.** `[tool.mypy]` in `pyproject.toml` lists the
   checked files: `src/services/`, `src/model_gateway.py`, `src/privacy_guard.py`,
   `src/privacy_terms.py` and `src/mcp_server.py`. `follow_imports = "silent"` reads the types of
   other modules without reporting their errors. A module joins `files` once it passes `--strict`.
3. **A small, explicit baseline for legacy code.** There are no `# type: ignore` comments in the
   checked modules. Only these exceptions exist:
   - `src.database` is skipped (`follow_imports = "skip"`). Its models use pre-2.0
     `Column(...)` declarations, so mypy types `quiz.title` as `Column[str]` instead of `str` and
     rejects every assignment to a dataclass. Moving to `Mapped[...]` touches every model and
     belongs in its own change.
   - `untyped_calls_exclude` allows strict code to call three unannotated helpers:
     `src.export_utils` (`parse_json_field`), `src.llm_provider` (`selected_route`) and
     `src.migrations` (`run_migrations`). Each returns `Any` until its module is annotated.
     (`src.tts_generator` was a fourth; it is now annotated and checked with `--strict`, see
     ADR 0012.)
4. **`@service` keeps signatures.** The decorator is typed with `ParamSpec` and
   `Concatenate[RequestContext, ...]` and returns a `Service` protocol that carries
   `service_info`. Before this, the untyped decorator made every service function untyped, which
   hid errors in exactly the code mypy was added for.
5. **uv and pip share one hashed-lock workflow.** Development tools are pinned in
   `requirements-dev.txt` (ruff, mypy, types-PyYAML, pytest-cov) and locked with hashes in
   `requirements-dev.lock`. The dev lock is compiled with `requirements.lock` as a constraint
   (`-c`), so the two install together with either tool:

   ```bash
   uv venv .venv --python 3.12
   uv pip install --python .venv --require-hashes -r requirements.lock -r requirements-dev.lock
   # or: pip install --require-hashes -r requirements.lock -r requirements-dev.lock
   ```

   CI installs ruff and mypy from the dev lock, so the versions CI uses are the ones developers use.
   `requirements.lock` is regenerated only when application dependencies change; this change
   added none.

## Options rejected

- **black + isort + flake8.** Three tools, three configs and three versions to keep aligned for what
  ruff does alone, more slowly. ruff was already configured here, and its formatter matches black's
  style closely enough that no one has to learn a new one.
- **pyright instead of mypy.** pyright is fast and its inference is good, but it is a Node.js
  package (the PyPI wrapper downloads Node at run time), which sits badly with an install that pins
  every Python dependency with hashes. mypy installs from the same hashed lock, has the
  per-module `follow_imports` and `untyped_calls_exclude` controls this gradual rollout needs, and
  its SQLAlchemy and Flask typing is well trodden.
- **mypy on the whole of `src/`.** About 1,400 errors under `--strict` across 89 files, many
  from the ORM models and older generators. A baseline that large would hide new errors instead of catching them. A short
  list of strict modules that grows is easier to keep honest.
- **Poetry.** It replaces `requirements.txt` with its own lock format and resolver, and the Docker
  image, the security workflow, CI and the teacher launchers (`run.bat`, `run.sh`) would all have to
  change. The hashed `requirements.lock` already gives reproducible, verified installs with plain pip.
- **uv dependency groups and `uv.lock`.** `uv.lock` is read only by uv, so pip users, the launchers
  and Docker would need a second lock or an export step. A dev requirements file compiled by
  `uv pip compile` keeps one format that both tools install.
- **Dev tools inside `requirements.lock`.** Teachers would install mypy and ruff just to run the app,
  and Docker images would grow.

## Consequences

- The lint job is green on `main` and stays reproducible: a ruff upgrade is a deliberate change to
  `requirements-dev.txt`, followed by `ruff check --fix` and `ruff format`.
- New code in the checked modules needs complete annotations. A new service gets them for free
  from its dataclasses and the typed `@service` decorator.
- When `requirements.lock` changes a package that the dev lock also pins (pytest, packaging,
  colorama, ...), regenerate the dev lock with the command in `requirements-dev.txt`. Otherwise the
  two files conflict and the install fails, so the problem is caught, not hidden.
- ORM attributes read in checked modules are `Any` until `src/database.py` moves to `Mapped[...]`.
  That migration, and annotating the four legacy helpers, are the next steps toward wider coverage.
- `git blame` needs `git config blame.ignoreRevsFile .git-blame-ignore-revs` (GitHub applies the
  file automatically) to look past the formatting commit.
