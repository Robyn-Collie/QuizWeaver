# ADR 0005: Evaluation harness, deterministic first, critic second

**Status:** Accepted, 2026-11

## Context

QuizWeaver generates quizzes with whichever model a teacher picks: Mock, a local Ollama model, or
a cloud route through the gateway (ADR 0002). Nothing measured whether those quizzes were any good,
or whether a prompt edit, a refactor of the generator or a different model made them better or
worse. The only quality signal was the Critic agent: another model call, whose verdict changes from
run to run and costs money on cloud routes.

A later Model Lab feature will compare models side by side, so whatever does the scoring has to be
importable on its own, without the runner.

Constraints that shaped the design:

- **No student data.** Evaluation inputs must be safe to commit to a public repository and to send
  to any route.
- **Local-first and free by default.** Evaluating must work offline on Mock and on local models.
- **Everything through the gateway.** An evaluation call is a model call like any other, so the
  privacy guard, route policy and budget caps apply to it.
- **Glass box.** A score has to be explainable: which rule failed, on which question, and why.

## Decision

1. **Versioned eval sets in the repository.** `evals/sets/<name>/v<N>/set.yaml` holds short
   public-domain passages, each paired with standards from `data/*_standards.json` and the
   properties a good quiz should have: question count, allowed types, grade band, cognitive
   framework and target distribution, and a few coverage keywords per standard. Every case records
   its source URL, year, licence and how the excerpt was cut. A published version is never edited:
   changes go into `v<N+1>`. Each result also stores a hash of the set's parsed content, and the
   gate refuses a baseline whose hash differs. The first three sets have 10, 7 and 9 cases:
   middle-school science (Faraday, Newton, Hooke, Darwin) with NGSS codes, literature (Frost,
   Dickinson, Lazarus, Carroll) and US founding documents and speeches with CCSS ELA codes.
2. **Deterministic scoring first.** `src/evaluation/checks.py` scores a quiz with pure functions
   that reuse QuizWeaver's own rule-based layers: `critic_validation.pre_validate_questions` (the
   same structural check the pipeline runs), `deterministic_layers.estimate_text_complexity`
   (Flesch-Kincaid) and `cognitive_frameworks` (Bloom's, DOK). It adds checks for question count,
   allowed types, near-duplicate stems (word-set Jaccard >= 0.8), ambiguous answer keys, standard
   coverage (the case's keywords appear in the quiz) and grounding (each question shares content
   words with the passage). Every metric is 0 to 1, higher is better.
   - *Hard* metrics decide whether a case passes: the reply could be parsed, every question is
     well formed with a valid answer key, the count is right, every type is allowed, and there are
     no duplicates.
   - *Soft* metrics (reading level, standard coverage, cognitive tagging and distribution,
     grounding) are reported and gated for regressions, but one low value does not fail a case.
     They are rougher measures than the hard ones.
3. **Critic second, optional and one-way.** With `--critic`, the existing Critic agent reviews the
   structurally valid questions after deterministic scoring. Its verdict is stored next to the
   deterministic score and combined only as `final_pass = deterministic_pass AND critic approved`.
   A critic approval never turns a deterministic failure into a pass. Critic numbers are kept out
   of baselines and the gate, because they are not repeatable: a real model's verdicts vary, and
   the Mock critic seeds its verdicts with Python's per-process salted `hash()`.
4. **One generator pass per case.** The runner calls `GeneratorAgent.generate` once per case, not
   the full `Orchestrator` loop. The loop's retries and critic filtering would hide what the model
   and prompt produce on their own, multiply the cost and make runs less repeatable. Scoring the
   loop is a later option (`run_agentic_pipeline` with the same checks).
5. **Every call through the gateway.** The runner gets its provider from
   `get_provider(config, task="evaluation")`. `evaluation` is a new entry in `TASK_POLICIES` at
   `standard`: the sets hold public-domain text only, so any route may be measured. A district
   that tightens the task in `gateway.task_policies` is obeyed, the guard redacts eval prompts
   like any other, and each case records the redaction summary.
6. **Results as versioned JSON files, not a database table.** One file per run, at
   `evals/results/<set>/v<N>/<route>/<date>_<prompt-hash>[_<model>].json`. Each file holds the set
   name, version and hash; the route, model, data policy and settings (temperature, seed, timeout,
   retries); the prompt version (a hash of `prompts/*.txt` and `qa_guidelines.txt`, with line
   endings normalised); the code commit, the date and the runtime; aggregate and per-case metrics;
   the per-case questions; token usage; and the redaction summary.
7. **Mock baselines and a CI gate.** Mock replies are random, so the runner seeds `random` per case
   (`<set>@v<N>:<case id>`) and restores the global random state afterwards; Mock runs repeat
   exactly. `evals/baselines/<set>/v<N>/mock.json` holds each set's aggregate deterministic metrics
   and a tolerance of **0.05** (absolute, on the 0 to 1 scale). The new `Eval gate` workflow runs
   `python main.py eval gate`, which runs every baselined set on Mock. It fails if any metric falls
   more than the tolerance below its baseline, if the set's content changed, if the run was partial
   or a case failed to run, if the route differs, or if a set's latest version has no baseline. A changed prompt hash
   is only a note: measuring the effect of prompt changes is the gate's job. The same check runs in
   the pytest suite.
8. **Local example run.** A run on a local Qwen model is committed under `evals/results/` as an
   example, with its model, settings and runtime recorded in the file and in
   `docs/EVALUATION.md`.

## Options rejected

- **Model-graded-only scoring** (the critic or an "LLM judge" as the only score). It costs money on
  cloud routes, its verdicts vary between runs, and a model grading a model's quiz is the black box
  this project avoids (Principle 2). It is also easy to fool: a fluent quiz with a wrong answer key
  can get a confident pass. The critic stays as an optional second opinion that can only lower a
  result.
- **An external evaluation service (hosted eval SaaS).** It would send prompts and generated
  content to a third party, need an account and often a paid plan, and fail offline. It conflicts
  with local-first and with keeping every model call behind the gateway.
- **lm-evaluation-harness or Inspect as the core.** Both are built to score models on benchmark
  tasks with known answers, not to check generated teaching materials against a teacher's
  constraints. Each would call models through its own clients, bypassing `get_provider`, the
  privacy guard and the route policy, and each would add a large dependency tree that must be
  pinned with hashes in `requirements.lock`. The checks module stays small and importable. An
  adapter can be written later if a standard benchmark is wanted.
- **A results table (migration 018).** The local database is per install and gitignored, so stored
  results could not be reviewed in a pull request, compared across machines or read by CI, and the
  baselines must be committed to the repository anyway. JSON files are diffable, need no
  migration, and can be read by any tool, including the later Model Lab. The cost is repository
  growth, so only baselines and deliberate example runs are committed; everyday runs can be saved
  elsewhere with `--out` or skipped with `--no-save`. Migration number 018 was reserved for this
  feature and left unused; the Model Lab (ADR 0010) now uses it for its per-class comparisons.
- **Embedding similarity for duplicates and grounding.** It would need a model call, so the checks
  would no longer be pure or free. Word-set overlap is cruder but deterministic and explainable.
- **Unseeded Mock runs with a wide tolerance.** A wide tolerance hides real regressions. Seeding
  makes Mock exactly repeatable, so the tolerance only needs to absorb deliberate small changes.
- **Passages written by a model.** Real public-domain texts are what teachers actually use, and
  their provenance can be checked.

## Consequences

- Prompt edits, generator refactors and validator changes are measured against fixed inputs before
  merge, for free, on Mock.
- **The Mock baseline is a weak floor.** Mock ignores the requested count and emits type names
  (`multiple_choice`, `true_false`, `fill_in`) that the pipeline's own pre-validation rejects, so
  several Mock metrics sit at or near 0 and cannot fall further. The gate still catches changes to
  scoring, parsing and prompt plumbing. Making Mock honour the request would raise the floor, and
  is a follow-up.
- Real-model numbers come from local or cloud runs, not CI. A local 27B model on a power-capped
  consumer GPU takes minutes per case, so runs are small and strictly one at a time.
- Flesch-Kincaid on a few short question stems is noisy. The reading-level check uses the top of
  the grade band plus a 2-grade allowance, and is a soft metric for that reason.
- Coverage keywords are chosen per case by the set's author. They are transparent and easy to
  dispute, but they are a proxy for alignment, not proof of it.
- The harness surfaced two existing bugs, recorded here and in `docs/EVALUATION.md`:
  - `prompts/generator_prompt.txt` asks for `"fill_in"`, but pre-validation only accepts
    `fill_in_blank`, so a model that follows the prompt has fill-in questions rejected.
  - LiteLLM's retry path needs `tenacity`, which is not in `requirements.lock`, so a real call that
    fails once fails again with an import error instead of retrying.
