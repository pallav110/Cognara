"""LLM-based evidence answerability check (Phase 6 step 2).

Asks whether retrieved evidence is sufficient to answer the question.
Falls back to offline strict rules when OPENAI_API_KEY is unset (labeled separately).

Typed decision-model integration: see ``evidence_answerability_gate`` and
``DOC_INTEL_DECISION_ANSWERABILITY`` / ``DOC_INTEL_JEV_ANSWERABILITY``
(0 | shadow | 1).
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Literal, Optional

from document_intelligence.answerability import (
    evidence_term_coverage,
    required_distinctive_terms,
)
from document_intelligence.models import DocumentChunk
from document_intelligence.observability import _preview_text, log_decision

JevAnswerabilityMode = Literal["off", "shadow", "live"]


def _hit_text(hit: dict[str, Any], *, limit: int = 800) -> str:
    chunk = hit.get("chunk")
    if isinstance(chunk, DocumentChunk) and chunk.text:
        return (chunk.text or "")[:limit]
    return (hit.get("text_preview") or "")[:limit]


LlmFn = Callable[[str], str]

ANSWERABILITY_PROMPT = """You are a strict document QA gate.

Given a user question and retrieved evidence excerpts from ONE document,
decide if the evidence is sufficient to answer the question accurately.

Reply with exactly one word: YES or NO.

- YES only if the evidence directly supports a factual answer.
- NO if the evidence is unrelated, only tangentially related, or missing key facts.
- NO for questions about topics clearly outside the evidence.

Question: {query}

Evidence:
{evidence}
"""

ANSWERABILITY_DECISION_QUESTIONS = {
    "answerable": {
        "type": "boolean",
        "instructions": (
            "Can the retrieved evidence directly support a factual answer "
            "to the question without inventing facts?"
        ),
    }
}

# Backward-compatible alias.
JEV_ANSWERABILITY_QUESTIONS = ANSWERABILITY_DECISION_QUESTIONS


def decision_answerability_mode() -> JevAnswerabilityMode:
    raw = os.environ.get(
        "DOC_INTEL_DECISION_ANSWERABILITY",
        os.environ.get("DOC_INTEL_JEV_ANSWERABILITY", "0"),
    ).strip().lower()
    if raw in ("1", "true", "on", "live"):
        return "live"
    if raw == "shadow":
        return "shadow"
    return "off"


def jev_answerability_mode() -> JevAnswerabilityMode:
    return decision_answerability_mode()


def env_llm_answerability_gate_enabled() -> bool:
    """True when DOC_INTEL_DECISION_ANSWERABILITY is shadow or live."""
    return decision_answerability_mode() != "off"


def decision_answerability_threshold() -> Optional[float]:
    raw = os.environ.get(
        "DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD",
        os.environ.get("DOC_INTEL_JEV_ANSWERABILITY_THRESHOLD", ""),
    ).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def jev_answerability_threshold() -> Optional[float]:
    return decision_answerability_threshold()


def format_answerability_evidence(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
    limit: int = 2400,
) -> str:
    parts: list[str] = []
    used = 0
    for i, h in enumerate(hits[:top_k], start=1):
        cite = h.get("citation") or "(uncited)"
        text = _hit_text(h, limit=600)
        block = f"[{i}] {cite}\n{text}"
        if used + len(block) > limit:
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts) if parts else "(none)"


def build_answerability_prompt(query: str, hits: list[dict[str, Any]], *, limit: int = 2400) -> str:
    evidence = format_answerability_evidence(query, hits, limit=limit)
    return ANSWERABILITY_PROMPT.format(query=query.strip(), evidence=evidence)


def build_decision_answerability_state(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
) -> dict[str, str]:
    return {
        "query": (query or "").strip(),
        "evidence": format_answerability_evidence(query, hits, top_k=top_k),
    }


def build_jev_answerability_state(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
) -> dict[str, str]:
    return build_decision_answerability_state(query, hits, top_k=top_k)


def parse_yes_no(response: str) -> bool:
    text = (response or "").strip().upper()
    if text.startswith("YES"):
        return True
    if text.startswith("NO"):
        return False
    if "YES" in text and "NO" not in text:
        return True
    return False


def openai_answerability_fn() -> Optional[LlmFn]:
    if not os.environ.get("OPENAI_API_KEY"):
        return None
    try:
        from openai import OpenAI
    except ImportError:
        return None
    client = OpenAI()
    model = os.environ.get("DOC_INTEL_ANSWERABILITY_MODEL") or os.environ.get(
        "DOC_INTEL_ANSWER_MODEL", "gpt-4o-mini"
    )

    def complete(prompt: str) -> str:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=8,
        )
        return (resp.choices[0].message.content or "").strip()

    return complete


def offline_strict_answerable(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
) -> tuple[bool, dict[str, Any]]:
    """Stricter offline stand-in when no LLM API (not a production substitute).

    The overlap test is **relative**, not absolute. It used to require
    `terms_found >= 3`, which meant a question with fewer than three
    distinctive terms could never be answered however good the evidence
    was: "what is a confusion matrix" has two (confusion, matrix), so it
    was always rejected -- the reader was told the document did not
    contain a confusion matrix, in a book that has a whole section on
    evaluation metrics.

    A question with two distinctive terms that are both in the evidence
    is better grounded than a question with six of which two are. The
    floor now scales with how many terms the question actually has.
    """
    if not hits:
        return False, {"mode": "offline_strict", "reason": "no_hits"}
    coverage = evidence_term_coverage(query, hits, top_k=top_k)
    top_score = float(hits[0]["score"]) if hits[0].get("score") is not None else 0.0
    total = int(coverage.get("terms_total") or 0)
    # A question with no distinctive terms at all (a greeting) has nothing
    # to ground, so it is not answerable from evidence.
    if total < 1:
        return False, {
            "mode": "offline_strict",
            "reason": "no_distinctive_terms",
            "coverage": coverage,
            "top_score": top_score,
        }
    # The floor scales with the question: all of one term, at least two of
    # two or three, and at least half (and three) of a longer question.
    min_terms = required_distinctive_terms(total)
    ok = (
        top_score > 0
        and coverage["terms_found"] >= min_terms
        and coverage["coverage_ratio"] >= 0.75
    )
    return ok, {
        "mode": "offline_strict",
        "reason": "ok" if ok else "insufficient_strict_overlap",
        "coverage": coverage,
        "top_score": top_score,
        "min_terms": min_terms,
    }


def llm_evidence_answerable(
    query: str,
    hits: list[dict[str, Any]],
    *,
    llm_fn: Optional[LlmFn] = None,
    top_k: int = 5,
) -> tuple[bool, dict[str, Any]]:
    """Return (answerable, diagnostics). Uses LLM when llm_fn provided."""
    if not hits:
        log_decision(
            "legacy_answerability",
            driver="legacy",
            legacy_mode="no_hits",
            answerable=False,
            query=_preview_text(query),
        )
        return False, {"mode": "llm", "reason": "no_hits"}

    if llm_fn is None:
        answerable, diag = offline_strict_answerable(query, hits, top_k=top_k)
        log_decision(
            "legacy_answerability",
            driver="legacy",
            legacy_mode=diag.get("mode", "offline_strict"),
            answerable=answerable,
            query=_preview_text(query),
            reason=diag.get("reason"),
        )
        return answerable, diag

    prompt = build_answerability_prompt(query, hits[:top_k])
    t0 = time.perf_counter()
    raw = llm_fn(prompt)
    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    answerable = parse_yes_no(raw)
    model = os.environ.get("DOC_INTEL_ANSWERABILITY_MODEL") or os.environ.get(
        "DOC_INTEL_ANSWER_MODEL", "gpt-4o-mini"
    )
    est_cost_usd = None
    if "gpt-4o-mini" in model:
        est_cost_usd = round(0.00015 * (len(prompt) + len(raw)) / 1000, 6)
    diag = {
        "mode": "llm",
        "raw_response": raw[:50],
        "latency_ms": latency_ms,
        "model": model,
        "estimated_cost_usd": est_cost_usd,
        "prompt_chars": len(prompt),
    }
    log_decision(
        "legacy_answerability",
        driver="legacy",
        legacy_mode="llm",
        answerable=answerable,
        query=_preview_text(query),
        model=model,
        latency_ms=latency_ms,
        raw_response=raw[:20],
    )
    return answerable, diag


def decision_evidence_answerable(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
    evaluate_fn: Any = None,
) -> tuple[Optional[float], dict[str, Any]]:
    """Return (probability, diagnostics). Probability is None on failure."""
    if not hits:
        return None, {"mode": "decision_model", "reason": "no_hits"}

    from document_intelligence.decision_model import DecisionModelError, decision_evaluate

    state = build_decision_answerability_state(query, hits, top_k=top_k)
    t0 = time.perf_counter()
    try:
        results = decision_evaluate(
            state,
            ANSWERABILITY_DECISION_QUESTIONS,
            evaluate_fn=evaluate_fn,
        )
    except DecisionModelError as exc:
        diag = {
            "mode": "decision_model",
            "reason": "decision_model_error",
            "error": str(exc)[:300],
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
        log_decision(
            "answerability_model_error",
            query=_preview_text(query),
            error=str(exc)[:300],
            latency_ms=diag["latency_ms"],
        )
        return None, diag

    answer = results.get("answerable")
    if answer is None:
        diag = {
            "mode": "decision_model",
            "reason": "missing_answer",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
        log_decision(
            "answerability_model_error",
            query=_preview_text(query),
            reason="missing_answer",
            latency_ms=diag["latency_ms"],
        )
        return None, diag

    probability = float(answer.confidence)
    return probability, {
        "mode": "decision_model",
        "probability": probability,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        "model": os.environ.get(
            "DOC_INTEL_DECISION_MODEL",
            os.environ.get("DOC_INTEL_JEV_MODEL", "typesafe-ai/jev"),
        ),
        "raw": answer.raw,
    }


def jev_evidence_answerable(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
    evaluate_fn: Any = None,
) -> tuple[Optional[float], dict[str, Any]]:
    return decision_evidence_answerable(
        query, hits, top_k=top_k, evaluate_fn=evaluate_fn
    )


def _decision_threshold(probability: Optional[float], threshold: float) -> bool:
    if probability is None:
        return False
    return probability >= threshold


def _jev_decision(probability: Optional[float], threshold: float) -> bool:
    return _decision_threshold(probability, threshold)


def evidence_answerability_gate(
    query: str,
    hits: list[dict[str, Any]],
    *,
    llm_fn: Optional[LlmFn] = None,
    top_k: int = 5,
    evaluate_fn: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Unified answerability gate with optional Jev shadow/live modes.

    - off: legacy only
    - shadow: legacy drives abstention; Jev logged in jev_answerability
    - live: the configured decision model drives abstention when
      DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD (or the legacy Jev threshold env)
      is set; otherwise fail-closed to legacy
    """
    legacy_answerable, legacy_diag = llm_evidence_answerable(
        query,
        hits,
        llm_fn=llm_fn,
        top_k=top_k,
    )
    mode = decision_answerability_mode()
    query_preview = _preview_text(query)
    if mode == "off":
        log_decision(
            "answerability_gate",
            configured_mode="off",
            driver="legacy",
            legacy_mode=legacy_diag.get("mode"),
            answerable=legacy_answerable,
            query=query_preview,
        )
        return legacy_answerable, legacy_diag

    probability, decision_diag = decision_evidence_answerable(
        query,
        hits,
        top_k=top_k,
        evaluate_fn=evaluate_fn,
    )
    threshold = decision_answerability_threshold()
    model_decision = (
        _decision_threshold(probability, threshold)
        if threshold is not None and probability is not None
        else None
    )

    decision_meta: dict[str, Any] = {
        "probability": probability,
        "decision": model_decision,
        "threshold": threshold,
        "mode": mode,
        "legacy_decision": legacy_answerable,
        "legacy_mode": legacy_diag.get("mode"),
        **{k: v for k, v in decision_diag.items() if k != "mode"},
    }

    combined: dict[str, Any] = {
        **legacy_diag,
        "decision_answerability": decision_meta,
        "jev_answerability": decision_meta,
    }

    if mode == "shadow":
        log_decision(
            "answerability_gate",
            configured_mode="shadow",
            driver="legacy",
            legacy_mode=legacy_diag.get("mode"),
            answerable=legacy_answerable,
            query=query_preview,
            probability=probability,
            threshold=threshold,
            model_decision=model_decision,
            agreement=legacy_answerable == model_decision,
        )
        return legacy_answerable, combined

    if threshold is None:
        decision_meta["fallback"] = "missing_threshold"
        log_decision(
            "answerability_gate",
            configured_mode="live",
            driver="legacy",
            fallback="missing_threshold",
            legacy_mode=legacy_diag.get("mode"),
            answerable=legacy_answerable,
            query=query_preview,
            probability=probability,
        )
        return legacy_answerable, combined

    if probability is None:
        decision_meta["fallback"] = "decision_model_unavailable"
        log_decision(
            "answerability_gate",
            configured_mode="live",
            driver="legacy",
            fallback="decision_model_unavailable",
            legacy_mode=legacy_diag.get("mode"),
            answerable=legacy_answerable,
            query=query_preview,
            error=decision_diag.get("error") or decision_diag.get("reason"),
        )
        return legacy_answerable, combined

    combined["mode"] = "decision_model"
    final_answerable = bool(model_decision)
    log_decision(
        "answerability_gate",
        configured_mode="live",
        driver="decision_model",
        answerable=final_answerable,
        query=query_preview,
        probability=probability,
        threshold=threshold,
        legacy_mode=legacy_diag.get("mode"),
        legacy_decision=legacy_answerable,
        agreement=legacy_answerable == final_answerable,
        latency_ms=decision_diag.get("latency_ms"),
    )
    return final_answerable, combined


def compare_jev_shadow_rows(
    query: str,
    hits: list[dict[str, Any]],
    *,
    llm_fn: Optional[LlmFn] = None,
    top_k: int = 5,
    evaluate_fn: Any = None,
    threshold: Optional[float] = None,
) -> dict[str, Any]:
    """Side-by-side legacy vs Jev for Phase 6 shadow calibration."""
    legacy_answerable, legacy_diag = llm_evidence_answerable(
        query,
        hits,
        llm_fn=llm_fn,
        top_k=top_k,
    )
    probability, jev_diag = jev_evidence_answerable(
        query,
        hits,
        top_k=top_k,
        evaluate_fn=evaluate_fn,
    )
    thr = threshold if threshold is not None else jev_answerability_threshold()
    jev_decision = (
        _jev_decision(probability, thr) if thr is not None and probability is not None else None
    )
    return {
        "legacy_decision": legacy_answerable,
        "legacy_mode": legacy_diag.get("mode"),
        "jev_probability": probability,
        "jev_decision": jev_decision,
        "threshold": thr,
        "agreement": (
            legacy_answerable == jev_decision
            if jev_decision is not None
            else None
        ),
        "jev_diag": jev_diag,
    }
