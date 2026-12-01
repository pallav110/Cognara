"""Proactive Engine settings.

Every knob is an env var so switching the decision provider (Jev → Laya →
plain LLM) or tuning thresholds is a deploy-time change, not a code change.
Legacy ``DOC_INTEL_DECISION_*`` / ``DOC_INTEL_JEV_*`` names are honoured as
fallbacks so existing server .env files keep working.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional


def _env(*names: str, default: Optional[str] = None) -> Optional[str]:
    for name in names:
        value = os.environ.get(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return default


def _env_float(*names: str, default: float) -> float:
    raw = _env(*names)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(*names: str, default: int) -> int:
    raw = _env(*names)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(*names: str, default: bool) -> bool:
    raw = _env(*names)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "live"}


def _env_list(*names: str) -> list[str]:
    raw = _env(*names) or ""
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class DecisionSettings:
    # typesafe | laya | llm | off | "package.module:ClassName"
    provider: str
    api_url: Optional[str]
    model: Optional[str]
    api_key: Optional[str]
    timeout_s: float
    # Calibrated probability at/above which a boolean decision is "yes".
    threshold: float
    # Band around threshold where the router asks the LLM fallback instead.
    borderline_margin: float
    llm_fallback: bool


@dataclass(frozen=True)
class EngineSettings:
    enabled: bool
    decision: DecisionSettings
    lite_model: str
    openai_api_keys: list[str] = field(default_factory=list)
    llm_timeout_s: float = 30.0
    branch_timeout_s: float = 180.0
    max_parallel_branches: int = 4
    max_subquestions: int = 4
    max_clarifications_per_turn: int = 1
    memory_match_threshold: float = 0.55
    memory_max_entries: int = 200
    doc_enrichment_enabled: bool = True
    doc_enrichment_max_chunks: int = 12
    spice_health_ttl_s: float = 15.0
    upload_max_files: int = 10
    expose_route_debug: bool = True


def load_decision_settings() -> DecisionSettings:
    provider = _env("DECISION_PROVIDER", default="typesafe") or "typesafe"
    return DecisionSettings(
        provider=provider if ":" in provider else provider.lower(),
        api_url=_env("DECISION_API_URL", "DOC_INTEL_DECISION_API_URL", "DOC_INTEL_JEV_API_URL"),
        model=_env("DECISION_MODEL", "DOC_INTEL_DECISION_MODEL", "DOC_INTEL_JEV_MODEL"),
        api_key=_env(
            "DECISION_API_KEY",
            "AI_GATEWAY_API_KEY",
            "TYPESAFE_API_KEY",
            "VERCEL_AI_GATEWAY_API_KEY",
            "JEV_API_KEY",
        ),
        timeout_s=_env_float(
            "DECISION_TIMEOUT_S", "DOC_INTEL_DECISION_TIMEOUT_S", "DOC_INTEL_JEV_TIMEOUT_S", default=8.0
        ),
        threshold=_env_float("DECISION_ROUTE_THRESHOLD", default=0.5),
        borderline_margin=_env_float("DECISION_BORDERLINE_MARGIN", default=0.12),
        llm_fallback=_env_bool("DECISION_LLM_FALLBACK", default=True),
    )


def load_engine_settings() -> EngineSettings:
    return EngineSettings(
        enabled=_env_bool("PROACTIVE_ENGINE_ENABLED", default=True),
        decision=load_decision_settings(),
        lite_model=_env("ENGINE_LITE_MODEL", default="gpt-5.6-luna") or "gpt-5.6-luna",
        openai_api_keys=_env_list("ENGINE_OPENAI_API_KEYS"),
        llm_timeout_s=_env_float("ENGINE_LLM_TIMEOUT_S", default=30.0),
        branch_timeout_s=_env_float("ENGINE_BRANCH_TIMEOUT_S", default=180.0),
        max_parallel_branches=_env_int("ENGINE_MAX_PARALLEL_BRANCHES", default=4),
        max_subquestions=_env_int("ENGINE_MAX_SUBQUESTIONS", default=4),
        max_clarifications_per_turn=_env_int("ENGINE_MAX_CLARIFICATIONS_PER_TURN", default=1),
        memory_match_threshold=_env_float("ENGINE_MEMORY_MATCH_THRESHOLD", default=0.55),
        memory_max_entries=_env_int("ENGINE_MEMORY_MAX_ENTRIES", default=200),
        doc_enrichment_enabled=_env_bool("DOC_INTEL_ENRICHMENT_ENABLED", default=True),
        doc_enrichment_max_chunks=_env_int("DOC_INTEL_ENRICHMENT_MAX_CHUNKS", default=12),
        spice_health_ttl_s=_env_float("SPICE_HEALTH_TTL_S", default=15.0),
        upload_max_files=_env_int("ENGINE_UPLOAD_MAX_FILES", default=10),
        expose_route_debug=_env_bool("ENGINE_EXPOSE_ROUTE_DEBUG", default=True),
    )


def get_engine_settings() -> EngineSettings:
    # Read per call: cheap, and lets ops flip env + reload without code edits.
    return load_engine_settings()
