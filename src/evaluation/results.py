"""Storing results, baselines and the regression gate.

Results are versioned JSON files, one per run:

    evals/results/<set>/v<N>/<route>/<YYYY-MM-DD>_<prompt-hash>[_<model>].json

Baselines are small JSON files holding the aggregate metrics a run must not
fall below:

    evals/baselines/<set>/v<N>/<route>.json

Why files and not a database table: see docs/adr/0005-evaluation-harness.md.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.evaluation.checks import DETERMINISTIC_METRICS
from src.evaluation.sets import REPO_ROOT

RESULTS_DIR = REPO_ROOT / "evals" / "results"
BASELINES_DIR = REPO_ROOT / "evals" / "baselines"

# A metric may fall by at most this much (absolute, on the 0-1 scale) below
# its baseline before the gate fails. Mock runs are seeded and repeat
# exactly, so for them any drop is a real change in code or prompts.
DEFAULT_TOLERANCE = 0.05


def _slug(text: str) -> str:
    """A safe file or folder name: letters, digits, single dots and dashes."""
    slug = re.sub(r"[^A-Za-z0-9.]+", "-", str(text))
    slug = re.sub(r"\.{2,}", ".", slug).strip("-.").lower()[:60].strip("-.")
    return slug or "unnamed"


def result_path(result: dict[str, Any], results_dir: Path | None = None) -> Path:
    """A new, unused path for *result*."""
    results_dir = results_dir or RESULTS_DIR
    s = result["set"]
    route = result["route"]
    folder = results_dir / s["name"] / f"v{s['version']}" / _slug(route["name"])
    date = result["started_at"][:10]
    stem = f"{date}_{result['prompt_version']['hash'][:8]}"
    if route["name"] != "mock":
        stem += "_" + _slug(route["model"].split("/", 1)[-1])
    path = folder / f"{stem}.json"
    n = 2
    while path.exists():
        path = folder / f"{stem}-{n}.json"
        n += 1
    return path


def save_result(result: dict[str, Any], path: Path | None = None, results_dir: Path | None = None) -> Path:
    path = Path(path) if path else result_path(result, results_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, indent=2, ensure_ascii=False, sort_keys=False)
        f.write("\n")
    return path


def load_result(path: str | Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if "metrics" not in data or "set" not in data:
        raise ValueError(f"{path} is not an eval result file.")
    return data


def list_results(set_name: str | None = None, results_dir: Path | None = None) -> list[Path]:
    results_dir = results_dir or RESULTS_DIR
    root = results_dir / set_name if set_name else results_dir
    return sorted(root.rglob("*.json")) if root.exists() else []


def baseline_path(set_name: str, version: int, route: str, baselines_dir: Path | None = None) -> Path:
    return (baselines_dir or BASELINES_DIR) / set_name / f"v{version}" / f"{_slug(route)}.json"


def make_baseline(result: dict[str, Any], tolerance: float = DEFAULT_TOLERANCE, source: str | None = None) -> dict:
    """The deterministic metrics of *result*, as a baseline record. Only a complete run qualifies."""
    s = result["set"]
    if result.get("aborted") or not s.get("cases_run") or s.get("cases_run") != s.get("cases_total"):
        raise ValueError("Only a complete run can become a baseline.")
    return {
        "set": result["set"]["name"],
        "version": result["set"]["version"],
        "set_hash": result["set"]["hash"],
        "route": result["route"]["name"],
        "model": result["route"]["model"],
        "prompt_version": result["prompt_version"]["hash"],
        "created": datetime.now(timezone.utc).date().isoformat(),
        "source_result": source,
        "tolerance": tolerance,
        "tolerance_rule": "The gate fails if any metric falls more than `tolerance` below its baseline value.",
        "metrics": {m: result["metrics"][m] for m in DETERMINISTIC_METRICS},
    }


def write_baseline(
    result: dict[str, Any],
    tolerance: float = DEFAULT_TOLERANCE,
    source: str | None = None,
    baselines_dir: Path | None = None,
) -> Path:
    path = baseline_path(result["set"]["name"], result["set"]["version"], result["route"]["name"], baselines_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(make_baseline(result, tolerance, source), f, indent=2)
        f.write("\n")
    return path


def baselined_sets(route: str, baselines_dir: Path | None = None) -> list[tuple[str, int]]:
    """(set name, version) for every committed baseline on *route*."""
    root = baselines_dir or BASELINES_DIR
    found = []
    for path in sorted(root.glob(f"*/v*/{_slug(route)}.json")) if root.exists() else []:
        m = re.fullmatch(r"v(\d+)", path.parent.name)
        if m:
            found.append((path.parent.parent.name, int(m.group(1))))
    return found


def load_baseline(set_name: str, version: int, route: str, baselines_dir: Path | None = None) -> dict | None:
    path = baseline_path(set_name, version, route, baselines_dir)
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def compare_metrics(before: dict[str, float], after: dict[str, float]) -> list[dict[str, Any]]:
    """One row per metric present in either run, with the change."""
    rows = []
    names = [m for m in DETERMINISTIC_METRICS if m in before or m in after]
    names += sorted((set(before) | set(after)) - set(names))
    for m in names:
        a, b = before.get(m), after.get(m)
        delta = None if a is None or b is None else round(b - a, 4)
        rows.append({"metric": m, "before": a, "after": b, "delta": delta})
    return rows


def gate(result: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """Check *result* against *baseline*.

    Returns ``{"passed": bool, "regressions": [...], "problems": [...], "notes": [...]}``.
    A regression is a deterministic metric that fell more than the tolerance.
    A problem is a mismatch that makes the comparison meaningless (another
    set version or changed set content); problems fail the gate too.
    A changed prompt is only a note: catching the effect of prompt changes is
    what the gate is for.
    """
    tolerance = float(baseline.get("tolerance", DEFAULT_TOLERANCE))
    problems, notes, regressions = [], [], []
    s = result["set"]
    if s["name"] != baseline["set"] or int(s["version"]) != int(baseline["version"]):
        problems.append(
            f"Baseline is for {baseline['set']}@v{baseline['version']}, run is {s['name']}@v{s['version']}."
        )
    if s["hash"] != baseline.get("set_hash"):
        problems.append("The eval set's content changed since the baseline. Publish a new set version instead.")
    if not s.get("cases_run") or s.get("cases_run") != s.get("cases_total"):
        problems.append(f"Only {s.get('cases_run')} of {s.get('cases_total')} cases ran; the gate needs a full run.")
    if result.get("aborted"):
        problems.append(result["aborted"])
    if result["route"]["name"] != baseline["route"]:
        problems.append(f"Baseline route is {baseline['route']}, run used {result['route']['name']}.")
    if result["prompt_version"]["hash"] != baseline.get("prompt_version"):
        notes.append(
            f"Prompts changed since the baseline ({baseline.get('prompt_version')} -> "
            f"{result['prompt_version']['hash']}). If the new scores are intended, refresh the baseline."
        )
    errors = [c["id"] for c in result.get("cases", []) if c.get("error")]
    if errors:
        problems.append(f"{len(errors)} case(s) failed to run: {', '.join(errors[:5])}.")
    missing = [m for m in DETERMINISTIC_METRICS if m not in baseline.get("metrics", {})]
    if missing:
        problems.append(f"The baseline has no value for {', '.join(missing)}. Refresh the baseline.")
    for m, base_value in baseline.get("metrics", {}).items():
        current = result["metrics"].get(m)
        if current is None:
            problems.append(f"Metric {m} is missing from the run.")
        elif not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (base_value, current)):
            problems.append(f"Metric {m} is not a number ({base_value!r} vs {current!r}).")
        elif base_value - current > tolerance + 1e-9:
            regressions.append(
                {"metric": m, "baseline": base_value, "current": current, "drop": round(base_value - current, 4)}
            )
    return {
        "passed": not problems and not regressions,
        "regressions": regressions,
        "problems": problems,
        "notes": notes,
    }
