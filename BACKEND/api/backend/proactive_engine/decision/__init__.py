"""Decision provider registry.

``DECISION_PROVIDER`` picks the implementation:
    typesafe | jev   -> TypeSafe Jev via the evaluate contract (default)
    laya             -> Laya via the same evaluate contract
    llm              -> lite LLM structured output
    off              -> disabled (router uses LLM fallback / heuristics)
    pkg.module:Class -> custom DecisionProvider subclass, constructed with DecisionSettings
"""
from __future__ import annotations

import importlib
from typing import Optional

from proactive_engine.config import DecisionSettings, load_decision_settings
from proactive_engine.decision.base import (
    DecisionOutcome,
    DecisionProvider,
    DecisionProviderError,
    DecisionQuestion,
)
from proactive_engine.decision.providers import (
    EVALUATE_PRESETS,
    DisabledProvider,
    EvaluateContractProvider,
    LLMDecisionProvider,
)

__all__ = [
    "DecisionOutcome",
    "DecisionProvider",
    "DecisionProviderError",
    "DecisionQuestion",
    "get_decision_provider",
    "get_fallback_provider",
]


def get_decision_provider(settings: Optional[DecisionSettings] = None) -> DecisionProvider:
    settings = settings or load_decision_settings()
    name = settings.provider
    if ":" in name:
        module_name, class_name = name.split(":", 1)
        cls = getattr(importlib.import_module(module_name), class_name)
        if not issubclass(cls, DecisionProvider):
            raise TypeError(f"{name} is not a DecisionProvider")
        return cls(settings)
    if name in EVALUATE_PRESETS:
        return EvaluateContractProvider(settings, preset=name)
    if name == "llm":
        return LLMDecisionProvider(settings)
    return DisabledProvider()


def get_fallback_provider(settings: Optional[DecisionSettings] = None) -> Optional[DecisionProvider]:
    settings = settings or load_decision_settings()
    if not settings.llm_fallback or settings.provider == "llm":
        return None
    return LLMDecisionProvider(settings)
