"""Wrap generate_sql_from_evidence for the outer graph (validator/reflector retries)."""

from __future__ import annotations

import logging

from langchain_core.callbacks.manager import adispatch_custom_event

from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain
from simple_nlsql.schema_explorer.contracts import ExplorerResult
from simple_nlsql.schema_explorer.join_retry_hints import join_guardrail_retry_hints
from simple_nlsql.schema_explorer.sql_from_evidence import generate_sql_from_evidence
from simple_nlsql.state import SimpleNLSQLState

logger = logging.getLogger(__name__)


def _explorer_question(state: SimpleNLSQLState) -> str:
    enriched = str(state.get("explorer_question") or "").strip()
    if enriched:
        return enriched
    return str(state.get("query") or "")


def _candidate_grains(state: SimpleNLSQLState) -> list[dict]:
    return list(state.get("candidate_grains") or [])


def _suggested_next_grain(state: SimpleNLSQLState) -> CandidateGrain | None:
    """Auditor hint only — not a code pin for SQL generation."""
    grains = state.get("candidate_grains") or []
    index = int(state.get("active_grain_index") or 0)
    if not grains or index < 0 or index >= len(grains):
        return None
    return CandidateGrain.model_validate(grains[index])


def _excluded_measures(state: SimpleNLSQLState) -> list[tuple[str, str]]:
    excluded: list[tuple[str, str]] = []
    for entry in state.get("tried_grains") or []:
        if not isinstance(entry, dict):
            continue
        fact_table = str(entry.get("fact_table") or "").strip()
        metric_column = str(entry.get("metric_column") or "").strip()
        if fact_table:
            excluded.append((fact_table, metric_column))
    return excluded


def _retry_feedback(state: SimpleNLSQLState) -> list[str]:
    strategy = str(state.get("reflection_strategy") or "")
    hints: list[str] = []
    for err in state.get("validation_errors") or []:
        text = str(err).strip()
        if text:
            hints.append(f"Validator error: {text}")
    if strategy != "retry_alt_grain":
        for note in state.get("reflection_feedback") or []:
            text = str(note).strip()
            if text:
                hints.append(f"Reflection: {text}")
    for join_hint in join_guardrail_retry_hints(hints):
        if join_hint not in hints:
            hints.append(join_hint)
    return hints


def _locked_hypothesis(state: SimpleNLSQLState, reflection_strategy: str) -> dict | None:
    if reflection_strategy != "retry_same_grain":
        return None
    hypothesis = state.get("sql_hypothesis")
    return dict(hypothesis) if isinstance(hypothesis, dict) and hypothesis else None


async def sql_from_evidence_node(state: SimpleNLSQLState) -> dict:
    payload = state.get("schema_explorer_result") or {}
    result = ExplorerResult.model_validate(payload)
    dialect = str(state.get("sql_dialect") or state.get("db_type") or "mysql")
    retry_hints = _retry_feedback(state)
    retry_count = int(state.get("sql_retry_count") or 0)
    reflection_strategy = str(state.get("reflection_strategy") or "")
    excluded_measures = _excluded_measures(state)
    locked_hypothesis = _locked_hypothesis(state, reflection_strategy)
    suggested_next = (
        _suggested_next_grain(state)
        if reflection_strategy == "retry_alt_grain"
        else None
    )
    hypothesis_id = (
        locked_hypothesis.get("grain_id")
        if locked_hypothesis
        else (suggested_next.grain_id if suggested_next else None)
    )

    await adispatch_custom_event(
        "sql_from_evidence_start",
        {
            "retry": retry_count,
            "outcome": result.outcome,
            "grain_id": hypothesis_id,
            "reflection_strategy": reflection_strategy or None,
        },
    )

    sql, assumptions, pack, hypothesis = await generate_sql_from_evidence(
        _explorer_question(state),
        result,
        dialect=dialect,
        retry_hints=retry_hints or None,
        candidate_grains=_candidate_grains(state),
        tried_grains=list(state.get("tried_grains") or []),
        excluded_measures=excluded_measures or None,
        structured_intent=state.get("structured_intent"),
        locked_hypothesis=locked_hypothesis,
        suggested_next_grain=suggested_next,
        reflection_strategy=reflection_strategy,
    )

    updates: dict = {
        "sql_pack": pack,
        "sql_explanation": "; ".join(assumptions) if assumptions else "",
    }

    if hypothesis:
        updates["sql_hypothesis"] = hypothesis

    if sql:
        updates["generated_sql"] = sql
        logger.info(
            "[sql_from_evidence] generated sql len=%d retry=%d hypothesis=%s",
            len(sql),
            retry_count,
            hypothesis.get("grain_id") if hypothesis else "none",
        )
    else:
        logger.warning(
            "[sql_from_evidence] no SQL generated outcome=%s retry=%d",
            result.outcome,
            retry_count,
        )

    await adispatch_custom_event(
        "sql_from_evidence_complete",
        {
            "has_sql": bool(sql),
            "retry": retry_count,
            "grain_id": hypothesis.get("grain_id") if hypothesis else hypothesis_id,
        },
    )
    return updates
