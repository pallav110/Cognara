"""
Lite LLM Recommendation Service for KB HITL Questions.

Accepts a question draft with candidate options, calls get_llm_lite() to
recommend the best option, and returns a structured recommendation.
Falls back to deterministic rank 1 when LLM is unavailable, times out,
or returns invalid output.
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from config.settings import (
    KB_HITL_LLM_RECOMMENDATIONS_ENABLED,
    KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS,
)
from knowledge_base.hitl.schemas import ClarificationOption, ClarificationQuestion

logger = logging.getLogger(__name__)

_RECOMMENDATION_SYSTEM_PROMPT = """You are a recommendation engine for a data governance system.
Your job is to analyze the provided question and candidate options, then choose the best one.

Rules:
- You MUST choose from the provided option_ids only — do NOT invent new options.
- You MUST NOT invent new schema objects (tables, columns, etc.).
- Base your recommendation on schema metadata, evidence summaries, and data type compatibility.
- Return ONLY valid JSON with no markdown formatting, no code fences, no extra text.
"""


def _build_recommendation_prompt(
    question: ClarificationQuestion,
    options: List[ClarificationOption],
    ddl_context: str = "",
) -> str:
    """Build the user-facing prompt for the lite LLM recommendation call."""
    finding_code = question.finding_code
    question_text = question.question_text
    schema_reality = question.schema_reality or {}

    prompt_parts = [
        f"Question type: {finding_code}",
        f"Question: {question_text}",
    ]

    if ddl_context:
        prompt_parts.append(f"\nRelevant schema context:\n{ddl_context}")

    if schema_reality:
        reality_context = json.dumps(schema_reality, indent=2)
        prompt_parts.append(f"\nSchema reality:\n{reality_context}")

    prompt_parts.append("\nCandidate options:")
    for i, opt in enumerate(options):
        evidence_summary = ""
        if opt.evidence:
            ev = opt.evidence
            keys = []
            if ev.get("origin"):
                keys.append(f"origin={ev['origin']}")
            if ev.get("edge_type"):
                keys.append(f"edge_type={ev['edge_type']}")
            if ev.get("finding_code"):
                keys.append(f"finding_code={ev['finding_code']}")
            if keys:
                evidence_summary = f" [{'; '.join(keys)}]"
        prompt_parts.append(f"  {i + 1}. option_id='{opt.option_id}' — {opt.label}{evidence_summary}")

    prompt_parts.append(
        "\nReturn ONLY JSON in this exact format (no markdown, no code fences):\n"
        '{"recommended_option_id": "<one of the option_ids above>", "confidence": 0.0-1.0, "reason": "<short explanation max 300 chars>"}'
    )

    return "\n".join(prompt_parts)


def _is_schema_option(option: ClarificationOption) -> bool:
    """Check if option represents a real schema join (not a fallback action)."""
    val = option.value if isinstance(option.value, dict) else {}
    return bool(val.get("right_table") and val.get("right_column"))


def _has_valid_evidence_for_llm(option: ClarificationOption) -> bool:
    """Check if option has enough evidence to warrant an LLM call."""
    if not option.evidence:
        return False
    ev = option.evidence
    return bool(ev.get("origin") or ev.get("edge_type"))


async def recommend_option(
    question: ClarificationQuestion,
    options: List[ClarificationOption],
    ddl_context: str = "",
) -> Dict[str, Any]:
    """
    Recommend the best option from the candidate list using lite LLM.

    Returns dict with keys: recommended_option_id, confidence, reason, source.
    Falls back to deterministic rank 1 when LLM is unavailable or returns invalid output.
    """
    if not options:
        return {
            "recommended_option_id": None,
            "confidence": 0.0,
            "reason": "No options to recommend",
            "source": "deterministic_fallback",
        }

    if not KB_HITL_LLM_RECOMMENDATIONS_ENABLED:
        return _deterministic_fallback(options)

    schema_opts = [o for o in options if _is_schema_option(o)]

    if not schema_opts:
        logger.info("No schema options available for LLM recommendation — using deterministic fallback")
        return _deterministic_fallback(options)

    if len(schema_opts) < 2:
        logger.info("Only one schema option available — using deterministic fallback")
        return _deterministic_fallback(schema_opts)

    option_ids = {o.option_id for o in schema_opts}
    evidence_exists = any(_has_valid_evidence_for_llm(o) for o in schema_opts)
    if not evidence_exists:
        logger.info("No grounded option evidence available — using deterministic fallback")
        return _deterministic_fallback(schema_opts)

    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        from langchain_core.messages import HumanMessage, SystemMessage

        llm = get_llm_lite()
        prompt = _build_recommendation_prompt(question, schema_opts, ddl_context)

        response = await asyncio.wait_for(
            llm.ainvoke([
                SystemMessage(content=_RECOMMENDATION_SYSTEM_PROMPT),
                HumanMessage(content=prompt),
            ]),
            timeout=max(1.0, KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS),
        )
        raw = response.content.strip() if hasattr(response, "content") else str(response).strip()

        result = _parse_llm_response(raw, option_ids)
        if result:
            return result

        logger.warning("LLM returned invalid recommendation — falling back to deterministic")
    except Exception as exc:
        logger.warning("LLM recommendation failed (%s) — falling back to deterministic", exc)

    return _deterministic_fallback(schema_opts)


def _parse_llm_response(
    raw: str,
    valid_option_ids: set,
) -> Optional[Dict[str, Any]]:
    """Parse and validate LLM JSON response."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1] if "\n" in cleaned else cleaned[3:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()
        elif "```" in cleaned:
            cleaned = cleaned.split("```")[0].strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return None

    rec_id = data.get("recommended_option_id")
    if rec_id not in valid_option_ids:
        return None

    confidence = data.get("confidence")
    if confidence is None:
        confidence = 0.5
    else:
        try:
            confidence = float(confidence)
        except (ValueError, TypeError):
            confidence = 0.5
    confidence = max(0.0, min(1.0, confidence))

    reason = str(data.get("reason", ""))[:300] if data.get("reason") else ""

    return {
        "recommended_option_id": rec_id,
        "confidence": confidence,
        "reason": reason,
        "source": "lite_llm",
    }


_SAFE_FALLBACK_OPTIONS = [
    {
        "option_id": "reject_proposal",
        "label": "Reject this proposed join",
        "value": {"action": "reject"},
        "evidence": {"finding_code": "fallback"},
    },
    {
        "option_id": "needs_review",
        "label": "Mark this as unclear for later review",
        "value": {"action": "needs_review"},
        "evidence": {"finding_code": "fallback"},
    },
    {
        "option_id": "use_existing_proposal",
        "label": "Use existing staged relationship as-is",
        "value": {"action": "keep_existing"},
        "evidence": {"finding_code": "fallback"},
    },
]


def _evidence_priority(option: Dict[str, Any]) -> tuple:
    """
    Compute deterministic evidence priority for a Gate 1 option.

    Returns a tuple sorted by evidence reliability:
      0 = declared FK (highest)
      1 = exact column name match + PK/unique
      2 = exact column name match
      3 = compatible type family
      4 = document/source claim
      5 = profile evidence
      6 = no evidence (lowest)
    """
    ev = option.get("evidence") or {}
    origin = ev.get("origin", "")
    edge_type = ev.get("edge_type", "")
    value = option.get("value") or {}
    right_table = (value.get("right_table") or "").lower() if isinstance(value, dict) else ""
    right_column = (value.get("right_column") or "").lower() if isinstance(value, dict) else ""

    is_fk = origin == "ddl" or edge_type == "DIRECT_FK"
    is_inferred = origin in ("heuristic",) and edge_type == "INFERRED"
    is_semantic = origin in ("llmparser", "llm") or edge_type == "SEMANTIC"
    is_doc_claim = origin == "document_claim"
    is_profile = ev.get("source_kind") == "profile"

    if is_fk:
        return (0, 0, right_table, right_column)
    if is_inferred:
        has_pk = bool(value.get("is_primary_key") or ev.get("has_unique_match"))
        return (1, 0 if has_pk else 1, right_table, right_column)
    if is_semantic:
        return (2, 0, right_table, right_column)
    if is_doc_claim:
        return (3, 0, right_table, right_column)
    if is_profile:
        return (4, 0, right_table, right_column)

    return (5, 0, right_table, right_column)


def _normalize_gate1_options(
    finding: Dict[str, Any],
    raw_opts: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Normalize finding options to exactly 3 choices + enable 'Other' path.

    1. Keep only schema-valid choices.
    2. Sort by deterministic evidence priority.
    3. Select top 3.
    4. If fewer than 3 valid choices exist, fill with safe fallback actions.
    """
    if not raw_opts:
        return list(_SAFE_FALLBACK_OPTIONS)

    sorted_opts = sorted(raw_opts, key=_evidence_priority)
    top_3 = sorted_opts[:3]

    for i, opt in enumerate(top_3):
        opt["_rank"] = i + 1

    if len(top_3) < 3:
        existing_ids = {o.get("option_id") for o in top_3}
        for fb in _SAFE_FALLBACK_OPTIONS:
            if len(top_3) >= 3:
                break
            if fb["option_id"] not in existing_ids:
                fb_copy = dict(fb)
                fb_copy["_rank"] = len(top_3) + 1
                top_3.append(fb_copy)
                existing_ids.add(fb["option_id"])

    return top_3


def _deterministic_fallback(
    options: List[ClarificationOption],
) -> Dict[str, Any]:
    """Fallback: pick the option with the lowest rank number (1 = highest)."""
    if not options:
        return {
            "recommended_option_id": None,
            "confidence": 0.0,
            "reason": "No options available",
            "source": "deterministic_fallback",
        }

    sorted_opts = sorted(options, key=lambda o: (o.rank if o.rank > 0 else 999))
    best = sorted_opts[0]

    reason_parts = []
    if best.evidence:
        ev = best.evidence
        if ev.get("origin"):
            reason_parts.append(f"Origin: {ev['origin']}")
        if ev.get("edge_type"):
            reason_parts.append(f"Type: {ev['edge_type']}")
    if best.recommendation_reason:
        reason_parts.append(best.recommendation_reason)

    reason = "; ".join(reason_parts) if reason_parts else "Highest ranked by evidence-based sorting"

    return {
        "recommended_option_id": best.option_id,
        "confidence": 0.5,
        "reason": reason[:300],
        "source": "deterministic_fallback",
    }
