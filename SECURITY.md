# Security policy

## Reporting a vulnerability

Please report security problems privately through GitHub's private vulnerability reporting:

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability**.
3. Describe the problem, the affected version or commit, and the steps to reproduce it.

Please don't open a public issue, discussion or pull request for a vulnerability until a fix is
available.

Include only synthetic data in a report. Never send real student names, work or scores, even to
show a leak.

## What counts

Anything that breaks QuizWeaver's promises to teachers and students is in scope, for example:

- text that reaches a model provider without passing the privacy guard, or a roster name or
  never-send term that survives redaction
- a way around the gateway's data policy, such as student work reaching a non-local route, or a way
  around a teacher's budget cap
- one teacher reading or changing another teacher's class sections, quizzes or results, through the
  web UI, the REST API or the MCP server
- an MCP tool that can mint credentials, skip write confirmation, or reach a service that is not in
  the exposed list
- the usual web problems: authentication or session flaws, CSRF, injection, open redirects, unsafe
  file uploads, and secret leakage

## Known limitations

These are already known and tracked, so they don't need a report:

- Server-side quiz audio (gTTS) sends question text to Google's speech service. Since ADR 0012
  it is off unless `tts.cloud_enabled: true` is set, every question passes the privacy guard first
  (failing closed if the roster cannot be read), and a question the guard would change is skipped,
  not sent. A way to get a roster name or never-send term to the speech service is worth reporting.
- The browser's Read Aloud button uses the Web Speech API. QuizWeaver sends nothing for it, but a
  browser may use a cloud voice that sends the spoken text to the browser vendor.
- The privacy guard is deterministic. It catches roster names, the never-send list and common
  patterns, not every possible identifier, such as a nickname that is not on the roster. The
  trade-offs are in `docs/adr/0001-privacy-guard.md`.

A way to get a roster name or never-send term past the guard is still worth reporting.

## Supported versions

Only the latest release and `main` get security fixes.

## What to expect

This is a small open-source project maintained by Robyn Collie. You should get an acknowledgement
within a week. Fixes are released as soon as they are ready, and reporters are credited in the
changelog unless they ask not to be.
