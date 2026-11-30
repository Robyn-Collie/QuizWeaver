# QuizWeaver API quickstart

From a fresh copy of QuizWeaver to your first generated quiz over the REST API, in about five
minutes. Everything here uses **Mock mode**: no model provider, no API key, no cost.

The API is a thin layer over the same services the web UI and the CLI use (ADR 0003, ADR 0006),
so the same rules apply: every model request goes through the privacy guard and the
policy-routed gateway, a token only reaches its teacher's own class sections (and shared ones),
and generated quizzes are drafts for you to review.

Commands are shown for Windows PowerShell. On macOS or Linux use `.venv/bin/python` instead of
`.venv\Scripts\python`, and `cp` instead of `Copy-Item`.

## 1. Install

You need Python 3.10 or newer and [uv](https://docs.astral.sh/uv/) (or plain `pip`).

```powershell
uv venv .venv --python 3.12
uv pip install --python .venv -r requirements.lock --require-hashes
uv pip install --python .venv ./sdk/python
Copy-Item config.yaml.example config.yaml
```

`config.yaml` starts in Mock mode (`llm.provider: mock`).

## 2. Start QuizWeaver and create your account

```powershell
.venv\Scripts\python -c "import yaml; from src.web.app import create_app; create_app(yaml.safe_load(open('config.yaml'))).run(host='127.0.0.1', port=5000)"
```

(Teachers can double-click `run.bat` or `run.sh` instead.) Open <http://127.0.0.1:5000>. On a new
install it shows the first-time setup page: choose a username and password. Leave the server
running and open a second terminal in the same folder for the next steps.

## 3. Create an API token

In the web UI: **Settings > API tokens**, give the token a name, choose **Read and write**, and
press **Create token**. Or from the second terminal (use your username):

```powershell
.venv\Scripts\python main.py api-token create --user YOUR_USERNAME --name quickstart --scope write
```

Copy the `qw_...` token. QuizWeaver keeps only a fingerprint of it and cannot show it again.
Put it in an environment variable for this terminal:

```powershell
$env:QUIZWEAVER_TOKEN = "qw_paste_your_token_here"
```

A **read** token can look things up; a **write** token can also create classes and generate
quizzes. Revoke a token any time in Settings or with `api-token revoke --user ... --id N`.

## 4. Generate a quiz with the Python SDK

Save this as `first_quiz.py`:

```python
import os

from quizweaver_client import QuizWeaverClient

qw = QuizWeaverClient("http://127.0.0.1:5000", token=os.environ["QUIZWEAVER_TOKEN"])
print("Signed in as", qw.me()["username"])

period = qw.create_class("Period 3", grade_level="8th Grade", subject="Science")
quiz = qw.generate_quiz(
    period["id"],
    num_questions=5,
    topics="photosynthesis, cell respiration",
    cognitive_framework="blooms",
    cognitive_distribution={"1": 2, "2": 2, "3": 1},  # Bloom's level -> number of questions
)

print(f"Quiz {quiz['id']}: {quiz['title']} ({quiz['status']})")
for number, question in enumerate(quiz["questions"], start=1):
    print(f"{number}. [{question['type']}] {question['text']}")

levels = qw.cognitive_distribution(quiz["id"])
print("Bloom's:", {level["name"]: level["count"] for level in levels["blooms"]})

filename, content = qw.export_quiz(quiz["id"], "docx")
with open(filename, "wb") as f:
    f.write(content)
print("Saved", filename)
```

Run it:

```powershell
.venv\Scripts\python first_quiz.py
```

You should see your username, a quiz with Mock questions (Mock's canned questions do not follow
the requested count exactly; a real model does), a Bloom's count and a saved Word file.
Open <http://127.0.0.1:5000/quizzes> to review and edit the quiz in the web UI: the API and the UI
share one database.

## 5. Without the SDK

Any HTTP client works. With `curl` (on Windows use `curl.exe`):

```powershell
curl.exe -H "Authorization: Bearer $env:QUIZWEAVER_TOKEN" http://127.0.0.1:5000/api/v1/quizzes
```

The full contract is [openapi.json](openapi.json) (also served at `/api/v1/openapi.json`; load
it into any OpenAPI viewer). Errors come back as
`{"error": {"code": "...", "message": "..."}}`, with a message you can show a teacher. Codes
include `invalid_request` (400), `unauthorized` (401), `forbidden` and `route_policy` (403),
`not_found` (404, also for another teacher's class), and `budget_exceeded` (429).

## What next

- `POST /api/v1/privacy/preview` shows what the privacy guard would send for some text.
- `GET /api/v1/standards/search?q=...`, `POST /api/v1/tools/readability` and
  `GET /api/v1/question-bank` are deterministic: no model is called.
- To use a real model, choose a provider or route in **Settings** (see ADR 0002). Each call's
  cost counts against your monthly cap, and anything that reads student work stays on local models.
