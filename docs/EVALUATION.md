# Evaluating quiz quality

QuizWeaver's evaluation harness measures the quizzes a model writes against fixed, versioned eval
sets. Scoring is **deterministic first**: rule-based checks that give the same answer every time
and say exactly what failed. The Critic agent is an optional **second** stage that can take a pass
away but never grant one. The design and the options rejected are in
[ADR 0005](adr/0005-evaluation-harness.md).

## Running

```bash
python main.py eval list                                    # sets, versions, stored results
python main.py eval run --set ms-science-classic-texts      # Mock: free, repeatable
python main.py eval run --set ela-literature-6-8 --route local-ollama \
    --model ollama_chat/qwen3.8:27b --temperature 0.2 --seed 7 --timeout 1500 --retries 0
python main.py eval run --set ela-literature-6-8 --critic   # add the Critic agent as stage 2
python main.py eval run --set ela-literature-6-8 --gate     # exit 1 if worse than the baseline
python main.py eval compare <result.json>                   # a result against its baseline
python main.py eval compare <before.json> <after.json>      # two results, metric by metric
python main.py eval baseline <result.json>                  # make a full run the new baseline
python main.py eval gate                                    # every baselined set on Mock, as CI runs it
```

- `--route` is `mock` (the default) or any route in `model_routes.yaml` or `llm.routes`.
  `--model`, `--temperature`, `--seed` and `--max-tokens` change that route for this run only;
  the route's data-policy tag stays, and a cloud model can never be tagged local.
- Every request goes through the gateway as the `evaluation` task, so the privacy guard, route
  policy and budget cap apply. Cloud routes cost money and ask for approval in development mode.
- `--limit N` and `--case <id>` run part of a set. A partial run can't become a baseline.
- Results are saved to `evals/results/<set>/v<N>/<route>/<date>_<prompt-hash>[_<model>].json`
  unless you pass `--no-save` or `--out <file>`. Commit a result only when it's meant as a
  reference.
- Local models: run one job at a time, and keep sets small. A 27B model can take several minutes
  per case on a single consumer GPU.

## What is scored

Every metric is between 0 and 1, and higher is better. A set's score for a metric is its mean
over the cases.

| Metric | Kind | What it checks |
|---|---|---|
| `parse_ok` | hard | The reply could be parsed into a list of questions |
| `schema_valid_rate` | hard | Questions that pass the pipeline's own pre-validation (`critic_validation.py`) |
| `answer_key_valid_rate` | hard | Valid questions whose answer key is consistent (index in range, answer text matches, true/false agrees, no repeated options) |
| `count_match` | hard | Exactly the requested number of questions |
| `type_compliance_rate` | hard | Questions whose type is in the case's allowed types |
| `duplicate_free_rate` | hard | Questions that are not a near-duplicate of an earlier one (word-set overlap >= 0.8) |
| `reading_level_ok` | soft | Flesch-Kincaid grade of the question stems is at most the top of the grade band + 2 |
| `standard_coverage` | soft | Standards whose coverage keywords appear in the quiz |
| `cognitive_tag_rate` | soft | Questions tagged with a valid Bloom's or DOK level |
| `cognitive_distribution_match` | soft | How closely the levels match the target distribution |
| `grounding_rate` | soft | Questions that share at least 2 content words with the passage |
| `deterministic_pass` | result | 1 if every hard metric is 1 |

With `--critic`, two more numbers appear: `critic_question_pass_rate`, and `final_pass`, which is
`deterministic_pass AND critic approved`. They are never part of a baseline, because critic
verdicts aren't repeatable.

## The regression gate

`evals/baselines/<set>/v<N>/mock.json` stores each set's Mock metrics and a tolerance of 0.05.
The **Eval gate** workflow (`.github/workflows/eval-gate.yml`) runs `python main.py eval gate` on
every pull request. That command runs each set that has a Mock baseline. It fails if:

- any metric falls more than 0.05 below its baseline;
- the set's content changed;
- the run was partial;
- a case failed to run;
- the route differs;
- the latest version of a set has no baseline yet. Mock is seeded per case, so it repeats
exactly: a drop means the checks, generator, prompts or Mock provider changed.

When a change is meant to move the numbers (a better prompt, a stricter check), refresh the
baseline in the same pull request and say why:

```bash
python main.py eval run --set <name>          # writes evals/results/<name>/v<N>/mock/...
python main.py eval baseline evals/results/<name>/v<N>/mock/<file>.json
```

The Mock baseline is a low floor. Mock ignores the requested count and uses type names that
pre-validation rejects, so several of its metrics are near 0.

## Adding an eval set

1. **Pick public-domain passages only.** Use texts published before 1931, or US federal government
   works. Never use student work, and never use anything that names a real student, school or
   district. Take the exact wording from the source (for example Wikisource or Project Gutenberg),
   without paraphrasing. Keep each passage short (about 50 to 250 words).
2. **Create `evals/sets/<name>/v1/set.yaml`.** Copy an existing set. The top level needs `name`,
   `version` (both must match the folder), `title`, `description`, `standard_set` (a file in
   `data/`, such as `ngss` or `ccss_ela`) and `defaults` (`grade_level`, `grade_band`,
   `num_questions`, `question_types`, `difficulty`, `cognitive_framework`,
   `cognitive_distribution`).
3. **Add about 10 cases.** Each case needs:
   - `id`: unique within the set.
   - `title`.
   - `standards`: codes that exist in the standard set.
   - `coverage_keywords`: for each code, a few words a quiz addressing that standard would use.
   - `source`: `author`, `work`, `year`, `url`, `licence`, `excerpt` (how it was cut) and
     `retrieved`.
   - `passage`: the exact text.

   A case may override any default, such as `num_questions: 5`.
4. **Check it loads:** `python main.py eval list` and
   `python -m pytest tests/test_evaluation.py`. The suite checks every committed set for sources,
   known standards and keywords, and runs each passage through the privacy guard.
5. **Make the Mock baseline:** run the set on Mock, run `eval baseline` on the result, and add the
   set to `COMMITTED_SETS` in `tests/test_evaluation.py`. `eval gate` (and so CI) picks it up by
   itself, and fails until the baseline exists.

**Changing a set:** never edit a published version. Copy `v1` to `v2`, change the copy, and make a
new baseline. Results and baselines record the set's version and a content hash, and the gate
refuses a mismatch.

## Example: a local Qwen run

`evals/results/ela-literature-6-8/v1/local-ollama/2026-11-30_7f49db0b_qwen3.8-27b.json` is a
complete run of the literature set on a local model, committed as a reference.

| | |
|---|---|
| Model | `qwen3.8:27b` through Ollama (`ollama_chat/qwen3.8:27b`): 27.3B parameters, Q4_K_M, llama.cpp runner, 32k context |
| Route | `local-ollama` (policy `local`; nothing left the computer) |
| Settings | temperature 0.2, seed 7, timeout 1500 s, retries 0 |
| Hardware | one RTX 3090, power-capped at 280 W; one job at a time |
| Runtime | 256 s for 7 cases (32 to 48 s each), with the model already loaded; about 1,600 to 2,000 output tokens per case |
| Command | `python main.py eval run --set ela-literature-6-8 --route local-ollama --model ollama_chat/qwen3.8:27b --temperature 0.2 --seed 7 --timeout 1500 --retries 0` |

Results (`eval compare` against the Mock result):

| Metric | Mock | qwen3.8:27b |
|---|---|---|
| deterministic_pass | 0.000 | 0.857 |
| schema_valid_rate | 0.472 | 0.857 |
| count_match | 0.000 | 0.857 |
| type_compliance_rate | 0.065 | 0.857 |
| standard_coverage | 0.000 | 0.857 |
| cognitive_distribution_match | 0.645 | 0.857 |
| grounding_rate | 0.041 | 0.857 |
| reading_level_ok | 0.000 | 0.429 |

- Six of seven cases passed every hard check, with the requested 4 questions, the right types,
  one question per Bloom's level, and every question grounded in the passage.
- The seventh case (`lazarus-new-colossus`) returned about 1,800 tokens that the generator could
  not parse into a question list. That run was made before the runner started keeping a preview
  of unparseable replies, so the reply is not in the file.
- In three of the six parsed cases the question wording read at grade 10.4 to 10.8, above the
  limit of 10 for a 6-8 band (band top plus 2). So `reading_level_ok` is the clearest thing to
  improve in the prompt.
- The run was made at commit `c38da3a`. Its stored prompt hash (`7f49db0be9f8`) predates a change
  in how file names are keyed; the per-file hashes (`generator_prompt.txt` `b13c634952ce`,
  `critic_prompt.txt` `555dbec9557a`) match today's prompts. Re-scoring its stored questions with
  the final checks gives the same numbers.
- Timing depends heavily on what else is using the GPU. With other programs holding most of the
  card's memory, a single case took 12 minutes (about 3 tokens/s), and a later full attempt timed
  out while the model was loading. Close other GPU programs before a local run, and keep sets
  small.

## Known issues found by the harness

- `prompts/generator_prompt.txt` asks for the type `"fill_in"`, but `critic_validation.VALID_TYPES`
  only accepts `fill_in_blank` (and `export.TYPE_MAP` maps both to `fill_in`). A model that
  follows the prompt has its fill-in questions rejected. The committed sets avoid fill-in until
  this is fixed.
- The Mock generator ignores the requested question count and uses long type names
  (`multiple_choice`, `true_false`, `fill_in`, `multiple_answer`) that pre-validation rejects.
- LiteLLM's retry path imports `tenacity`, which is not in `requirements.lock`. A real call that
  fails once then fails with an import error instead of retrying. Until that's fixed, local runs
  use `--retries 0` and a long `--timeout`.
