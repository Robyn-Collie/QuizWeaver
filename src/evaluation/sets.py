"""Versioned eval sets: ``evals/sets/<name>/v<N>/set.yaml``.

A published version is never edited. To change a set, copy it to the next
version, so every stored result keeps pointing at the exact cases it ran on.
The set's hash (of its parsed content, so line endings don't matter) is
stored with every result as a second guard.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SETS_DIR = REPO_ROOT / "evals" / "sets"
STANDARDS_DIR = REPO_ROOT / "data"

CASE_FIELDS = (
    "grade_level",
    "grade_band",
    "num_questions",
    "question_types",
    "difficulty",
    "cognitive_framework",
    "cognitive_distribution",
)


class EvalSetError(ValueError):
    """An eval set is missing, malformed or refers to something that does not exist."""


@dataclass
class EvalCase:
    """One passage plus what a good quiz on it should look like."""

    id: str
    title: str
    passage: str
    standards: list[str]
    coverage_keywords: dict[str, list[str]]
    source: dict[str, Any]
    grade_level: str = "7th Grade"
    grade_band: str = "6-8"
    num_questions: int = 4
    question_types: list[str] = field(default_factory=lambda: ["mc", "tf", "short_answer"])
    difficulty: int = 3
    cognitive_framework: str | None = None
    cognitive_distribution: dict[int, int] | None = None


@dataclass
class EvalSet:
    name: str
    version: int
    title: str
    description: str
    standard_set: str
    cases: list[EvalCase]
    path: Path
    content_hash: str
    standards: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.name}@v{self.version}"


def _versions(name: str, sets_dir: Path) -> list[int]:
    folder = sets_dir / name
    if not folder.is_dir():
        return []
    found = []
    for child in folder.iterdir():
        m = re.fullmatch(r"v(\d+)", child.name)
        if m and (child / "set.yaml").exists():
            found.append(int(m.group(1)))
    return sorted(found)


def list_sets(sets_dir: Path | None = None) -> list[dict[str, Any]]:
    """Every set name with its available versions."""
    sets_dir = sets_dir or SETS_DIR
    if not sets_dir.is_dir():
        return []
    out = []
    for child in sorted(sets_dir.iterdir()):
        versions = _versions(child.name, sets_dir)
        if versions:
            out.append({"name": child.name, "versions": versions, "latest": versions[-1]})
    return out


def _canonical(value: Any) -> Any:
    """Plain JSON types with string keys, so dates and int keys hash the same everywhere."""
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def content_hash(data: Any) -> str:
    canonical = json.dumps(_canonical(data), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def load_standards(standard_set: str, data_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Standards from ``data/<set>_standards.json``, keyed by code."""
    path = (data_dir or STANDARDS_DIR) / f"{standard_set}_standards.json"
    if not path.exists():
        raise EvalSetError(f"Unknown standard set '{standard_set}': {path.name} not found in data/.")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("standards", data) if isinstance(data, dict) else data
    return {s["code"]: s for s in items}


def load_set(name: str, version: int | None = None, sets_dir: Path | None = None) -> EvalSet:
    """Load and check an eval set. *version* defaults to the latest."""
    sets_dir = sets_dir or SETS_DIR
    versions = _versions(name, sets_dir)
    if not versions:
        known = ", ".join(s["name"] for s in list_sets(sets_dir)) or "none"
        raise EvalSetError(f"No eval set named '{name}'. Available: {known}.")
    version = versions[-1] if version is None else int(version)
    if version not in versions:
        raise EvalSetError(f"Eval set '{name}' has no v{version}. Available: {versions}.")
    path = sets_dir / name / f"v{version}" / "set.yaml"
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise EvalSetError(f"{path}: expected a mapping with a 'cases' list.")
    if raw.get("name") != name or str(raw.get("version")) != str(version):
        raise EvalSetError(f"{path}: name/version inside the file must be '{name}' and {version}.")
    defaults = raw.get("defaults") or {}
    standard_set = raw.get("standard_set", "")
    standards = load_standards(standard_set) if standard_set else {}

    cases = []
    seen = set()
    for i, c in enumerate(raw["cases"]):
        if not isinstance(c, dict):
            raise EvalSetError(f"{path}: case {i} is not a mapping.")
        cid = c.get("id")
        if not cid or cid in seen:
            raise EvalSetError(f"{path}: case {i} has a missing or repeated id.")
        seen.add(cid)
        if not str(c.get("passage", "")).strip():
            raise EvalSetError(f"{path}: case '{cid}' has no passage.")
        src = c.get("source") or {}
        for key in ("url", "licence"):
            if not src.get(key):
                raise EvalSetError(f"{path}: case '{cid}' must record source.{key}.")
        codes = list(c.get("standards") or [])
        missing = [code for code in codes if standards and code not in standards]
        if missing:
            raise EvalSetError(f"{path}: case '{cid}' names standards not in {standard_set}: {missing}.")
        keywords = c.get("coverage_keywords") or {}
        without = [code for code in codes if not keywords.get(code)]
        if without:
            raise EvalSetError(f"{path}: case '{cid}' needs coverage_keywords for {without}.")
        merged = copy.deepcopy(
            {k: c.get(k, defaults.get(k)) for k in CASE_FIELDS if c.get(k, defaults.get(k)) is not None}
        )
        framework = merged.get("cognitive_framework")
        if framework is not None and str(framework).lower() not in ("blooms", "dok"):
            raise EvalSetError(f"{path}: case '{cid}' has unknown cognitive_framework '{framework}'.")
        if merged.get("cognitive_distribution"):
            merged["cognitive_distribution"] = {int(k): v for k, v in merged["cognitive_distribution"].items()}
        cases.append(
            EvalCase(
                id=cid,
                title=c.get("title", cid),
                passage=str(c["passage"]).strip(),
                standards=codes,
                coverage_keywords=c.get("coverage_keywords") or {},
                source=src,
                **merged,
            )
        )
    if not cases:
        raise EvalSetError(f"{path}: the set has no cases.")

    return EvalSet(
        name=name,
        version=version,
        title=raw.get("title", name),
        description=raw.get("description", ""),
        standard_set=standard_set,
        cases=cases,
        path=path,
        content_hash=content_hash(raw),
        standards=standards,
    )
