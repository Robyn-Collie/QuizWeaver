# ADR 0003: One service layer for the web UI, CLI, REST API and MCP server

**Status:** Accepted, 2026-11. Proposed during the gateway work; implemented with the REST API
(ADR 0006). See "What was built" at the end.

## Context

Today the web blueprints and the CLI each call generator functions directly
(`generate_quiz`, `generate_variant`, `generate_rubric`, `generate_study_material`,
`generate_lesson_plan`, `generate_exit_ticket`, `generate_reteach_suggestions`,
`generate_from_topics`, `regenerate_question`, ...). Each call site re-does the same work: parse
input, apply a per-request provider override, find the class, catch `ProviderError`, shape the
result. Two more front ends are planned: a versioned REST API with a Python SDK, and an MCP server.
If each front end calls generators directly, the privacy and policy guarantees depend on four
copies of the same glue staying in step.

The gateway (ADR 0002) already guarantees that every model call is redacted, policy-checked and
budgeted, whoever calls it. What it cannot see is *who is asking about which class*, or whether a
front end is exposing something it should not (for example, raw performance rows).

## Proposal

Add `src/services/`, one module per capability, with plain-data inputs and outputs:

```
src/services/
  context.py      RequestContext: teacher_id, session, config, source ("web" | "cli" | "api" | "mcp")
  quizzes.py      generate_quiz(ctx, GenerateQuizRequest) -> QuizResult
                  regenerate_question(...), list_quizzes(...), get_quiz(...), export_quiz(...)
  variants.py     rubrics.py   study.py   lesson_plans.py   exit_tickets.py   reteach.py
  standards.py    lookup / search (deterministic, no model)
  analysis.py     blooms_dok_distribution, readability (deterministic)
  privacy.py      preview_redaction(ctx, text) -> what the guard would send
  research.py     aggregate-only export (feature 9b)
  errors.py       ServiceError(code, user_message, http_status) wrapping ProviderError,
                  RoutePolicyError, BudgetExceededError, NotFound, Forbidden
```

Rules every service follows:

1. **The context comes first.** Every service takes a `RequestContext`. It binds the teacher for
   the gateway's budget (replacing the Flask-only context variable for non-web callers) and is
   where ownership checks live: a teacher can only act on their own class sections.
2. **Inputs and outputs are dataclasses, not ORM objects or Flask requests.** The same
   `GenerateQuizRequest` is built from a web form, CLI arguments, a JSON body or MCP tool
   arguments. The OpenAPI schema (feature 8) and the MCP tool schemas (feature 6) are generated
   from these types, so the three can't drift apart.
3. **The task is fixed by the service, not the caller.** `quizzes.generate_quiz` always uses
   `task="quiz_generation"`, so no front end can pick a looser data policy.
4. **One error type out.** Services raise `ServiceError` with a teacher-facing message and a
   suggested HTTP status. Blueprints flash it, the CLI prints it, the API returns it as JSON, and
   MCP returns it as a tool error.
5. **Read-only by default.** Each service function is marked `reads` or `writes`. The MCP server
   exposes `reads` freely and asks for confirmation on `writes`, and API tokens can be scoped the
   same way.
6. **Generators stay where they are.** Services wrap the existing generator functions. Moving logic
   is a later refactor, done only where a service needs it.

Migration path: build services one capability at a time, starting with quizzes. Switch the web
blueprint and CLI for that capability to the service in the same change, with existing route and
CLI tests as the safety net, and only then add the API endpoint and MCP tool for it.

## Options rejected

- **Let the API and MCP server call blueprint functions or generators directly.** That is the
  four-copies problem this ADR exists to avoid.
- **Make the REST API the service layer, with the web UI and MCP server as API clients.** It is
  clean in a hosted product, but it adds an HTTP hop and token handling to a local-first app whose
  web UI and database share one process. The service layer gives the same single contract in-process,
  and the API stays a thin adapter.
- **Generate services from the ORM models (a generic CRUD layer).** The interesting operations
  aren't CRUD (generate, regenerate, export, preview redaction), and generic endpoints make it too
  easy to expose student performance rows.

## Consequences

- Features 6 (MCP server) and 8 (REST API and SDK) become thin adapters over the same functions.
  The privacy guard, route policy and budgets already hold for every path (ADR 0001, 0002), and
  ownership checks get one home.
- Feature 9b (research export) is a service with no write path and no row-level output, which makes
  its "aggregate only, minimum group size" rule easy to test in one place.
- Optional OAuth (feature 9a) only has to produce a `teacher_id` for the `RequestContext`; nothing
  below the context changes.
- Short-term cost: a second way to call generators exists until each blueprint is switched over.
  Each capability is switched in a single change to keep that window small.

## What was built (2026-11)

- `src/services/`: `context.py` (`RequestContext`, which also binds the teacher for the gateway's
  budget for the length of each call), `errors.py` (`ServiceError` and the status table),
  `access.py` (ownership), `registry.py` (the `@service(READS|WRITES, task=...)` marker, which
  checks the caller's scope), `schema.py` (strict parsing, JSON output and JSON Schema from the
  dataclasses), and the services: `quizzes` (generate, regenerate question, list, get, export),
  `classes` (list, create), `standards` (search, lookup), `analysis` (Bloom's/DOK distribution,
  readability), `question_bank` (search), `privacy` (preview redaction) and `tokens` (API tokens).
- **Ownership** needed a column the schema did not have: migration 017 adds `classes.owner_id`.
  Classes with no owner (every class created before the migration, and classes created from the
  CLI) are shared, so existing installs behave as before. Someone else's class is reported as not
  found. The CLI acts as the local operator, since whoever runs it already has the database
  file. An app-wide `before_request` hook applies the same check to every web page whose URL
  carries a `class_id` or `quiz_id`.
- **Switched to services in the same change:** the quiz blueprint's list, detail, class quiz list,
  export, generate and regenerate routes (and ownership checks on its other quiz and question
  routes), class creation and the class list, the standards search JSON endpoint and the privacy
  preview; the CLI's `list-quizzes`, `view-quiz`, `export-quiz`, `browse-standards --search` and
  `privacy-check`. New CLI commands give parity with the API: `generate-quiz`,
  `regenerate-question`, `quiz-levels`, `lookup-standard`, `readability`, `search-bank` and
  `api-token`. The older `generate` command keeps its own ingestion-based pipeline.
- **Tests that patched names inside the quiz blueprint** (`generate_quiz`, `export_*`, `get_class`)
  now patch the generator and export modules the services call; their assertions are unchanged.
  `question_regenerator.regenerate_question` now lets `ProviderError` through, so policy and budget
  refusals reach the teacher instead of a generic failure.
- **Research export (2026-12):** `research.py` (`research_summary`, `export_research`) is built as
  planned: read-only, no model call, aggregate-only with a minimum group size. See ADR 0009.
- **Not yet moved:** variants, rubrics, study materials, lesson plans, exit tickets, reteach,
  analytics. Their URLs are protected by the ownership hook, but their list pages still read the
  database directly. Each moves into a service when the MCP server or API needs it.

