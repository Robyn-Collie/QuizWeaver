# Changelog

All notable changes to QuizWeaver are recorded here. The format follows
[Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Before 1.0.0, a minor version (0.x.0) may change the REST API, the MCP tools, the CLI or the
configuration format. Such changes are listed under **Changed** or **Removed** with a migration note.

## [Unreleased]

### Changed

- Server-side quiz audio ("Generate Audio", CLI `generate-audio`) is off unless `config.yaml` sets
  `tts.cloud_enabled: true` (ADR 0012). Installs that used it must add that line to keep it.

### Fixed

- The MCP server reports QuizWeaver's release version (from `pyproject.toml`) instead of a fixed
  `1.0.0`. The README and CLAUDE.md now match the code on migrations, blueprints (including
  `api_v1`), model providers, the tracked Mock `config.yaml` and the report-only security scan, and
  `tests/test_postgresql_compat.py` no longer writes `should_not_use.db` into the repository.
- **Free local routes no longer show a cost in `cost-summary`.** The gateway now passes the cost
  it records in the usage ledger to the cost log, so the cost log no longer prices a free local
  call from the pricing table. Before, `cost-summary` and the daily cost limit counted Ollama calls
  as paid ones.
- **Model retries work, and failed calls report their real error.** LiteLLM retries a failed call
  (`llm.num_retries`, default 2) through `tenacity`, which was not installed. Every failure then
  read "tenacity import failed please run `pip install tenacity`" instead of, for example, a
  timeout, and nothing was retried. `tenacity` 9.2.1 is now pinned in `requirements.txt` and
  `requirements.lock`; reinstall from the lock to pick it up.
- **Model Lab no longer offers a local model that is not installed.** For each local Ollama route,
  the lab asks the server's `/api/tags` (2-second timeout, once per server per request) whether
  the model is pulled. A missing model shows "Not installed" with the `ollama pull` command, and a
  server that does not answer shows "Not running". The route can't be picked, and the CLI shows
  `[NOT AVAILABLE]`. Before, the tracked `local-ollama` route (llama3.1:8b) showed as "Available"
  and was preselected even when it wasn't pulled. The default selection now also prefers free
  routes.
- **A slow local model no longer blames the internet connection.** Timeout and connection errors
  on a local route now say that the local model server for that route did not respond, and how
  to check it. Cloud routes keep the old message.

### Security

- Closed the text-to-speech privacy gap (ADR 0012): gTTS requests now pass the same privacy guard
  as model prompts, fail closed if the roster cannot be read, and never carry a placeholder. A
  question the guard would change is skipped and named to the teacher instead of being sent or
  read aloud. New policy tests fail CI if any network speech path bypasses the guard.

## [0.13.0] - 2026-12-04

Every language-model request now passes a deterministic privacy guard and a policy-routed gateway.
A new service layer serves the web UI, the CLI, a versioned REST API and an MCP server. So far,
quizzes, classes, the question bank, standards, analysis, privacy, research export and API tokens go
through it.

### Added

- **Privacy guard** (#50, ADR 0001). Every outbound model request is redacted deterministically:
  roster names, emails, phone numbers, ID-like numbers, street addresses and a teacher-maintained
  never-send list become reversible placeholders that are restored in the reply. `generate()` is
  final in the base class, and the guard fails closed if the roster cannot be read. Roster page per
  class, `/settings/privacy` with a "what would be sent" preview, the Glass Box summary, and the CLI
  commands `roster`, `never-send` and `privacy-check`. Migration 014.
- **Policy-routed model gateway on LiteLLM** (#50, ADR 0002). Named routes in `model_routes.yaml`
  are tagged `local`, `zero-retention` or `standard`. Each task has a data-policy floor
  (`student_work` is local only), and config may tighten a floor but never loosen it. Per-teacher
  monthly budget caps are kept in a usage ledger that never stores prompt text (migration 015).
  Ollama is a registry entry.
- **Context Builder** (#51, ADR 0004). Visible, editable, priced and saved context packs per class
  section, used by quiz and lesson-plan generation (`--context-pack` on the CLI, migration 016).
- **Evaluation harness** (#52, ADR 0005). Versioned public-domain eval sets in `evals/`,
  deterministic checks first and the critic second, stored results, Mock baselines, `main.py eval`
  (`run`, `compare`, `baseline`, `gate`, `list`), and an `Eval gate` CI workflow that fails when a
  metric drops below its baseline.
- **Service layer** (#53, ADR 0003). `src/services/` holds one function per capability, shared by
  the web UI, CLI, REST API and MCP server. Each takes a `RequestContext` and dataclasses, is marked
  `reads` or `writes` with a fixed model task, raises only `ServiceError`, and checks class-section
  ownership.
- **REST API `/api/v1`, OpenAPI 3.1 document and Python SDK** (#53, ADR 0006). Personal access
  tokens with read or write scope (`/settings/api-tokens`, `api-token` command, migration 017), a
  generated `docs/api/openapi.json`, the standard-library `quizweaver_client` SDK in `sdk/python/`,
  and an API quickstart.
- **MCP server** (#57, ADR 0007). `python main.py mcp` runs a stdio server whose tools are
  generated from the service registry. Services are denied by default: each one is either listed as
  exposed or excluded with a reason. Write tools return a preview until called with `confirm: true`.
  Identity comes from an API token or `--user`.
- **Optional Google and Microsoft sign-in** (#54, ADR 0008). Off by default (404 until configured).
  Issuer, audience, expiry and verified email are checked. Accounts are linked under Settings or
  with the `oauth-links` command (migration 019).
- **Aggregate-only research export** (#55, ADR 0009). Topic-level aggregates with a minimum group
  size (raise-only), complementary and nested suppression, ISO weeks, no identifiers and no model
  calls. Available on `/settings/research`, as `research-export`, and through the API. It is not
  exposed over MCP.
- **Model Lab** (#56, ADR 0010). The same context pack run on two or three routes side by side,
  checked and explained, with saved comparisons that store no prompt text (`model-lab` command,
  migration 018).
- Contributor documentation: `CONTRIBUTING.md`, `AGENTS.md`, `SECURITY.md`, a pull request
  template and issue templates.

### Changed

- Modernized developer tooling (#59, ADR 0011): ruff targets Python 3.10 with a wider rule set,
  `mypy --strict` runs in CI on the service layer, model gateway, privacy guard and MCP server, and
  development tools are pinned with hashes in `requirements-dev.lock`. This also fixes the lint
  errors that made CI's `lint` job fail on `main`.
- Every model call goes through `get_provider(config, task=...)` and the guarded
  `LLMProvider.generate()`. Policy tests fail CI on any bypass.
- Class sections have an owner (`classes.owner_id`; empty means shared). Web pages that take a
  `class_id` or `quiz_id` return 404 for a class the teacher may not use.
- Dependencies are installed from the hash-locked `requirements.lock`
  (`pip install --require-hashes -r requirements.lock`) in CI, Docker and the launchers.
- Python 3.10 or newer is required (was 3.9).
- Quiz web routes and the matching CLI commands call the service layer instead of the generators.

### Removed

- The separate Gemini, Vertex AI, OpenAI-compatible, Anthropic and Claude-on-Vertex adapters, and the
  direct `google-genai`, `openai` and `anthropic` dependencies. All of these are served by the
  single `LiteLLMProvider`. Existing `llm.provider` settings keep working without changes.

### Security

- Student work cannot reach a cloud model: the `student_work` task is restricted to `local` routes.
- The route's data policy is checked again at send time. An unknown task, a budget cap that is
  reached and a missing usage ledger all fail closed.
- Known gap: text-to-speech audio (`src/tts_generator.py`, gTTS) still sends quiz question text
  to Google's speech service outside the privacy guard (ADR 0001). Quiz text normally holds no
  student data, but the guard does not check it.
- LiteLLM is pinned exactly and uses its bundled cost map instead of fetching one at import. Every
  dependency is locked with SHA-256 hashes.

## [0.12.0] - 2026-03-13

Baseline. The project had no release tags before this entry, and `pyproject.toml` has said 0.12.0
since it was added on 2026-02-12, so earlier history is summarized here rather than split into
invented versions.

### Added

- Quiz generation from lessons taught, with a Generator and Critic agent pipeline,
  deterministic pre-validation, Bloom's Taxonomy and Webb's DOK targeting, and many question types
  (multiple choice, multiple answer, matching, fill in the blank, cloze, stimulus-based).
- Multi-class management, lesson tracking and knowledge-depth tracking per class section.
- Study materials (flashcards, study guides, vocabulary, review sheets), exit tickets, reading-level
  variants, rubrics, lesson plans, topic-based generation, single-question regeneration, a question
  bank, quiz templates and pacing guides.
- Performance import, gap analysis and re-teach suggestions.
- Exports: PDF, DOCX, CSV, GIFT, QTI (Canvas), Quizizz and flashcard TSV, plus server-side
  text-to-speech audio.
- Flask web UI split into blueprints, with authentication, user management, dark mode, an
  installable PWA, accessibility work and a Glass Box panel explaining how each quiz was made.
- Standards database with curriculum framework content, standards detail pages and a source
  document pipeline with inline preview.
- Mock provider for zero-cost development, cost tracking with budget thresholds, and providers for
  Gemini, Vertex AI (including Imagen), Anthropic and OpenAI-compatible servers.
- SQLite by default, PostgreSQL through `DATABASE_URL`, idempotent SQL migrations (001 to 013),
  Docker, the `run.bat` and `run.sh` launchers, and ruff and pytest in GitHub Actions.

[Unreleased]: https://github.com/Robyn-Collie/QuizWeaver/compare/v0.13.0...HEAD
[0.13.0]: https://github.com/Robyn-Collie/QuizWeaver/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/Robyn-Collie/QuizWeaver/releases/tag/v0.12.0
