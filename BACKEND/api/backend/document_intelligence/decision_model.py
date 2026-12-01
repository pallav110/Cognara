"""Generic typed decision-model client — no task-specific schemas."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from document_intelligence.observability import _preview_text, log_decision

logger = logging.getLogger(__name__)

EvaluateFn = Callable[[Any, dict[str, Any]], dict[str, "DecisionResult"]]


class DecisionModelError(Exception):
    """Decision-model call failed; callers should fall back to legacy logic."""


@dataclass
class DecisionResult:
    value: bool | str | float | list[str]
    confidence: float
    raw: dict[str, Any]


def _api_key() -> Optional[str]:
    # `JEV_API_KEY` is the current name for the key: it is what the
    # superadmin runtime settings store and what the container is
    # configured with. The legacy names are still accepted.
    #
    # It was missing here, so this module reported "missing_api_key" and
    # every decision-model call from the document-intelligence path fell
    # back to the offline heuristic -- while the Proactive Engine's own
    # decision client (proactive_engine/config.py) found the same key
    # under the same name. The two clients must read the same env.
    return (
        os.environ.get("DECISION_API_KEY")
        or os.environ.get("AI_GATEWAY_API_KEY")
        or os.environ.get("TYPESAFE_API_KEY")
        or os.environ.get("VERCEL_AI_GATEWAY_API_KEY")
        or os.environ.get("JEV_API_KEY")
    )


def _explicit_api_url() -> Optional[str]:
    raw = (
        os.environ.get("DECISION_API_URL")
        or os.environ.get("DOC_INTEL_DECISION_API_URL")
        or os.environ.get("DOC_INTEL_JEV_API_URL")
    )
    return raw.rstrip("/") if raw else None


def _uses_typesafe_native_api(url: str) -> bool:
    return "api.typesafe.ai" in url or url.rstrip("/").endswith("/systemone")


def decision_api_url() -> str:
    explicit = _explicit_api_url()
    if explicit:
        return explicit
    if _api_key() and not (
        os.environ.get("AI_GATEWAY_API_KEY")
        or os.environ.get("VERCEL_AI_GATEWAY_API_KEY")
    ):
        return "https://api.typesafe.ai/v1/systemone"
    return "https://ai-gateway.vercel.sh/v1/evaluate"


def decision_model_id() -> str:
    explicit = (
        os.environ.get("DECISION_MODEL")
        or os.environ.get("DOC_INTEL_DECISION_MODEL")
        or os.environ.get("DOC_INTEL_JEV_MODEL")
    )
    if explicit:
        return explicit
    if _uses_typesafe_native_api(decision_api_url()):
        return "jev-latest"
    return "typesafe-ai/jev"


def jev_api_url() -> str:
    return decision_api_url()


def jev_model_id() -> str:
    return decision_model_id()


def _extract_probability(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    if isinstance(raw, (int, float)):
        return float(max(0.0, min(1.0, raw)))
    if isinstance(raw, dict):
        for key in ("probability", "noul", "value", "score"):
            val = raw.get(key)
            if val is not None:
                return float(max(0.0, min(1.0, float(val))))
    return 0.0


def normalize_questions_for_gateway(
    questions: dict[str, Any],
    *,
    api_url: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """Map internal question specs to the configured evaluate API shape."""
    endpoint = api_url or decision_api_url()
    native_typesafe = _uses_typesafe_native_api(endpoint)
    out: dict[str, dict[str, Any]] = {}
    for qid, qspec in questions.items():
        spec = dict(qspec or {})
        qtype = str(spec.get("type") or "boolean").lower()
        if qtype == "choice" and "criteria" not in spec and "options" in spec:
            options = spec.pop("options")
            spec["criteria"] = {
                str(opt): f"Select when the state matches: {opt}"
                for opt in options
            }
        if native_typesafe and qtype == "boolean":
            spec["type"] = "noul"
        out[qid] = spec
    return out


def _extract_choice(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        for key in ("choice", "value", "answer"):
            val = raw.get(key)
            if val is not None:
                return str(val).strip()
    return str(raw).strip()


def _choice_confidence(
    body: dict[str, Any],
    question_id: str,
    raw_ans: Any = None,
) -> float:
    if isinstance(raw_ans, dict) and raw_ans.get("confidence") is not None:
        try:
            return float(raw_ans["confidence"])
        except (TypeError, ValueError):
            pass
    meta = body.get("providerMetadata") or body.get("provider_metadata") or {}
    typesafe = meta.get("typesafe") or {}
    confidence = typesafe.get("confidence") or {}
    if isinstance(confidence, dict) and question_id in confidence:
        try:
            return float(confidence[question_id])
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def parse_decision_response(
    body: dict[str, Any],
    questions: dict[str, Any],
) -> dict[str, DecisionResult]:
    answers = body.get("answers") or {}
    out: dict[str, DecisionResult] = {}
    for qid, qspec in questions.items():
        raw_ans = answers.get(qid)
        qtype = str((qspec or {}).get("type") or "boolean").lower()
        if qtype == "boolean":
            prob = _extract_probability(raw_ans)
            out[qid] = DecisionResult(
                value=prob,
                confidence=prob,
                raw={"answer": raw_ans},
            )
        elif qtype == "choice":
            choice = _extract_choice(raw_ans)
            conf = _choice_confidence(body, qid, raw_ans)
            if conf <= 0.0:
                conf = _extract_probability(raw_ans)
            out[qid] = DecisionResult(
                value=choice,
                confidence=conf,
                raw={"answer": raw_ans},
            )
        elif qtype == "score":
            score = _extract_probability(raw_ans)
            out[qid] = DecisionResult(
                value=score,
                confidence=_choice_confidence(body, qid) or score,
                raw={"answer": raw_ans},
            )
        else:
            out[qid] = DecisionResult(
                value=str(raw_ans),
                confidence=0.0,
                raw={"answer": raw_ans},
            )
    return out


def parse_jev_response(
    body: dict[str, Any],
    questions: dict[str, Any],
) -> dict[str, DecisionResult]:
    return parse_decision_response(body, questions)


def _http_evaluate(
    state: Any,
    questions: dict[str, Any],
    *,
    timeout_s: float,
) -> dict[str, DecisionResult]:
    key = _api_key()
    if not key:
        raise DecisionModelError("missing_api_key")

    api_url = decision_api_url()
    model_id = decision_model_id()
    question_ids = ",".join(sorted(questions.keys()))
    query_preview = _preview_text(
        state.get("query", "") if isinstance(state, dict) else str(state)[:96]
    )
    payload = {
        "model": model_id,
        "state": state,
        "questions": normalize_questions_for_gateway(questions, api_url=api_url),
    }
    log_decision(
        "api_call_start",
        api_url=api_url,
        model=model_id,
        questions=question_ids,
        query=query_preview,
        timeout_s=timeout_s,
    )
    try:
        import httpx
    except ImportError as exc:
        log_decision("api_call_error", reason="httpx_not_installed", query=query_preview)
        raise DecisionModelError("httpx_not_installed") from exc

    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(
                api_url,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                content=json.dumps(payload),
            )
            resp.raise_for_status()
            body = resp.json()
    except Exception as exc:  # noqa: BLE001
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        log_decision(
            "api_call_error",
            query=query_preview,
            questions=question_ids,
            latency_ms=latency_ms,
            error=str(exc)[:300],
        )
        raise DecisionModelError(str(exc)[:300]) from exc

    if not isinstance(body, dict):
        log_decision("api_call_error", reason="invalid_response_shape", query=query_preview)
        raise DecisionModelError("invalid_response_shape")
    results = parse_decision_response(body, questions)
    summary = ",".join(
        f"{qid}={round(float(r.confidence), 4)}"
        for qid, r in sorted(results.items())
    )
    log_decision(
        "api_call_ok",
        query=query_preview,
        questions=question_ids,
        latency_ms=round((time.perf_counter() - t0) * 1000, 2),
        results=summary,
    )
    return results


def decision_evaluate(
    state: Any,
    questions: dict[str, Any],
    *,
    evaluate_fn: Optional[EvaluateFn] = None,
    timeout_s: Optional[float] = None,
) -> dict[str, DecisionResult]:
    """Evaluate typed questions against shared state via the configured model."""
    limit = timeout_s
    if limit is None:
        try:
            limit = float(
                os.environ.get("DECISION_TIMEOUT_S")
                or os.environ.get("DOC_INTEL_DECISION_TIMEOUT_S")
                or os.environ.get("DOC_INTEL_JEV_TIMEOUT_S", "10")
            )
        except ValueError:
            limit = 10.0
    fn = evaluate_fn or _http_evaluate
    if evaluate_fn is not None:
        log_decision(
            "evaluate_injected",
            questions=",".join(sorted(questions.keys())),
        )
    return fn(state, questions, timeout_s=limit)


def jev_evaluate(
    state: Any,
    questions: dict[str, Any],
    *,
    evaluate_fn: Optional[EvaluateFn] = None,
    timeout_s: Optional[float] = None,
) -> dict[str, DecisionResult]:
    return decision_evaluate(
        state,
        questions,
        evaluate_fn=evaluate_fn,
        timeout_s=timeout_s,
    )
