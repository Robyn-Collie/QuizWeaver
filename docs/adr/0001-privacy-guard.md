# ADR 0001: Deterministic privacy guard on every outbound request

**Status:** Accepted, 2026-11

## Context

Teachers give a language model better context when they describe their class, and describing a class
is exactly how student names, emails and ID numbers end up in a prompt. Until now QuizWeaver only
*told* teachers not to type names (a tooltip in `src/web/tooltip_data.py`). Nothing enforced it, and
lesson notes, pasted content and source documents all flow into prompts.

We want "safe for students by default": a teacher who makes a mistake should still not leak a
student's name to a model provider.

## Decision

1. **A deterministic redaction pass** (`src/privacy_guard.py`) runs on every text part of every
   outbound request. It removes roster names (stored per class section), emails, phone numbers,
   ID-like numbers, street addresses and a teacher-maintained never-send list.
2. **Reversible pseudonyms.** Values become `Student A`, `[EMAIL-1]` and so on. The mapping exists
   only in memory for that one request; the reply is passed back through `restore()` so the teacher
   sees the real names. Placeholders already present in the text are reserved so restore stays
   unambiguous.
3. **Enforced in the base class, not at call sites.** `LLMProvider.generate()` is final: it redacts,
   calls the subclass's `_generate()`, then restores. A subclass that defines `generate` raises
   `PrivacyGuardBypassError` when the class is created. `get_provider()` attaches the roster-aware
   guard; a provider built any other way still gets the pattern rules.
4. **Fail closed.** If the roster tables exist but cannot be read (a locked file, a broken
   connection), the request is refused with a plain-language `ProviderError`. Patterns-only is used
   only when there is nothing stored to protect (no database yet, or a database from before
   migration 014).
5. **Glass box.** Each call records a summary (categories, placeholders, reasons, never the original
   values). The quiz's "How This Quiz Was Generated" panel shows it, and `/settings/privacy` (CLI:
   `privacy-check`) lets a teacher paste text and see exactly what would be sent.
6. **No "send anyway" for roster names.** There is no switch to turn redaction off.
7. **Policy tests** (`tests/test_privacy_guard_policy.py`) fail CI if a provider overrides
   `generate`, if an SDK client or concrete provider is built outside `src/llm_provider.py`, if
   `_generate()` is called from anywhere else, or if any provider in `PROVIDER_REGISTRY` reaches its
   SDK with a roster name still in the request.

## Options rejected

- **Leave it to the UI warning.** The status quo. It relies on every teacher remembering every time,
  and does nothing about names inside pasted lesson content.
- **Model-based PII detection** (a small NER model, or asking the main model to scrub its own input).
  Catches more free-form cases, but it is not repeatable, it is hard to explain to a teacher, and a
  cloud scrubber would itself receive the names. A local NER pass could be added later *behind* the
  deterministic rules, never instead of them.
- **Microsoft Presidio or a similar framework.** Capable, but a heavy dependency (spaCy models) for a
  local-first teaching tool, and its generic person-name detection is weaker than an exact roster
  match for the case we care about most.
- **A wrapper object returned by `get_provider()`.** Simpler to add, but anything that constructs a
  provider directly, or holds a reference to the inner provider, skips it. Putting the guard in the
  base class makes the safe path the only path.
- **Guarding at each call site** (ten generators call `provider.generate`). Easy to forget in the
  eleventh.
- **Irreversible redaction** (`[REDACTED]`). Safer in a narrow sense, but the teacher then gets
  questions about "[REDACTED]" and has to fix them by hand, which pushes people to work around the
  guard.
- **Fail open on a database error.** Keeps generation working when the database is locked, at the
  cost of silently sending names. We prefer a clear error the teacher can retry.

## Hardening after cross-vendor review

A second model (Gemini, via the Antigravity CLI) reviewed the guard. Changes that came out of it, each
with a test in `TestReviewFindings`:

- Passes run in a fixed order: emails, never-send terms and addresses first, then roster names, then
  numbers. No pass rewrites inside an earlier placeholder, so `maria.lopez@x.org` becomes one
  `[EMAIL-1]` and a one-word roster name cannot match inside `[PRIVATE-1]`.
- A name part shared by two students ("Maria" for Maria Lopez and Maria Chen) gets its own pseudonym
  instead of borrowing one student's.
- Placeholders already in the prompt are reserved across all parts before any are assigned.
- A pseudonym restores as the student's full name; JSON replies are restored with escaping.
- More shapes caught: phone numbers before a full stop, `(804)-555-0199`, 7-digit local numbers,
  numbered streets (`5th Ave`), `NW`/`SE`, PO boxes, letter-prefixed IDs (`STU1234567`), ALL-CAPS
  name parts and `first_last` usernames.
- The roster and never-send tables are read separately, so one missing table never hides the other.

Considered and not changed: lowercase single names and one- or two-letter name parts (too many
ordinary words), international phone formats and ZIP codes (too ambiguous in lesson text).

## Consequences

- Capitalized first or last names of three or more letters are redacted on their own, so a roster
  containing "Will Tamsin" also redacts "Will" at the start of a sentence. Lowercase "will" is left
  alone. Over-redaction is visible in the summary and costs a little context; under-redaction leaks
  a child's name. We chose the first.
- Images and uploaded-file handles cannot be scanned. They are counted and the summary says so.
- Pattern rules are tuned to leave lesson content alone: standard codes, school years
  (`2023-2024`), decimals and comma-grouped numbers pass through. Unlabelled numbers under seven
  digits are not treated as IDs. The cost is that a constant written without separators, such as
  `299792458` for the speed of light, is redacted as an ID; the summary shows it, and writing it
  as `299,792,458` avoids it.
- Text-to-speech (`src/tts_generator.py`, gTTS) sends quiz text to Google's speech service
  outside the provider layer, and a pseudonym cannot be "restored" in audio. It was left as a known
  gap here and closed by ADR 0012: cloud speech is opt-in, each question passes this guard, and a
  question the guard would change is skipped and named rather than sent or spoken.
- Every provider adapter now implements `_generate()`. The coming LiteLLM gateway (ADR 0002) keeps
  this contract: the gateway is one more `_generate()` behind the same guard.
