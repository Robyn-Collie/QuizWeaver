# ADR 0007: An MCP server as a thin adapter over the service layer

**Status:** Accepted, 2026-12.

## Context

Teachers increasingly work inside assistant apps (Claude Desktop, Claude Code, IDE agents) that
speak the Model Context Protocol (MCP). An MCP server lets such an assistant list a teacher's
classes, check a passage's reading level, or draft a quiz in QuizWeaver without the teacher
switching windows.

An assistant is a different kind of caller from a person clicking a button. It acts on its own
reading of a conversation, it can be steered by text it reads (prompt injection), and everything a
tool returns goes into the context of whatever model drives the assistant, which is usually a
cloud model. ADR 0003 already put every capability behind one service layer with `reads`/`writes`
markers and a fixed model task per service. ADR 0006 built the REST API on it and generates the
OpenAPI document from the service dataclasses. This ADR records how the MCP server sits on the
same layer.

## Decision

1. **`src/mcp_server.py` is a thin adapter.** Each MCP tool is one registered service function
   (`src/services/registry.py`). A call parses the arguments into the service's request dataclass
   with the same strict parser as the REST API (`from_dict`: unknown fields refused), builds a
   `RequestContext(source="mcp")`, calls the service, and returns the result dataclass as
   structured content plus the same JSON as text. No business logic, ownership rule, model call or
   generator call lives in the adapter. Synchronous services run in a worker thread with their
   own database session, so the protocol loop stays responsive.
2. **Deny by default.** `EXPOSED_SERVICES` lists the registry names offered as tools.
   `EXCLUDED_SERVICES` lists every other registered service with a reason (token creation,
   listing and revocation: an agent must not manage credentials, and `create_token` refuses
   source `mcp` anyway). A test fails if a registered service is in neither list, so a new service
   is never exposed to an agent by accident. No exposed service returns student work or student
   performance data, and a test walks every result dataclass for per-student or score fields.
3. **Schemas are generated, never written.** Input schemas are
   `src.services.schema.json_schema(request_type)` and output schemas are
   `json_schema(result_type)`, the generator behind the OpenAPI document, so descriptions,
   defaults and `meta()` constraints match the REST API exactly. Tool annotations come from the
   registry too: `readOnlyHint` for `reads`, `openWorldHint` when the service has a model task, and
   `_meta` carries `quizweaver/access` and `quizweaver/modelTask`. Writes that change content in
   place rather than add to it (`OVERWRITES`: `regenerate_question`) are marked `destructiveHint`,
   so clients that ask before destructive tools ask here too, and their preview says so. A test compares the tools the
   SDK client lists with schemas computed from the registry.
4. **Writes need `confirm: true`.** `reads` services run at once. Every `writes` tool has an
   extra `confirm` boolean in its input schema. Without `confirm: true` it validates the arguments,
   checks the write scope, and returns `{"status": "preview", "preview": ...}`: the parsed
   arguments, the model task, the route the gateway would pick and whether that route may cost
   money. Nothing is written and no model is called. With `confirm: true` it runs the service and
   returns `{"status": "done", "result": ...}`. The output schema of a writes tool is that
   wrapper, generated around the result dataclass. The server's instructions tell the assistant to
   show the preview to the teacher and confirm only after they agree.
5. **Identity: an API token or a named local teacher.** `python main.py mcp` takes either
   `QUIZWEAVER_MCP_TOKEN` (an API token from Settings > API tokens or `api-token create`, read from
   the environment so it is not on the command line) or `--user <username>` for a local account.
   It refuses to start with neither or both. A token is re-checked on every call, so revoking it
   stops the server at once, and a read token gives a read-only server. `--read-only` drops the
   write scope for either kind. A caller without the write scope is not offered the write tools in
   `tools/list` at all (and calling one anyway is refused by the service's scope check). The context is never the CLI's "local operator": ownership is
   checked as for a signed-in teacher, so another teacher's class or quiz is "not found".
6. **Errors.** A `ServiceError` becomes a tool result with `isError: true` and the REST API's body
   as text: `{"error": {"code", "message"}}`, with the same codes (`invalid_request`,
   `unauthorized`, `forbidden`, `route_policy`, `not_found`, `budget_exceeded`,
   `generation_failed`, `provider_error`). Unexpected exceptions are logged on the server and
   returned as `internal_error` with a generic message, never a path or traceback.
7. **Privacy and policy are unchanged underneath.** Generators are reached only through services,
   which call the gateway with their fixed task, so every MCP request is redacted by the privacy
   guard, checked against the task's data policy and charged to the teacher's monthly budget
   (ADR 0001, 0002). Tests prove it through the MCP path: a roster name and an email never reach
   the faked LiteLLM call, a tightened task policy returns `route_policy` before anything is sent,
   a spy on the quiz generator shows its caller is `src/services/quizzes.py`, and a source check
   keeps the adapter from importing generators, the gateway, the privacy guard or LiteLLM.
8. **Official SDK, stdio, pinned exactly.** The server uses the official `mcp` Python SDK at
   **2.3.0** (pinned in `requirements.txt`, hashed in `requirements.lock`), over stdio. Why that
   version: it is the current stable release (2026-10-02, two months old, past the one-week rule);
   it supports Python 3.10, which CI still tests; its low-level `Server` takes explicit
   `tools/list` and `tools/call` handlers, so we hand it our generated schemas instead of letting a
   decorator infer them from Python signatures; its `Client` accepts a `Server` instance and
   connects in-process, which is how the tests run; and its stdio transport diverts stray writes
   to stdout while it runs, so a `print` deep in a generator cannot corrupt the protocol. Start-up
   output goes to stderr for the same reason. `main.py mcp` changes to the QuizWeaver folder first,
   because MCP clients start servers from any working directory and `config.yaml`, `.env` and the
   database path are relative.

## Options rejected

- **FastMCP-style decorators (`MCPServer` with `@tool`).** They build schemas from function
  signatures, which here are `(ctx, req)`. We would have to write a wrapper per service with the
  fields spelled out again, which is exactly the hand-written drift this design avoids.
- **Exposing every registered service automatically.** Simple, but the next service added (say,
  one returning class performance) would reach an assistant, and through it a cloud model, with no
  one deciding that it should. An explicit list plus a test that forces a decision is cheap.
- **MCP elicitation for confirmation.** SDK 2.3 supports it, but the 2026-07-28 protocol revision
  moves server-to-client requests into "input required" results while older clients use the
  session-level request, and many clients do not implement elicitation at all. A preview plus
  `confirm: true` works with every client, is visible in the conversation, and is easy to test.
  Elicitation can be added later as a second path for clients that declare it.
- **A server-issued preview token that `confirm` must echo back.** It would bind a confirmation to
  the exact arguments previewed, but it does not stop an agent steered by injected text: the agent
  can make both calls itself. The protections that hold against such an agent are below the
  adapter (scope, ownership, the task's data policy, the monthly budget) plus `--read-only` and the
  client's own approval prompt, which `readOnlyHint`/`destructiveHint` feed. `confirm: true` is a
  convention for well-behaved agents, and the ADR says so rather than calling it a security
  boundary.
- **Running the MCP server as a client of the REST API.** It would need the web server running and
  a token even for a local teacher, and would add an HTTP hop inside a single-process app (the
  same reason ADR 0003 rejected the API as the service layer).
- **Streamable HTTP transport.** A network listener needs authentication, origin checks and a
  deployment story. Every client in scope can launch a local stdio server, which never listens on
  a port. HTTP can be added on the same handlers if a shared-server deployment needs it.
- **A token on the command line (`--token`).** Command lines show up in process lists and shell
  history; an environment variable in the client's config does not.

## Consequences

- Adding an MCP tool is one service plus one line in `EXPOSED_SERVICES`. The tests then check its
  schemas, annotations and access marker with no other edits.
- Whatever a tool returns goes to the model behind the teacher's assistant. That is why the list is
  deny-by-default and why student work and performance data stay out. Quiz text is returned as
  stored, after the privacy guard has restored its placeholders, so a quiz that names a student
  (because the teacher's own material did) would show that name to the assistant. A teacher who
  needs to keep everything local can drive QuizWeaver from an assistant that uses a local model.
- `preview_redaction` is exposed, with the property ADR 0006 records: it checks text against every
  roster on the server, so a caller could learn that a name is on some roster (it shows
  placeholders, never the names).
- The `mcp` package brings in dependencies used only by its HTTP transports (Starlette, Uvicorn,
  SSE, PyJWT, python-multipart, OpenTelemetry API, and pywin32 on Windows). They are pinned and
  hashed in `requirements.lock` and covered by the `pip-audit` job.
- `export_quiz` returns file bytes as base64 in the structured result. That is fine for CSV, GIFT
  and Quizizz; a large PDF or DOCX makes a long result. Returning an embedded resource is a
  follow-up if assistants need it.
- Tool calls are not rate-limited beyond the monthly model budget, as for the REST API.
