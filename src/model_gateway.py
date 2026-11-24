"""Policy-routed model gateway.

Every language-model request names a *task* ("quiz_generation", "reteach",
...). Every model is reached through a *route*: a LiteLLM model string plus a
data-policy tag. The gateway checks two things before any request leaves the
machine:

1. **Data policy.** Routes are tagged ``local`` (nothing leaves the
   computer), ``zero-retention`` (a cloud provider contractually keeps
   nothing), or ``standard`` (an ordinary cloud API). Each task declares the
   least private route it may use. A route below that line is refused.
2. **Budget.** Each teacher has a monthly cap. Spending is recorded per
   teacher in the local database; once the cap is reached, cloud requests are
   refused until next month. Local and Mock routes cost nothing and are never
   blocked.

Routes come from ``model_routes.yaml`` (tracked defaults) or from
``llm.routes`` in ``config.yaml``. When a config only names a legacy
``llm.provider`` ("gemini", "anthropic", ...), the gateway builds an
equivalent route from ``PROVIDER_REGISTRY``, so existing configs keep working.

The privacy guard (ADR 0001) still runs first on every request; the gateway
sits behind it, inside ``LiteLLMProvider._generate``.
"""

from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

# --- Policy levels ---------------------------------------------------------------

POLICY_LOCAL = "local"
POLICY_ZERO_RETENTION = "zero-retention"
POLICY_STANDARD = "standard"

# Higher is more private.
POLICY_RANK = {POLICY_STANDARD: 1, POLICY_ZERO_RETENTION: 2, POLICY_LOCAL: 3}

POLICY_DESCRIPTIONS = {
    POLICY_LOCAL: "Runs on this computer or your own server. Nothing leaves your network.",
    POLICY_ZERO_RETENTION: "Cloud model under an agreement that the provider stores nothing and trains on nothing.",
    POLICY_STANDARD: "Ordinary cloud API. The provider's normal data terms apply.",
}

# --- Tasks -------------------------------------------------------------------------
# The least private route each request type may use. Teachers and districts
# can tighten these in config (``gateway.task_policies``) but never loosen them.

TASK_POLICIES: dict[str, str] = {
    "general": POLICY_STANDARD,
    "connection_test": POLICY_STANDARD,
    "ingestion": POLICY_STANDARD,
    "quiz_generation": POLICY_STANDARD,
    "critic": POLICY_STANDARD,
    "question_regen": POLICY_STANDARD,
    "variant": POLICY_STANDARD,
    "rubric": POLICY_STANDARD,
    "study": POLICY_STANDARD,
    "lesson_plan": POLICY_STANDARD,
    "exit_ticket": POLICY_STANDARD,
    "topics": POLICY_STANDARD,
    # Topic-level gap averages only, nothing per student. Districts that
    # treat any performance data as sensitive can tighten this in config.
    "reteach": POLICY_STANDARD,
    # Reserved for any feature that reads student work (essays, answers).
    # Principle 8: student work never reaches a cloud provider.
    "student_work": POLICY_LOCAL,
}

ROUTES_FILE = Path(__file__).resolve().parent.parent / "model_routes.yaml"


class GatewayError(Exception):
    """Base for gateway refusals. Subclassed as ProviderError in llm_provider."""


@dataclass
class Route:
    """One way to reach a model, and the data policy that applies to it."""

    name: str
    model: str  # LiteLLM model string, e.g. "gemini/gemini-2.5-flash"
    policy: str = POLICY_STANDARD
    api_base: str | None = None
    api_key_env: str | None = None
    api_key: str | None = None  # only from config.yaml/.env, never tracked files
    label: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_mock(self) -> bool:
        return self.model == "mock"

    @property
    def is_free(self) -> bool:
        return self.is_mock or self.policy == POLICY_LOCAL

    def resolved_api_key(self) -> str | None:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.getenv(self.api_key_env) or None
        return None


def _is_local_url(url: str | None) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local") or host.endswith(".localhost")


def validate_policy(policy: str) -> str:
    if policy not in POLICY_RANK:
        raise ValueError(f"Unknown data policy '{policy}'. Use one of: {', '.join(POLICY_RANK)}.")
    return policy


def policy_allows(route_policy: str, required: str) -> bool:
    """True if a route with *route_policy* is private enough for *required*."""
    return POLICY_RANK[route_policy] >= POLICY_RANK[required]


# --- Loading routes ----------------------------------------------------------------


def load_route_file(path: Path | None = None) -> dict[str, Any]:
    path = path or ROUTES_FILE
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _route_from_dict(name: str, data: dict[str, Any]) -> Route:
    known = {"model", "policy", "api_base", "api_key_env", "api_key", "label"}
    # A route's policy is a declaration by whoever edits the routes file. A
    # remote server (a home or district box) may be declared "local".
    policy = validate_policy(data.get("policy", POLICY_STANDARD))
    return Route(
        name=name,
        model=data["model"],
        policy=policy,
        api_base=data.get("api_base"),
        api_key_env=data.get("api_key_env"),
        api_key=data.get("api_key"),
        label=data.get("label", name),
        extra={k: v for k, v in data.items() if k not in known},
    )


def available_routes(config: dict | None) -> dict[str, Route]:
    """Named routes: tracked defaults first, then any in config.yaml."""
    routes: dict[str, Route] = {}
    for name, data in (load_route_file().get("routes") or {}).items():
        routes[name] = _route_from_dict(name, data)
    for name, data in (((config or {}).get("llm") or {}).get("routes") or {}).items():
        routes[name] = _route_from_dict(name, data)
    return routes


def legacy_route(config: dict | None, registry: dict[str, dict[str, Any]]) -> Route:
    """Build a route from a legacy ``llm.provider`` setting."""
    llm = (config or {}).get("llm") or {}
    provider = llm.get("provider", "mock")
    if provider == "mock":
        return Route(name="mock", model="mock", policy=POLICY_LOCAL, label="Mock (Development)")
    meta = registry.get(provider)
    if meta is None:
        raise ValueError(
            f"Unsupported provider: '{provider}'. Go to Settings to choose a supported provider "
            "(Gemini, Anthropic, OpenAI, Vertex AI, Ollama, or Mock)."
        )
    model_name = llm.get("model_name") or meta.get("default_model", "default")
    prefix = meta["litellm_prefix"]
    api_base = llm.get("base_url") or meta.get("default_base_url")
    policy = meta.get("policy", POLICY_STANDARD)
    # An OpenAI-compatible server on this machine (Ollama, LM Studio, vLLM) is local.
    if provider == "openai-compatible" and _is_local_url(api_base):
        policy = POLICY_LOCAL
    extra: dict[str, Any] = {}
    if meta.get("requires_config"):
        extra["vertex_project"] = llm.get("vertex_project_id")
        extra["vertex_location"] = llm.get("vertex_location")
    return Route(
        name=provider,
        model=f"{prefix}/{model_name}",
        policy=llm.get("policy", policy),
        api_base=api_base if meta.get("uses_base_url") else None,
        api_key_env=meta.get("env_var"),
        api_key=llm.get("api_key") or None,
        label=meta.get("label", provider),
        extra=extra,
    )


def required_policy(task: str, config: dict | None) -> str:
    """The least private route *task* may use, after any stricter config override."""
    base = TASK_POLICIES.get(task, TASK_POLICIES["general"])
    override = (((config or {}).get("gateway") or {}).get("task_policies") or {}).get(task)
    if override:
        validate_policy(override)
        if POLICY_RANK[override] > POLICY_RANK[base]:
            return override  # tighter is allowed; looser is ignored
    return base


# --- Teacher identity --------------------------------------------------------------

_current_teacher: contextvars.ContextVar[int | None] = contextvars.ContextVar("quizweaver_teacher", default=None)


def set_current_teacher(user_id: int | None) -> contextvars.Token:
    return _current_teacher.set(user_id)


def get_current_teacher() -> int | None:
    return _current_teacher.get()


# --- Budgets -----------------------------------------------------------------------


def monthly_cap(config: dict | None, teacher_id: int | None) -> float:
    """The teacher's monthly cap in USD. 0 means no cap.

    Per-teacher caps live in ``gateway.teacher_caps`` (keyed by user id);
    otherwise ``gateway.default_monthly_cap_usd``; otherwise the older
    ``llm.monthly_budget`` setting.
    """
    gw = (config or {}).get("gateway") or {}
    caps = gw.get("teacher_caps") or {}
    if teacher_id is not None and (teacher_id in caps or str(teacher_id) in caps):
        return float(caps.get(teacher_id, caps.get(str(teacher_id))))
    if "default_monthly_cap_usd" in gw:
        return float(gw["default_monthly_cap_usd"])
    return float(((config or {}).get("llm") or {}).get("monthly_budget", 0) or 0)


def _usage_engine(config: dict | None):
    db_path = ((config or {}).get("paths") or {}).get("database_file")
    database_url = os.environ.get("DATABASE_URL")
    if not database_url and (not db_path or not os.path.exists(db_path)):
        return None
    from src.database import get_engine

    return get_engine(db_path=db_path, url=database_url)


def month_spend(config: dict | None, teacher_id: int | None, now: datetime | None = None) -> float:
    """Total recorded spend for *teacher_id* this calendar month (USD)."""
    from sqlalchemy import func

    from src.database import GatewayUsage, get_session

    engine = _usage_engine(config)
    if engine is None:
        return 0.0
    now = now or datetime.utcnow()
    start = datetime(now.year, now.month, 1)
    session = get_session(engine)
    try:
        q = session.query(func.coalesce(func.sum(GatewayUsage.cost_usd), 0.0)).filter(GatewayUsage.created_at >= start)
        q = q.filter(GatewayUsage.user_id.is_(None) if teacher_id is None else GatewayUsage.user_id == teacher_id)
        return float(q.scalar() or 0.0)
    except Exception as exc:
        if "no such table" in str(exc).lower() or "does not exist" in str(exc).lower():
            return 0.0
        raise
    finally:
        session.close()
        engine.dispose()


def check_budget(config: dict | None, route: Route, teacher_id: int | None, estimated_cost: float = 0.0) -> None:
    """Raise BudgetExceededError if this request would go over the teacher's cap."""
    if route.is_free:
        return
    cap = monthly_cap(config, teacher_id)
    if cap <= 0:
        return
    spent = month_spend(config, teacher_id)
    if spent + estimated_cost > cap:
        from src.llm_provider import BudgetExceededError

        raise BudgetExceededError(spent=spent, cap=cap)


def record_usage(
    config: dict | None,
    route: Route,
    task: str,
    teacher_id: int | None,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    latency_ms: int,
) -> None:
    """Write one row to the local usage ledger. Silently skipped with no database."""
    from src.database import GatewayUsage, get_session

    engine = _usage_engine(config)
    if engine is None:
        return
    session = get_session(engine)
    try:
        session.add(
            GatewayUsage(
                user_id=teacher_id,
                route=route.name,
                model=route.model,
                policy=route.policy,
                task=task,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
            )
        )
        session.commit()
    except Exception as exc:
        session.rollback()
        if "no such table" not in str(exc).lower():
            raise
    finally:
        session.close()
        engine.dispose()
