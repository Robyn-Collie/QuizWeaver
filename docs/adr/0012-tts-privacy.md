# ADR 0012: Cloud text-to-speech is opt-in and passes the privacy guard

**Status:** Accepted, 2026-12

## Context

"Generate Audio" (`src/tts_generator.py`, web route `POST /quizzes/<id>/generate-audio`, CLI
`generate-audio`) turns each quiz question and its answer options into an MP3 with gTTS. gTTS sends
the text to Google's speech service over the internet. That request never went through the privacy
guard (ADR 0001) or the model gateway (ADR 0002), because neither is a language-model call. ADR 0001
and `SECURITY.md` listed it as a known gap.

Quiz text is normally teacher-written subject matter, but it is exactly where a guard is needed: a
question like "Avery measured 5 grams..." uses a real student's name, and pasted lesson content can
carry emails or ID numbers. Google's speech endpoint has no data agreement with the install, so at
best it is a `standard` destination in the gateway's terms, and it ignores any tighter policy the
install has set.

Audio needs one thing the model path does not. A model reply can be passed back through `restore()`,
so the teacher never sees "Student A". Audio cannot be restored: a redacted question would be read
aloud to students as "Student A measured 5 grams".

## Decision

1. **Off unless the install opts in.** Server-side audio runs only when `config.yaml` has
   `tts.cloud_enabled: true` (exactly `true`; anything else is off). Without it, the web page hides
   the Audio buttons, `tts-status` and `generate-audio` say why, and the CLI prints the same reason.
   Sending text to a third party with no data agreement should be a deliberate choice by whoever
   runs the install, not a default.
2. **Same guard, same rules.** Before any network call, `generate_quiz_audio()` builds the
   roster-aware guard with `build_guard(config)`, the same function the provider layer and image
   generation use. There is no separate or weaker rule set for audio.
3. **Fail closed.** If the roster cannot be read, `build_guard` raises
   `PrivateTermsUnavailableError` before the first request, and nothing is sent. The web route
   returns 503 with the plain-language message; the CLI prints `[FAIL]`.
4. **Refuse, do not redact.** Each question's exact spoken text (question plus lettered options,
   after HTML tags are stripped and entities such as `&nbsp;` decoded) goes through
   `redact_text`. If the guard would change anything, the question is **not sent and not voiced**. The text that is sent is always text the guard leaves
   unchanged, so no placeholder is ever spoken.
5. **Tell the teacher which questions, and why.** Skipped questions come back as question number and
   guard categories with their reasons ("Matches a name on a stored class roster"), never the text.
   The web UI shows them in an alert; the CLI lists them. The teacher can edit those questions or use
   the browser's Read Aloud button for them. Audio left over from an earlier run is deleted before
   each question is processed, so a question that is now skipped, empty or failing cannot keep old
   audio that would be served or bundled into a QTI export.
6. **One door.** Only `_synthesize_cloud()` constructs `gTTS`; only `generate_question_audio()`
   calls it, after the guard check; and only `generate_quiz_audio()` calls that, after the opt-in
   check and `build_guard(config)`. `generate_question_audio()` takes the guard as a keyword-only
   argument with no default. Log lines name the file, never the text.
7. **Policy tests** (`tests/test_privacy_guard_policy.py`, section 4) fail CI if:
   - a network speech library (`edge_tts`, `elevenlabs`, Google Cloud or Azure speech) is imported
     anywhere in `src/`, `scripts/` or a top-level script, or `gtts` is imported anywhere but
     `src/tts_generator.py` or under another name (`from x import y` counts as `x.y`);
   - `gTTS` is called anywhere but `_synthesize_cloud()` (module level, lambdas and async functions
     included), `_synthesize_cloud()` or `generate_question_audio()` has any other caller, or a
     caller sends before its guard or opt-in check;
   - with a stored roster and a mocked gTTS, any text that reaches gTTS contains a roster name, a
     part of one, an email or a placeholder, or is text the guard would change;
   - gTTS is reached when the roster cannot be read, or when cloud speech is not enabled.
   `gTTS` is also in the existing list of outbound constructors, so building it elsewhere in `src/`
   fails the older side-door scan too. All of these use mocks; none reach the network.

   Static checks cannot see everything: a dynamic import (`importlib`), a raw HTTP call to a
   speech API or an SDK not on the list would get past them. Those are for code review; the
   behavioural tests still catch any change that lets roster text reach the mocked `gTTS`.

## Hardening after cross-vendor review

A second model (Gemini, via the Antigravity CLI) reviewed the change. Each point was checked against
the code; these held up and were fixed, with tests:

- The skipped-questions alert had literal line breaks inside JavaScript strings, which would have
  broken the page script. It now uses `\n` escapes, and also reports failed and truncated
  questions.
- `tts: true` (not a mapping) in `config.yaml` raised `AttributeError`; any non-mapping now means off.
- Stale audio was removed only for skipped questions, not for ones that became empty or failed.
- HTML entities were not decoded, so `&#65;very` reached the guard (and the speech service) in a
  form the guard does not match. They are decoded before the check.
- The guard check now also refuses if `redact_text` changes the text without recording why.
- `generate_question_audio()` accepts any guard, so a new caller could pass an empty one. A policy
  test now pins its only caller to `generate_quiz_audio()`.
- The import scan missed `from google.cloud import texttospeech`, aliased imports, calls outside a
  plain `def`, other speech libraries inside `tts_generator.py`, and files outside `src/`.
- Questions past the 50-question cap were dropped silently; the count is now reported. The CLI
  prints `[FAIL]` when no audio was made.

Not changed: the skipped list is shown in an alert, like the page's other audio messages, rather
than an inline panel; the page reloads afterwards and the CLI prints the same list.

## Options rejected

- **Redact and speak the placeholders.** Closes the leak, but students hear "Student A" and
  "bracket EMAIL dash 1". Teachers would stop using the feature or paste the names back by hand.
- **Redact, then swap placeholders for neutral words** ("a student", "an email address"). Reads
  better, but it silently changes the question: two students become one "a student", and a question
  whose answer depends on the removed value becomes wrong. Teachers would publish audio that does not
  match the printed quiz without knowing it.
- **Refuse the whole quiz if any question is flagged.** Simpler, but one ID-like number in one
  question would block audio for the rest. Skipping just that question and naming it keeps the
  feature usable and the reason visible.
- **Guard only, no opt-in.** Matches how model calls work, but model calls go through routes the
  install chose and tagged with a data policy. gTTS is an unofficial endpoint with no agreement and
  no route, so it should not be on by default.
- **Route speech through the model gateway with a `text_to_speech` task.** The gateway's routes,
  budgets and usage ledger are built for chat-completion calls; gTTS has no route, model or price.
  Adding a fake route would blur what the policy tags mean. The opt-in flag is the honest control
  until there is more than one speech engine.
- **An offline engine (pyttsx3 or eSpeak NG) in this change.** The right long-term default, but
  pyttsx3 writes WAV or AIFF depending on the platform driver, while audio files, the ZIP, the
  DOCX/PDF references and the QTI bundle all assume MP3. Converting needs ffmpeg or another encoder,
  which is a heavier dependency than this fix should carry. Left as a follow-up; when it lands, it
  needs no guard (nothing leaves the machine) and can become the default.
- **Drop server-side audio.** Removes the gap but also a feature teachers asked for (exported audio
  for the read-aloud accommodation). The browser's Read Aloud covers on-screen use, not exports.

## Consequences

- Installs that used "Generate Audio" before must add `tts.cloud_enabled: true` to keep it. The
  CHANGELOG lists this under Changed, and `config.yaml.example` documents the setting.
- The guard's pattern rules can flag ordinary lesson text, for example a constant written as
  `299792458` (see ADR 0001). Such a question is skipped and named; writing it as `299,792,458`
  or using Read Aloud gets around it without weakening the guard.
- The browser's Read Aloud button (`static/js/tts.js`, Web Speech API) is unchanged and is not
  covered by this ADR. QuizWeaver sends nothing for it, but some browsers offer cloud voices (for
  example Chrome's "Google" voices), which send the spoken text to the browser vendor. Limiting the
  voice list to on-device voices (`SpeechSynthesisVoice.localService`) is a separate follow-up.
- `src/tts_generator.py` is now checked with `mypy --strict` and removed from
  `untyped_calls_exclude` (ADR 0011).
