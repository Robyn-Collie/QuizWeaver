# ADR 0010: Model Lab, the same context pack on two or three routes side by side

**Status:** Accepted, 2026-12

## Context

Teachers choose which model writes their quizzes: Mock, a local Ollama model, or a cloud route
through the gateway (ADR 0002). Until now there was no fair way to make that choice. Trying a
second model meant changing Settings, generating again with whatever class context happened to be
built that time, and comparing two quizzes by eye. Cost and time were in different places, and
nothing said *why* two quizzes differed.

The pieces for a fair comparison already existed:

- **Context packs** (ADR 0004) freeze a class's context as reviewed, saved pieces, so every model
  can be given exactly the same input.
- **The evaluation harness** (ADR 0005) scores a quiz with pure, deterministic functions:
  structure and answer keys, count, types, duplicates, reading level, standard coverage,
  Bloom's/DOK levels and grounding. ADR 0005 kept `checks.py` importable on its own for this
  feature.
- **The gateway** (ADR 0002) records tokens, cost and latency per request in the usage ledger.

Constraints:

- **No bypass.** A comparison is two or three ordinary model calls. The privacy guard, each
  route's data policy and the teacher's monthly budget must apply to every one of them.
- **Honest comparisons.** The aim is AI literacy: one run is a sample, rule-based checks are not a
  verdict on quality, and the teacher still reads every question.
- **Ready for the service layer.** The service layer (ADR 0003, PR #53) was not merged yet, so the
  logic must take and return plain data and hold no web state.

## Decision

1. **One module, plain data.** `src/model_lab.py` holds all the logic: `lab_routes` and `plan`
   (what the teacher sees before running), `run_comparison` (runs and scores), `explain_differences`
   (the notes) and `save/list/get/delete_comparison`. Inputs are a `ContextPack`, a list of route
   names and a `LabSettings` dataclass; outputs are dicts. The web page and the CLI are thin
   wrappers, and a later `src/services/model_lab.py` can wrap the same calls.
2. **Same request as a quiz, same policy floor.** Each route is called through
   `get_provider(config, web_mode=True, task="quiz_generation", teacher_id=...)` and the existing
   `GeneratorAgent`, with the pack in the generator context exactly as quiz generation passes it.
   The lab uses the `quiz_generation` task rather than a task of its own, so a district that
   tightens quiz generation in `gateway.task_policies` tightens the lab too. The generator runs
   once per route (no retry loop), as in the eval harness, so the comparison shows what each model
   writes on its own.
3. **Refused routes are shown, not hidden.** Before running, the page lists Mock and every route
   from `model_routes.yaml` and `llm.routes` with its policy tag, the tag's meaning, the estimated
   cost, and its status: available, not set up (API key missing, naming the `.env` variable),
   not installed or not running (a local Ollama route whose model is not pulled, or whose server
   does not answer, checked with `/api/tags`: 2-second timeout, once per server per request), or
   refused by the data policy with the gateway's own refusal message. A refused, not-set-up or
   not-installed route cannot be ticked on the page, and the default selection prefers free routes.
   If a refused route is requested anyway (CLI, or a policy that changed), it is recorded as
   refused and nothing is sent; an uninstalled local route is recorded as unavailable. Budget refusals happen in the gateway at send time and are
   recorded as "stopped by budget"; the other routes still run.
4. **Scores from the harness, unchanged.** Each route's questions are scored by
   `evaluation.checks.score_quiz`, the function the eval runner uses. The expectations come from the
   pack and the request: question count and types; the class's grade level as the band; the pack
   as the grounding passage; and, for each standard, coverage keywords taken from the standard's
   own wording in the pack's standards piece (content words by the harness's own rule, via a new
   public `content_word_stems`, minus words every standard uses). A standard whose text is not in
   the pack is listed as "not checkable" rather than counted as missed. The optional critic score
   uses a `critic_stage` helper extracted from the eval runner, so both call the Critic the same
   way.
5. **Cost and latency from the gateway.** Before running, the page shows an estimate per route
   (prompt plus pack at about four characters per token, a fixed allowance per question; Mock and
   local are $0). After running, the cost is read from the usage ledger rows the gateway wrote for
   that route, task and teacher (`model_gateway.last_usage_id` / `usage_after`), and labeled "from
   usage ledger". Without a ledger it falls back to an estimate from the returned token counts,
   labeled "estimated". Latency is the wall-clock time per route; tokens come from the audit log.
6. **Notes built from the numbers, not a model.** `explain_differences` turns the metrics into
   plain sentences with fixed thresholds, for example "Route B (Gemini 2.5 Flash)'s questions read
   about 2 grades higher than Route A (Ollama)'s (Flesch-Kincaid grade 9.1 vs 6.8)". It covers
   routes that were not run, question count, answer-key and structure problems, off-type questions,
   near-duplicates, reading level (gap of a grade or more, and wording above the class), standards
   whose words never appear, unlabeled and average cognitive levels, grounding, the critic (gap of
   20 points or more, called a second opinion), cost and time. Every comparison ends with the same
   two caveats: each route ran once and models vary run to run; and the checks are rules, not a
   judgment of quality, so read every question. A Mock route adds a note that Mock is canned. The
   same results always give the same notes.
7. **Saved per class (migration 018).** `model_lab_comparisons` stores one row per comparison:
   class, teacher, pack id and name, and a JSON record with the settings, the pack's Glass Box
   summary (piece labels and token counts), and per route its policy, status and message,
   questions, metrics and details, cost, latency, tokens, critic result and the privacy guard's
   summary (categories and counts), plus the notes. It stores **no prompt text**: not the rendered
   pack, not the prompt, not the reply. Comparisons are reachable only through their own class
   (`/classes/<id>/model-lab/<cid>` returns 404 for another class), and deleting a class deletes its
   comparisons.
8. **Sequential runs.** Routes run one after another so a local model has the GPU to itself, and
   the request is synchronous like quiz generation. Mock runs are seeded per route and repeat
   exactly.

Surfaces: the page `/classes/<id>/model-lab` (pick a pack, 2 or 3 routes, count, types, cognitive
framework, difficulty, optional critic; saved comparisons below), the result page
`/classes/<id>/model-lab/<cid>`, and `python main.py model-lab plan|run|list|show|delete`. The CLI
asks once before calling any paid route (`--yes` skips the question) and then calls the gateway in
web mode, so a "no" never silently swaps in Mock under a cloud route's name.

## Options rejected

- **Run the eval harness with two routes and diff the JSON.** It already works for eval sets, but
  it compares public-domain passages, not the teacher's own class, and its output is for
  developers. The lab reuses the harness's checks and stays about the teacher's context.
- **A model-written explanation of the differences.** It would cost money, change from run to run,
  and ask a model to judge models: the black box Principle 2 avoids. Rule-based notes are duller
  but always true to the numbers.
- **A task of its own (`model_lab`) in `TASK_POLICIES`.** It could be set looser than
  `quiz_generation` by mistake, letting the lab send a class's context where an ordinary quiz may
  not go. Sharing the task keeps one floor for the same request.
- **Hiding routes the policy refuses.** Simpler, but it would hide the policy itself. Showing the
  refusal teaches what the data policies mean and why a route is out of reach.
- **Running the routes in parallel.** Faster for cloud routes, but two local models (or a local
  model and other GPU work) at once can overload a consumer GPU, and parallel calls make the budget
  check race (ADR 0002's known limit). Sequential runs keep both safe.
- **Storing the prompt with each comparison.** Useful for debugging, but the prompt holds the
  rendered pack and could hold whatever a later version of the pack allows. The pack summary and
  the stored pack id (while the pack exists) say what was sent without copying it.
- **Results as JSON files, like the eval harness.** Comparisons belong to one class on one install
  and hold that class's generated questions; they are not shared through the repository, so a
  table with class ownership and cascade delete fits better.

## Consequences

- Teachers can compare models on their own material, see cost and time next to quality checks,
  and learn that models differ, that one run is a sample, and that checks are not verdicts.
- The lab's request is a normal quiz request, so every guard and limit applies with no new policy
  surface. A district that restricts quiz generation to local models sees cloud routes listed as
  refused.
- The deterministic notes are only as good as the checks. Flesch-Kincaid is rough on short stems,
  keyword coverage is a proxy for alignment, and grounding measures shared vocabulary with the
  pack, not truth. The notes say so.
- Mock's generator ignores the requested count and uses type names pre-validation rejects (ADR 0005),
  so a Mock route scores low on count, types and structure. The page and notes label Mock as canned.
- A comparison with a slow local model keeps the web request open for minutes, as quiz generation
  already does. A background job is a possible follow-up.
- `GatewayUsage` rows from the lab carry task `quiz_generation`, so the cost page cannot yet tell
  lab spending from ordinary quizzes. The lab's own records hold its per-route cost.
- **Class ownership.** On `main` a class has no owner column yet, so the lab routes check login,
  CSRF and that packs and comparisons belong to the class in the URL, as the Context Builder does.
  The service layer (PR #53) adds `classes.owner_id` and an ownership check on every route with a
  `class_id` in its URL, which will cover the lab routes too. Until then, any logged-in teacher on
  an install can open any class, here as everywhere else.
- **Attribution under concurrency.** Cost comes from ledger rows written after the run started for
  the same route, task and teacher. Another quiz the same teacher generates on the same route at
  the same moment would be counted into the lab's figure; the CLI has no teacher, so all CLI
  usage shares one bucket. Token counts prefer the ledger for the same reason; the privacy guard
  summary (categories and counts only) is read from the process-wide redaction log and could
  include a request running in parallel. A per-request correlation id in the ledger would close
  this.
- **The Critic shares the route.** With the Critic on, each route's own model reviews its own
  questions under the `quiz_generation` task, the same way the quiz pipeline shares one provider
  when no separate critic is configured. A separate critic model is not offered in the lab.
- When the service layer (PR #53) merges, the lab becomes a service by wrapping the module's
  functions.
- Migration 018, left unused by ADR 0005, now holds `model_lab_comparisons`.
