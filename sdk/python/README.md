# quizweaver-client

A small, typed Python client for QuizWeaver's REST API (`/api/v1`). Standard library only.

```bash
pip install ./sdk/python
```

```python
from quizweaver_client import QuizWeaverClient

qw = QuizWeaverClient("http://127.0.0.1:5000", token="qw_...")
print(qw.me())
```

Start with [docs/api/QUICKSTART.md](../../docs/api/QUICKSTART.md). The full contract is
[docs/api/openapi.json](../../docs/api/openapi.json); the design is in
[ADR 0006](../../docs/adr/0006-public-api.md).

Tests run against the QuizWeaver Flask app in-process, from the repository root:

```bash
.venv/Scripts/python -m pytest sdk/python/tests -q    # Windows
.venv/bin/python -m pytest sdk/python/tests -q        # macOS/Linux
```
