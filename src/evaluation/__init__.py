"""QuizWeaver's evaluation harness.

Deterministic first, critic second: see docs/adr/0005-evaluation-harness.md.

The checks are pure functions so other tools (such as a side-by-side model
comparison) can import them without running anything::

    from src.evaluation import score_quiz, load_set
"""

from src.evaluation.checks import DETERMINISTIC_METRICS, HARD_METRICS, SOFT_METRICS, CaseScore, score_quiz
from src.evaluation.results import compare_metrics, gate, load_baseline, load_result, save_result, write_baseline
from src.evaluation.runner import EVAL_TASK, build_config, prompt_version, run_eval
from src.evaluation.sets import EvalCase, EvalSet, EvalSetError, list_sets, load_set

__all__ = [
    "DETERMINISTIC_METRICS",
    "EVAL_TASK",
    "HARD_METRICS",
    "SOFT_METRICS",
    "CaseScore",
    "EvalCase",
    "EvalSet",
    "EvalSetError",
    "build_config",
    "compare_metrics",
    "gate",
    "list_sets",
    "load_baseline",
    "load_result",
    "load_set",
    "prompt_version",
    "run_eval",
    "save_result",
    "score_quiz",
    "write_baseline",
]
