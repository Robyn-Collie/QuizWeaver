"""Write the REST API's OpenAPI document to docs/api/openapi.json.

Run after changing an endpoint or a service dataclass:

    python scripts/export_openapi.py

tests/test_api_v1.py fails if the committed file is stale.
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.web.api_spec import build_openapi  # noqa: E402


def main():
    path = os.path.join(ROOT, "docs", "api", "openapi.json")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(build_openapi(), f, indent=2)
        f.write("\n")
    print(f"[OK] Wrote {os.path.relpath(path, ROOT)}")


if __name__ == "__main__":
    main()
