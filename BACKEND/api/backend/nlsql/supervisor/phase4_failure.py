"""Classify Phase4 / grounding proof failures into product next-steps.

Uses lite LLM for gap matching; returns structured codes + user copy.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

GAP_REGROUND = "REGROUND_TABLES"
GAP_JOIN = "MISSING_JOIN"
GAP_METRIC = "MISSING_METRIC"
GAP_READINESS = "KB_READINESS"
GAP_GENERIC = "UNRESOLVED_GOVERNED_CONTEXT"


class _GapClass(BaseModel):
    gap_class: str = GAP_GENERIC
    missing_tables: List[str] = Field(default_factory=list)
    missing_metric_hint: str = ""
    user_message: str = ""
    force_reground: bool = False


_TABLE_TOKEN_RE = re.compile(r"\b([a-z][a-z0-9_]{2,})\b", re.IGNORECASE)


def extract_table_mentions(
    text: str,
    *,
    available_tables: Sequence[str],
) -> List[str]:
    """Lite matching of known table names inside free text (clarifications)."""
    if not text or not available_tables:
        return []
    lower_map = {t.lower(): t for t in available_tables if t}
    found: List[str] = []
    blob = text.lower()
    # Prefer longest names first to avoid partial collisions
    for lower, actual in sorted(lower_map.items(), key=lambda kv: -len(kv[0])):
        if lower in blob and actual not in found:
            # word-ish boundary
            if re.search(rf"(?<![a-z0-9_]){re.escape(lower)}(?![a-z0-9_])", blob):
                found.append(actual)
    return found


async def classify_phase4_failure_lite(
    *,
    query: str,
    gaps: Sequence[Any],
    conflicts: Sequence[Any],
    grounded_tables: Sequence[str],
    clarification_notes: Sequence[str],
    available_tables: Sequence[str],
    readiness_blocking: Optional[Sequence[str]] = None,
    metric_candidates: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return classified failure payload for blocked Phase4 outcomes."""
    if readiness_blocking:
        reasons = list(readiness_blocking)
        return {
            "gap_class": GAP_READINESS,
            "code": GAP_READINESS,
            "blocking_reasons": reasons,
            "force_reground": False,
            "force_tables": [],
            "metric_options": list(metric_candidates or [])[:6],
            "user_message": (
                "Knowledge for this connection is incomplete for this question "
                f"({', '.join(reasons)}). Upload SOP / finish join review / re-run KB, then retry."
            ),
            "phase4_block_reason": GAP_READINESS,
        }

    notes_blob = "\n".join(str(n) for n in (clarification_notes or []))
    named = extract_table_mentions(
        notes_blob + "\n" + (query or ""),
        available_tables=available_tables or [],
    )
    grounded_lower = {str(t).lower() for t in (grounded_tables or [])}
    missing_named = [t for t in named if t.lower() not in grounded_lower]

    gaps_text = "; ".join(str(g) for g in (gaps or [])[:12])
    conflicts_text = "; ".join(str(c) for c in (conflicts or [])[:12])

    try:
        from knowledge_base.utils.llm_provider import get_llm_lite

        llm = get_llm_lite().with_structured_output(_GapClass, method="function_calling")
        out = await llm.ainvoke([
            {
                "role": "system",
                "content": (
                    "Classify why an analytical SQL plan cannot be proved.\n"
                    f"gap_class must be one of: {GAP_REGROUND}, {GAP_JOIN}, {GAP_METRIC}, "
                    f"{GAP_READINESS}, {GAP_GENERIC}.\n"
                    "If the user already named tables that are absent from grounded_tables, "
                    f"use {GAP_REGROUND} and set force_reground=true with missing_tables.\n"
                    f"If joins are the blocker, use {GAP_JOIN}.\n"
                    f"If the measure/formula is unclear, use {GAP_METRIC}.\n"
                    "Write a short user_message naming the missing evidence and next step."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"QUERY: {query}\n"
                    f"GROUNDED_TABLES: {list(grounded_tables or [])}\n"
                    f"TABLES_NAMED_IN_CLARIFICATIONS: {named}\n"
                    f"MISSING_NAMED_VS_GROUNDED: {missing_named}\n"
                    f"GAPS: {gaps_text}\n"
                    f"CONFLICTS: {conflicts_text}\n"
                    f"METRIC_CANDIDATES: {list(metric_candidates or [])[:8]}\n"
                ),
            },
        ])
        gap_class = str(getattr(out, "gap_class", "") or GAP_GENERIC).strip().upper()
        if gap_class not in {GAP_REGROUND, GAP_JOIN, GAP_METRIC, GAP_READINESS, GAP_GENERIC}:
            gap_class = GAP_GENERIC
        force_tables = list(getattr(out, "missing_tables", None) or []) or missing_named
        force_reground = bool(getattr(out, "force_reground", False)) or (
            gap_class == GAP_REGROUND and bool(force_tables)
        )
        user_message = (getattr(out, "user_message", None) or "").strip()
        metric_hint = (getattr(out, "missing_metric_hint", None) or "").strip()
    except Exception:
        logger.warning("[phase4_failure] lite classification failed", exc_info=True)
        gap_class = GAP_REGROUND if missing_named else GAP_GENERIC
        force_tables = missing_named
        force_reground = bool(missing_named)
        user_message = ""
        metric_hint = ""

    if not user_message:
        if gap_class == GAP_REGROUND and force_tables:
            user_message = (
                "You already pointed at "
                + ", ".join(force_tables)
                + ". I will expand grounding to include those tables and retry."
            )
        elif gap_class == GAP_JOIN:
            user_message = (
                "I found the tables, but an approved join path is missing. "
                "Finish join review in the knowledge base, or name the relationship to use."
            )
        elif gap_class == GAP_METRIC:
            opts = list(metric_candidates or [])[:5]
            opt_txt = f" Options: {', '.join(opts)}." if opts else ""
            user_message = (
                "I need one clear measure definition to continue."
                + (f" Hint: {metric_hint}." if metric_hint else "")
                + opt_txt
            )
        else:
            named_bits = []
            if gaps_text:
                named_bits.append(f"gaps: {gaps_text[:220]}")
            if conflicts_text:
                named_bits.append(f"conflicts: {conflicts_text[:220]}")
            detail = "; ".join(named_bits) if named_bits else "missing governed evidence"
            user_message = (
                f"I still cannot prove a safe query because of {detail}. "
                "Name the measure, breakdown, or relationship you want, or re-run KB if knowledge is incomplete."
            )

    return {
        "gap_class": gap_class,
        "code": gap_class,
        "blocking_reasons": list(readiness_blocking or []),
        "force_reground": force_reground,
        "force_tables": force_tables,
        "metric_options": list(metric_candidates or [])[:6],
        "metric_hint": metric_hint,
        "user_message": user_message,
        "phase4_block_reason": gap_class,
    }
