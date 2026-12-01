# ADR 0002: Policy-routed model gateway on LiteLLM

**Status:** Accepted, 2026-11

## Context

QuizWeaver reached models through five hand-written adapters (Gemini, Vertex AI, OpenAI-compatible,
Anthropic, Claude on Vertex) plus Mock. Each adapter had its own SDK, its own error shapes, its own
token-usage fields and its own image format, and only one of them wrote to the audit log. Adding a
provider meant another adapter and another SDK.

Two things were missing entirely:

- **Data policy as code.** Nothing distinguished a model on the teacher's own computer from an
  ordinary cloud API, so nothing could stop a sensitive task from going to the wrong place.
  Principle 8 (student work never reaches a cloud provider) was a rule in a document, not a check.
- **Per-teacher budgets.** `llm.monthly_budget` was one global number that produced a warning. On a
  shared install, one teacher could spend everyone's budget.

## Decision

1. **One client: LiteLLM.** The five adapters are replaced by `LiteLLMProvider`, which calls
   `litellm.completion()` for every real model. `MockLLMProvider` stays for zero-cost demos and
   tests. Both sit behind the privacy guard (ADR 0001): the guarded `generate()` is unchanged, and
   LiteLLM is one more `_generate()`.
2. **Routes with a data-policy tag.** A route is a LiteLLM model string plus one of three tags:
   `local` (this computer or the teacher's own server), `zero-retention` (cloud, under an agreement
   that the provider keeps nothing), `standard` (ordinary cloud API). Named routes live in the
   tracked `model_routes.yaml` and can be added or overridden in `config.yaml`. Existing configs
   that only set `llm.provider` keep working: the gateway builds the equivalent route from
   `PROVIDER_REGISTRY`. An OpenAI-compatible server on localhost (Ollama, LM Studio) is tagged
   `local` automatically.
3. **Each request type declares its floor.** `TASK_POLICIES` in `src/model_gateway.py` names the
   least private route each task may use. Every `get_provider()` call site passes its task. A route
   below the floor raises `RoutePolicyError` before anything is sent, before the cost prompt, and
   before credentials are checked. Config may *tighten* a task's floor (`gateway.task_policies`),
   never loosen it. Today `student_work` is `local`-only; everything else is `standard`, including
   re-teach suggestions, which send topic-level averages and nothing per student.
4. **Budgets in the gateway.** Every real request writes a row to a local `gateway_usage` table
   (user, route, policy, task, tokens, cost, latency; no prompt or response text). Before a cloud
   request the gateway checks the teacher's spend this calendar month plus the estimated cost of
   the request against their cap (`gateway.teacher_caps`, else `gateway.default_monthly_cap_usd`,
   else the older `llm.monthly_budget`). Over the cap, the request is refused with
   `BudgetExceededError`. Local and Mock routes are free and never blocked. The logged-in teacher
   is bound per web request with a context variable.
5. **Same teacher-facing errors.** LiteLLM's typed exceptions (authentication, permission, not
   found, rate limit, timeout, connection, context window) map to the same plain-language messages
   as before. Text matching remains as a fallback. Retries (`llm.num_retries`, default 2) and
   timeouts (`llm.timeout_seconds`, default 120) are passed to LiteLLM.
6. **Offline at import.** `LITELLM_LOCAL_MODEL_COST_MAP=True` is set before LiteLLM loads, so it uses
   its bundled price table instead of downloading one. A local-first tool should make no network
   call until the teacher asks for one.

## Supply chain: exact pin with hashes

LiteLLM is a large dependency that sits on the path every prompt takes, and its PyPI package was
compromised in March 2026: two releases carried credential-stealing code and were pulled. That
changes how we install it:

- `requirements.txt` pins `litellm==1.108.9` exactly. That release was published on 2026-11-14 and
  had been public for ten days when chosen, on the 1.108 line, which still receives fixes. We
  avoid releases only hours old so that a bad publish has time to be caught and pulled.
- `requirements.lock` is generated from it with `uv pip compile --universal --generate-hashes`
  and pins every transitive dependency with SHA-256 hashes. Docker, CI, the security audit and the
  `run.sh` / `run.bat` launchers install with `pip install --require-hashes -r requirements.lock`,
  so a swapped file on PyPI fails the install instead of running.
- Upgrading LiteLLM is a deliberate change: pick a release at least a week old, check its
  advisories, regenerate the lock, and review the lock diff.

LiteLLM requires Python 3.10 or newer, so `requires-python` moves from 3.9 to 3.10 (CI already
tested 3.10 and 3.12).

## Options rejected

- **Keep the hand-written adapters, and add LiteLLM beside them.** No existing test would change, but
  QuizWeaver would carry two provider stacks, and policy and budget checks would have to be
  written twice. The gateway is only worth having if it is the only way out.
- **Run the LiteLLM proxy server** (a separate gateway process with its own database and keys). It
  is the right shape for a district running many apps, but QuizWeaver installs on one teacher's
  laptop with a double-click. The in-process SDK gives the same routing with nothing extra to run.
  A district could still point an OpenAI-compatible route at its own proxy.
- **Write our own thin client over each provider's HTTP API.** Fewer dependencies, but it means
  re-implementing what LiteLLM already maintains: message formats, image formats, usage fields and
  error types for each provider, with every provider API change.
- **Policy per provider instead of per route.** "Gemini is standard" is not quite true: the same
  model can be standard on a free key and zero-retention under a district agreement. The tag
  belongs to the route, which is the agreement, not to the vendor.
- **Silent fallback to a compliant route** when the chosen route is below a task's floor. That
  would be convenient, but the teacher would not know which model produced their content. A
  refusal that names the problem keeps the choice visible and the teacher in control.
- **Global budget only.** It is simpler, but it cannot express "each teacher gets $5 a month" on a
  shared install, which is the case budgets exist for.

## Hardening after cross-vendor review

A second model (Gemini, via the Antigravity CLI) reviewed the gateway. Changes that came out of it,
each with a test in `tests/test_model_gateway.py::TestReviewFindings`:

- An unknown task name is an error. A typo can no longer quietly fall back to `standard`.
- A route on a cloud vendor (`gemini/`, `anthropic/`, `vertex_ai/`, plain `openai/`, ...) cannot be
  tagged `local`, so relabelling cannot dodge a task's floor or the budget. Policy tags from config
  are validated.
- Only a server on this machine is assumed local. A remote Ollama or OpenAI-compatible server is
  `standard` unless the teacher declares `llm.policy: local` for their own box.
- Routes may only pass a short allowlist of settings to LiteLLM (Vertex project and region, token
  and sampling limits). Settings like `fallbacks` or `base_url` that could send a request somewhere
  the tag does not describe are refused.
- The data policy is checked again at send time, not only when the provider is built.
- Budgets fail closed: a request is refused at the cap even with a zero estimate, and a configured
  cap with no usage ledger to check refuses cloud requests. A cloud call LiteLLM cannot price is
  recorded at QuizWeaver's own estimate, never $0.
- A ledger write that fails after a paid call keeps the answer and logs a warning. An empty reply
  becomes a plain-language error. A named route whose `api_key_env` is unset fails with a clear
  message.

Known limit, not changed: two requests checked at the same moment can both pass and overshoot the
cap by about one request each. CLI use without a logged-in teacher counts against one shared bucket.

## Consequences

- About 60 tests that asserted SDK internals were rewritten to assert the same behaviour at the
  `litellm.completion` boundary, through a shared `fake_litellm` fixture. None were dropped without
  a replacement. Every adapter now writes to the audit log; before, only Gemini did.
- The tags are declarations. QuizWeaver cannot verify that a provider honours zero retention, so
  `model_routes.yaml` says to tag a route that way only when the agreement exists.
- Images use one format (OpenAI `image_url`), and LiteLLM converts it for each provider.
  Gemini's file-upload path for images is gone. Images are sent inline instead.
- Some generators still short-circuit to canned Mock responses before calling `get_provider()`.
  That stays as it was: nothing leaves the machine on that path.
- The Model Lab (feature 4) can read latency and cost per route straight from `gateway_usage`.
