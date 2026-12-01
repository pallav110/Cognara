"""Built-in decision providers.

- ``EvaluateContractProvider``: any HTTP service speaking the typed evaluate
  contract (TypeSafe native ``/v1/systemone`` or an AI gateway ``/v1/evaluate``).
  Jev and Laya are presets of this class — only URL/model differ.
- ``LLMDecisionProvider``: lite LLM with structured output; used when no
  decision API is configured, or as the borderline tie-breaker.
- ``DisabledProvider``: always unavailable; the router falls back to LLM/heuristics.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from pydantic import BaseModel, Field

from proactive_engine.config import DecisionSettings
from proactive_engine.decision.base import (
    DecisionOutcome,
    DecisionProvider,
    DecisionProviderError,
    DecisionQuestion,
)

TYPESAFE_NATIVE_URL = "https://api.typesafe.ai/v1/systemone"
AI_GATEWAY_URL = "https://ai-gateway.vercel.sh/v1/evaluate"

# name -> (default gateway model, default native model)
EVALUATE_PRESETS: dict[str, tuple[str, str]] = {
    "typesafe": ("typesafe-ai/jev", "jev-latest"),
    "jev": ("typesafe-ai/jev", "jev-latest"),
    "laya": ("typesafe-ai/laya", "laya-latest"),
}


def _is_native_typesafe(url: str) -> bool:
    return "api.typesafe.ai" in url or url.rstrip("/").endswith("/systemone")


class EvaluateContractProvider(DecisionProvider):
    def __init__(self, settings: DecisionSettings, *, preset: str = "typesafe"):
        self.settings = settings
        self.name = preset
        self._preset = EVALUATE_PRESETS.get(preset, EVALUATE_PRESETS["typesafe"])

    @property
    def api_url(self) -> str:
        if self.settings.api_url:
            return self.settings.api_url.rstrip("/")
        return TYPESAFE_NATIVE_URL if self.name in {"typesafe", "jev"} else AI_GATEWAY_URL

    @property
    def model(self) -> str:
        if self.settings.model:
            return self.settings.model
        gateway_model, native_model = self._preset
        return native_model if _is_native_typesafe(self.api_url) else gateway_model

    def available(self) -> bool:
        return bool(self.settings.api_key)

    async def evaluate(
        self,
        state: dict[str, Any],
        questions: list[DecisionQuestion],
    ) -> DecisionOutcome:
        if not self.available():
            raise DecisionProviderError("missing_api_key")
        import httpx

        from document_intelligence.decision_model import (
            normalize_questions_for_gateway,
            parse_decision_response,
        )

        specs = {q.id: q.to_spec() for q in questions}
        payload = {
            "model": self.model,
            "state": state,
            "questions": normalize_questions_for_gateway(specs, api_url=self.api_url),
        }
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.settings.timeout_s) as client:
                resp = await client.post(
                    self.api_url,
                    headers={
                        "Authorization": f"Bearer {self.settings.api_key}",
                        "Content-Type": "application/json",
                    },
                    content=json.dumps(payload, default=str),
                )
                resp.raise_for_status()
                body = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise DecisionProviderError(f"{type(exc).__name__}: {str(exc)[:240]}") from exc
        if not isinstance(body, dict):
            raise DecisionProviderError("invalid_response_shape")
        parsed = parse_decision_response(body, specs)
        return DecisionOutcome(
            probabilities={qid: float(r.confidence) for qid, r in parsed.items()},
            provider=self.name,
            model=self.model,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
        )


class _LLMAnswer(BaseModel):
    id: str
    probability: float = Field(ge=0.0, le=1.0)


class _LLMAnswers(BaseModel):
    answers: list[_LLMAnswer]


class LLMDecisionProvider(DecisionProvider):
    name = "llm"

    def __init__(self, settings: Optional[DecisionSettings] = None):
        self.settings = settings

    def available(self) -> bool:
        return True

    async def evaluate(
        self,
        state: dict[str, Any],
        questions: list[DecisionQuestion],
    ) -> DecisionOutcome:
        from proactive_engine.llm_pool import get_engine_lite_llm

        lines = []
        for q in questions:
            line = f"- id={q.id}: {q.instructions}"
            if q.true_when:
                line += f" TRUE when: {q.true_when}."
            if q.false_when:
                line += f" FALSE when: {q.false_when}."
            lines.append(line)
        prompt = (
            "You are a routing classifier. For every question give the probability "
            "(0.0-1.0) that the answer is TRUE given the state. Be calibrated: use "
            "values near 0.5 only when genuinely unsure.\n\n"
            f"STATE:\n{json.dumps(state, default=str, ensure_ascii=False)[:6000]}\n\n"
            "QUESTIONS:\n" + "\n".join(lines)
        )
        t0 = time.perf_counter()
        try:
            llm = get_engine_lite_llm().with_structured_output(_LLMAnswers)
            result: _LLMAnswers = await llm.ainvoke(prompt)
        except Exception as exc:  # noqa: BLE001
            raise DecisionProviderError(f"{type(exc).__name__}: {str(exc)[:240]}") from exc
        wanted = {q.id for q in questions}
        probs = {a.id: float(a.probability) for a in result.answers if a.id in wanted}
        return DecisionOutcome(
            probabilities=probs,
            provider=self.name,
            model="lite-llm",
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
        )


class DisabledProvider(DecisionProvider):
    name = "off"

    def available(self) -> bool:
        return False

    async def evaluate(self, state, questions) -> DecisionOutcome:  # noqa: ANN001
        raise DecisionProviderError("decision_provider_disabled")
