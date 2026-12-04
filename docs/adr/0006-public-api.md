# ADR 0006: A versioned REST API and Python SDK as thin adapters over the service layer

**Status:** Accepted, 2026-11.

## Context

Teachers and the people who support them want to script QuizWeaver: generate a set of quizzes
for every section, pull exports into a learning management system, or check a passage's reading
level from another tool. The MCP server (feature 6) needs the same operations. Until now the only
way in was the web UI, whose JSON endpoints (`/api/quizzes/...`) are internal helpers for its own
JavaScript: session cookies, no versioning, no schema.

ADR 0003 introduced one service layer for every front end. This ADR records how the public API
sits on top of it.

## Decision

1. **`/api/v1` is a thin adapter over `src/services/`.** The `api_v1` blueprint is registered from
   one endpoint table (`src/web/api_spec.py`). Each entry names a service function, an HTTP method
   and a path. The handler turns the query string or JSON body into the service's request
   dataclass with strict validation (unknown fields refused), calls the service with a
   `RequestContext(source="api")`, and returns the result dataclass as JSON. No business logic
   lives in the blueprint.
2. **The OpenAPI 3.1 document is generated, not written.** `build_openapi()` reads the same
   endpoint table and the service dataclasses (types, defaults, `meta()` constraints and
   descriptions). It is served at `/api/v1/openapi.json` and committed as `docs/api/openapi.json`;
   a test fails if the committed copy is stale (`python scripts/export_openapi.py` refreshes it).
   Each operation also carries `x-quizweaver-access` (reads/writes), `x-required-scope` and, for
   model calls, `x-model-task`.
3. **Personal access tokens.** A token is `qw_` plus 256 random bits. Only its SHA-256 hash is
   stored (`api_tokens`, migration 017); a fast hash is right for random secrets, and lookup by
   hash avoids comparing secrets at all. Tokens have scope `read` or `write`; `@service(WRITES)`
   functions refuse a read-only context, so the scope check lives in the service layer, not the
   blueprint. Tokens are created and revoked in Settings > API tokens or with
   `main.py api-token`, never through the API, so a leaked token cannot mint more. A new token is
   shown once, on a `Cache-Control: no-store` page.
4. **CSRF stays on for the web UI.** The blueprint is exempt from Flask-WTF's global check and
   does its own: a request with `Authorization: Bearer ...` skips CSRF (browsers never attach that
   header on their own, so a forged cross-site request cannot carry it); a request authenticated
   by the session cookie must send `X-CSRFToken` on POST like the rest of the UI. A bad bearer
   token is refused with 401 and never falls back to the cookie.
5. **Ownership.** Migration 017 adds `classes.owner_id`. A token acts as its teacher, so it can
   only reach that teacher's class sections and shared ones. Another teacher's class or quiz is
   reported as 404, so ids cannot be probed. Classes created before this migration have no owner
   and stay shared, so existing single-teacher and shared installs keep working; new classes
   created in the web UI or the API belong to their creator. The same rule now guards every web
   page with a `class_id` or `quiz_id` in its URL.
6. **Privacy and policy are unchanged underneath.** Services call the existing generators, which
   call `get_provider(task=...)`, so every API request is redacted by the privacy guard, checked
   against the task's data policy and charged to the token owner's monthly budget (ADR 0001,
   0002). `tests/test_api_v1.py` proves both for the API path: roster names and emails never reach
   the (faked) LiteLLM call, and a tightened task policy refuses the route before anything is sent.
7. **Errors.** Every failure is `{"error": {"code", "message"}}` with the status from
   `ServiceError`: `invalid_request` 400, `unauthorized` 401, `forbidden` and `route_policy` 403,
   `not_found` 404, `budget_exceeded` 429, `generation_failed` 500, `provider_error` 502. Messages
   are written for teachers; details go to the server log.
8. **Python SDK.** `sdk/python/quizweaver_client` is a standard-library-only client with one method
   per endpoint and `TypedDict` result types. Its tests run against the Flask app in-process and
   check its types against the generated OpenAPI schemas.

## Options rejected

- **GraphQL.** Flexible queries make it easy to ask for nested rows (classes, quizzes, performance
  data) in one request, which is exactly the shape that would leak student-adjacent data or
  bypass per-operation checks. The operations here are verbs (generate, export, preview), not a
  graph, and a fixed set of endpoints is easier to review, rate-limit and document for teachers.
- **Rewrite the backend on FastAPI** to get OpenAPI generation for free. It would mean two web
  frameworks or a rewrite of every blueprint, session and CSRF rule for one feature. Generating
  the spec from our own dataclasses gives the same no-drift property with a few hundred lines.
- **Make the REST API the service layer** (web UI and MCP as API clients). Rejected in ADR 0003:
  an extra HTTP hop and token handling inside a local-first, single-process app.
- **Session cookies only.** Scripts and other tools would have to scrape a login form and carry
  CSRF tokens; tokens with scopes are the standard, revocable answer.
- **Storing tokens encrypted, or hashing with bcrypt/argon2.** Encryption keeps a way to recover
  the secret, which nothing needs. Slow password hashes protect low-entropy human passwords; for
  256-bit random tokens they only add latency to every request.
- **Assigning existing classes to the first account in the migration.** On a server shared by
  several teachers that would silently hide classes from everyone but the first account.

## Consequences

- The MCP server (feature 6) can expose the same services with the same schemas
  (`src.services.schema.json_schema`) and use `reads`/`writes` for confirmation prompts.
- New API endpoints are one service function plus one line in `ENDPOINTS`, then
  `python scripts/export_openapi.py`. Tests check that every route is in the spec and that every
  `writes` operation needs the `write` scope.
- Pages outside the quiz blueprint (study materials, rubrics, analytics, lesson plans) still read
  the database directly. The app-wide `class_id`/`quiz_id` check protects their URLs, but their
  list pages are not yet filtered by owner; that moves into services capability by capability.
- Shared (unowned) classes remain visible to every teacher on the server. A "claim this class"
  action is a natural follow-up.
- The privacy preview checks text against every roster on the server, so a teacher could learn
  that a name is on some roster. It shows placeholders, never the names, and the web page had the
  same property before this change.
- No rate limiting yet: generation is bounded by the budget cap, but a token could still make
  many deterministic calls. A per-token limit is a follow-up if QuizWeaver is exposed beyond a
  school network.
- CLI commands that generate (`generate-quiz`, `regenerate-question`) ask before spending money on
  a cloud route in development mode, like the older commands, because services call the gateway
  without its interactive prompt.
