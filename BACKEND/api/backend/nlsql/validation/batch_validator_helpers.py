"""Apply shared validation classification to batch-validator candidates."""
from __future__ import annotations

import logging
from typing import Any

from nlsql.validation.candidate_findings import (
    CandidateValidationResult,
    classify_candidate_findings,
    column_context_from_assembled,
)

_log = logging.getLogger("nlsql.validation.batch_validator_helpers")


def _resolve_mandatory_filters(state: dict[str, Any]) -> list[dict[str, Any]]:
    assembled = state.get("assembled_context")
    if isinstance(assembled, dict):
        return (assembled.get("p3_planner") or {}).get("mandatory_filters") or []
    return list(state.get("mandatory_filters") or [])


def _resolve_column_context(state: dict[str, Any]) -> dict[str, list[str]]:
    column_context = state.get("column_context") or {}
    if column_context:
        return column_context
    column_map = state.get("column_map") or {}
    if column_map:
        return column_map
    assembled = state.get("assembled_context")
    return column_context_from_assembled(assembled)


def _resolve_approved_join_paths(state: dict[str, Any]) -> list[dict[str, Any]]:
    assembled = state.get("assembled_context")
    if isinstance(assembled, dict):
        return (assembled.get("p2_grounded") or {}).get("join_paths") or []
    return list(state.get("approved_join_paths") or state.get("join_paths") or [])


def _resolve_available_tables(state: dict[str, Any]) -> list[str]:
    return list(
        state.get("available_tables")
        or state.get("effective_tables")
        or []
    )


def _resolve_dialect(state: dict[str, Any], fallback_resolver=None) -> str:
    dialect = state.get("sql_dialect") or state.get("db_type")
    if dialect:
        return str(dialect).lower()
    if fallback_resolver is not None:
        connection_id = state.get("connection_id", "")
        return fallback_resolver(connection_id)
    return "mysql"


def classify_candidate_from_state(
    sql: str,
    state: dict[str, Any],
    *,
    dialect_resolver=None,
) -> CandidateValidationResult:
    assembled = state.get("assembled_context")
    assembled_str = assembled if isinstance(assembled, str) else ""
    dynamic_plan = state.get("dynamic_plan") or []

    try:
        return classify_candidate_findings(
            sql,
            dialect=_resolve_dialect(state, dialect_resolver),
            available_tables=_resolve_available_tables(state),
            column_context=_resolve_column_context(state),
            mandatory_filters=_resolve_mandatory_filters(state),
            approved_join_paths=_resolve_approved_join_paths(state),
            join_planning_failed=bool(state.get("join_planning_failed")),
            grounded_tables=list(state.get("grounded_tables") or []),
            intent_classification=state.get("intent_classification") or {},
            assembled_context=assembled_str,
            dynamic_plan=dynamic_plan if assembled_str else None,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("[batch_validator] classification failed: %s", exc)
        return CandidateValidationResult(hard_findings=[f"validator error: {exc!s}"])


def apply_validation_result(cand: dict[str, Any], result: CandidateValidationResult) -> None:
    cand["validator_ok"] = result.validator_ok
    cand["validator_findings"] = result.all_findings
    if not result.validator_ok:
        cand["exec_ok"] = False
        cand["exec_error"] = f"rejected: {'; '.join(result.hard_findings[:2])}"
