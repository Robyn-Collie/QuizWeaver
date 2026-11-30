# ADR 0004: Context Builder: visible, editable, saved context packs

**Status:** Accepted, 2026-11

## Context

Teachers who try free chatbots for classroom materials tend to get shallow output. The model does
not know the grade, the exact wording of the standard, what the class has already covered, or what
the class as a group needs. Teachers rarely know which of those things a model needs, and when they
try to supply it they often paste in more than they should: names, notes about one student, the
school's name.

QuizWeaver already built some class context on its own (`_build_class_context_section` in
`src/agents.py`): recent lesson topics and assumed knowledge depth, assembled out of sight. The
teacher could not see it, edit it, price it, or reuse a version they were happy with. Standards
were sent as bare codes ("SOL 7.1"), so the model had to guess what each one meant.

## Decision

1. **A context pack is a set of named pieces.** `src/context_pack.py` defines `ContextPack`, a plain
   dataclass that round-trips through `to_dict()`/`from_dict()` and holds no database objects, so
   one pack can be stored, exported, or sent to several models for comparison (the planned Model
   Lab). It always has five pieces, in this order:
   - **Grade and subject**, from class settings.
   - **Standards**, with each standard's description, full text and essential knowledge read from
     the standards database (deterministic data, principle 3), not just the code.
   - **What was taught**, from the lesson log (topics from the last 30 days) and assumed knowledge
     depth. Lesson *notes* are left out because they are free-text observations that can describe
     individual students.
   - **Class needs (whole class)**, written by the teacher.
   - **Teacher notes**, written by the teacher.
2. **Each piece explains itself and shows its price.** Every piece has a one-line "why the model
   needs this", a source, an include toggle, and a meter: estimated tokens (`estimate_tokens`, about
   four characters per token) and the input cost of one request on the route the config selects
   (`estimate_cost`; $0 when the route is Mock or `local`). The total meters the assembled section,
   and the UI says plainly that quiz generation sends it to the generator and the critic, so a quiz
   usually pays for it at least twice.
3. **The teacher sees exactly what is sent.** The editor shows the assembled section after the
   privacy guard (ADR 0001) has run on it, with the placeholders it substituted. What the preview
   shows is what `render()` hands the generator; the guard runs again on the real request.
4. **Packs are saved per class section and reused.** Migration 016 adds `context_packs` (class,
   name, JSON from `to_dict()`), unique by name within a class. Every read, update and delete is
   scoped by class id, so one section's pack can never be loaded, edited or used through another
   section's URL, form or CLI command. Deleting a class deletes its packs.
5. **A selected pack replaces the automatic context.** `generate_quiz(..., context_pack_id=...)`
   and `generate_lesson_plan(..., context_pack_id=...)` load the pack for that class only. For
   quizzes the pipeline then skips the lesson-log enrichment; the generator and the critic both get
   the rendered pack, and the pack's standard codes become the default targets (only while its
   standards piece is included). The pipeline refuses a pack whose class id differs from the
   class it is generating for, even when a caller skips the loaders above. Lesson plans add
   the pack before the output instructions. The Glass Box records which pieces were used (labels
   and token counts only, no text): `prompt_summary.context_pack` on quizzes and a new
   `lesson_plans.generation_metadata` column. Without a pack, both generators behave exactly as
   before.
6. **Saving refuses sensitive or per-student detail.** A pack is stored and reused, so it must not
   carry anything the privacy guard would have to remove. `check_pack()` runs the guard's own
   matcher over every piece and the pack name, with every stored roster name (all classes) and the
   never-send list, and refuses names, emails, phone numbers, addresses, ID numbers and never-send
   terms. The class-needs piece is also refused when it describes one student: "a/one/this
   student", "named/called", he/she pronouns, "Student 4" or "Student B" labels. Problems name the
   category found, never the value. These checks are deterministic and best-effort; the privacy
   guard still runs on every request regardless.
7. **Parity.** Web: `/classes/<id>/context-packs` (list, new, edit, delete; preview, refresh from
   class data, save), a pack selector on the quiz and lesson-plan forms. CLI:
   `context-pack list|show|save|delete`, and `--context-pack` on `generate` and
   `generate-lesson-plan`.

## Options rejected

- **A free-text "system prompt" box.** It would teach nothing about which context matters, could
  not be metered or validated piece by piece, and would invite pasting in exactly the per-student
  detail and names the feature exists to keep out.
- **Model-summarized context** (have a model condense lesson logs and notes into a pack). It would
  send the raw material to a model before the teacher reviewed it, add a paid call, and make a
  deterministic layer (standards text, knowledge depth) non-deterministic. The teacher would be
  reviewing the model's paraphrase instead of the source.
- **Storing per-student needs** (accommodations, reading levels per student) so the model could
  tailor items. Per-student records are education records; keeping them in a pack that is sent to
  cloud models conflicts with principles 5 and 8. Class needs are aggregate only. Individual
  differentiation stays with the teacher, or with reading-level variants that need no student data.
- **Building context on the fly every time, with no saved packs.** Teachers would redo the same
  review before every quiz, retakes could drift from the original quiz's context, and the Model Lab
  would have no stable object to compare across models.
- **Token counts from each provider's tokenizer.** Exact counts would need a tokenizer per model
  (and, for some vendors, a network call). The existing four-characters-per-token estimate is
  labelled an estimate and is the same rule the cost estimate already uses.

## Consequences

- Teachers can see, edit, price and reuse the context a model gets, and learn why each part matters.
- Standards reach the model with their wording, which should sharpen alignment on every route.
- One more table and one more column; `check_if_migration_needed()` checks both, so a database
  whose `context_packs` table was created by the ORM still gets the lesson-plan column.
- The per-student checks can miss unusual phrasing ("Sam needs a reader" with Sam not on a roster).
  The guard's roster and never-send matching still applies on send, and teachers are told why each
  save was refused.
- The meter prices the input of one request on the configured route. Per-quiz provider overrides
  and the critic's own route are not reflected; the Glass Box cost after generation remains the
  authoritative figure.
- The generator's role line ("Role: 7th Grade teacher") still comes from the class's grade, not
  from the grade piece, so editing or excluding that piece changes the context section only.
- The per-student rules apply to the class-needs piece only. Teacher notes are free prose where
  "he" or "she" often means a scientist or an author, so they get the roster, never-send and
  pattern checks but not the pronoun rule.
- A stored pack whose data has a piece kind this version does not know (from a newer schema)
  loads without that piece instead of failing.
- The editor previews server-side (an "Update Preview" button) rather than recounting tokens in
  the browser, so the meter and the preview always come from the same code as generation.
