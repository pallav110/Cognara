"""Provider-neutral typed decision contract.

The engine only ever asks calibrated yes/no questions and reads back one
probability per question. Any provider that can do that (TypeSafe Jev, Laya,
an LLM) plugs in behind ``DecisionProvider``.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class DecisionQuestion:
    id: str
    instructions: str
    true_when: str = ""
    false_when: str = ""

    def to_spec(self) -> dict[str, Any]:
        spec: dict[str, Any] = {"type": "boolean", "instructions": self.instructions}
        if self.true_when or self.false_when:
            spec["criteria"] = {"true": self.true_when, "false": self.false_when}
        return spec


@dataclass
class DecisionOutcome:
    probabilities: dict[str, float]
    provider: str
    model: str = ""
    latency_ms: float = 0.0
    error: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.probabilities)


class DecisionProviderError(Exception):
    pass


class DecisionProvider(ABC):
    name: str = "base"

    @abstractmethod
    def available(self) -> bool:
        """True when the provider is configured well enough to be called."""

    @abstractmethod
    async def evaluate(
        self,
        state: dict[str, Any],
        questions: list[DecisionQuestion],
    ) -> DecisionOutcome:
        """Return one probability in [0, 1] per question id. Raise DecisionProviderError on failure."""
