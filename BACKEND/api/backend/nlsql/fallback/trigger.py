"""When to hand off from the governed supervisor path to simple-nlsql fallback."""

from __future__ import annotations

from typing import Any, Mapping

from nlsql.schema_explorer_fallback import schema_explorer_mode
from nlsql.state import NLSQLState
from nlsql.fallback.grounding_signals import kb_embedding_incomplete_grounding
from simple_nlsql.catalog_pins import (
    STALE_MAIN_PATH_CATALOG_SOURCES,
    jev_pins_from_state,
    metakb_pins_from_state,
    should_restore_jev_catalog_source,
    should_restore_metakb_catalog_source,
)
from simple_nlsql.settings import NLSQL_CATALOG_GRAPH_FALLBACK_ENABLED

# Must match nlsql.graph.MAX_SQL_RETRIES — validation-exhaustion fallback gate.
MAX_SQL_VALIDATION_RETRIES = 3

# Grounding failure codes that qualify for full-pipeline fallback (§4 Gate 3).
_FALLBACK_ELIGIBLE_GROUNDING_FAILURE_CODES = frozenset(
    {
        "JOIN_PATH_NOT_FOUND",
        "TABLE_NOT_FOUND",
        "INSUFFICIENT_SEMANTIC_EVIDENCE",
        "AMBIGUOUS_METRIC",
        "COLUMN_NOT_FOUND",
        "TEMPORAL_FIELD_NOT_RESOLVED",
        "FILTER_VALUE_NOT_RESOLVED",
        "DISPLAY_LABEL_NOT_RESOLVED",
        "SCHEMA_VALIDATION_FAILED",
        "SCHEMA_CATALOG_UNAVAILABLE",
    }
)

# Never fallback on these codes (Gates 2b/2c).
_FALLBACK_BLOCKED_GROUNDING_FAILURE_CODES = frozenset(
    {
        "MULTIPLE_VALID_INTERPRETATIONS",
        "UNRESOLVED_JOIN_PATH",
    }
)

_BLOCKED_COMMITMENT_STATUSES = frozenset({"clarify"})
_FALLBACK_COMMITMENT_STATUSES = frozenset({"abstain", "unproved_join"})

def _grounding_failure(state: Mapping[str, Any]) -> dict[str, Any]:
    raw = state.get("grounding_failure")
    return raw if isinstance(raw, dict) else {}


def _grounding_failure_code(state: Mapping[str, Any]) -> str:
    return str(_grounding_failure(state).get("code") or "")


def _has_generated_sql(state: Mapping[str, Any]) -> bool:
    return bool(str(state.get("generated_sql") or "").strip())


def _has_grounded_tables(state: Mapping[str, Any]) -> bool:
    return bool(state.get("grounded_tables"))


def _spice_group_federation(state: Mapping[str, Any]) -> bool:
    """Spice-backed connection groups must not enter MySQL-only simple-nlsql."""
    if not state.get("group_id"):
        return False
    try:
        from services.spice_client import spice_enabled

        return bool(spice_enabled())
    except Exception:
        return False


def _validation_exhausted(state: Mapping[str, Any]) -> bool:
    """True when main-path validator rejected SQL through the retry budget."""
    if state.get("validation_passed"):
        return False
    retry = state.get("sql_retry_count") or 0
    return retry >= MAX_SQL_VALIDATION_RETRIES


def _passes_global_gates(
    state: Mapping[str, Any],
    *,
    allow_generated_sql: bool = False,
) -> bool:
    """Gates 0–2, 2b, 2c — mode, one-shot, exclusions, clarify/join terminal."""
    if _spice_group_federation(state):
        return False
    if schema_explorer_mode() != "fallback":
        return False
    if state.get("fallback_attempted"):
        return False
    if _has_generated_sql(state) and not allow_generated_sql:
        return False
    if state.get("feedback_context"):
        return False
    if state.get("early_sql"):
        return False
    if state.get("dual_path_resolved"):
        return False

    commitment_status = str(state.get("commitment_status") or "")
    if commitment_status in _BLOCKED_COMMITMENT_STATUSES:
        if str(state.get("context_decision") or "") != "blocked":
            return False

    failure_code = _grounding_failure_code(state)
    if failure_code in _FALLBACK_BLOCKED_GROUNDING_FAILURE_CODES:
        return False

    return True


def _has_failure_signal(state: Mapping[str, Any]) -> bool:
    """Gate 3 — any qualifying failure signal."""
    if kb_embedding_incomplete_grounding(state):
        return True

    if state.get("kb_embedding_unavailable") and not _has_grounded_tables(state) and not _has_generated_sql(state):
        return True

    if str(state.get("context_decision") or "") == "blocked":
        return True

    if state.get("join_planning_failed") and (state.get("replan_count") or 0) >= 1:
        return True

    commitment_status = str(state.get("commitment_status") or "")
    if commitment_status in _FALLBACK_COMMITMENT_STATUSES:
        return True
    if commitment_status == "clarify" and str(state.get("context_decision") or "") == "blocked":
        return True

    failure_code = _grounding_failure_code(state)
    if failure_code in _FALLBACK_ELIGIBLE_GROUNDING_FAILURE_CODES:
        return True

    if not _has_grounded_tables(state) and not _has_generated_sql(state):
        failure = _grounding_failure(state)
        if failure_code in _FALLBACK_BLOCKED_GROUNDING_FAILURE_CODES:
            return False
        if failure.get("retryable"):
            return False
        return True

    return False


def _catalog_pins_from_state(state: Mapping[str, Any]) -> dict[str, Any]:
    pins: dict[str, Any] = {}
    for key in (
        "catalog_source",
        "metakb_catalog_id",
        "metakb_generation",
        "metakb_snapshot_fingerprint",
        "metakb_scope_fingerprint",
        "metakb_omissions",
        "jev_catalog_fingerprint",
        "jev_compiler_version",
        "snapshot_id",
    ):
        val = state.get(key)
        if val is not None and val != "":
            pins[key] = val
    jev_restored = jev_pins_from_state(state)
    if jev_restored and (
        str(pins.get("catalog_source") or state.get("catalog_source") or "") == "jev_luna"
        or should_restore_jev_catalog_source(state)
        or (
            not state.get("direct_simple_nlsql_fallback")
            and str(state.get("catalog_source") or "") in STALE_MAIN_PATH_CATALOG_SOURCES
            and jev_restored.get("jev_catalog_fingerprint")
        )
    ):
        pins.update(jev_restored)
    restored = metakb_pins_from_state(state)
    if restored:
        src = str(pins.get("catalog_source") or state.get("catalog_source") or "")
        if (
            src == "metakb"
            or should_restore_metakb_catalog_source(state)
            or (
                not state.get("direct_simple_nlsql_fallback")
                and src in STALE_MAIN_PATH_CATALOG_SOURCES
            )
        ):
            pins.update(restored)
    return pins


def should_try_catalog_graph_fallback(
    state: NLSQLState | Mapping[str, Any],
    config: Mapping[str, Any] | None = None,
) -> bool:
    """Governed graph failed — try catalog-direct before schema explorer (issue 3)."""
    if not NLSQL_CATALOG_GRAPH_FALLBACK_ENABLED:
        return False
    if state.get("direct_simple_nlsql_fallback"):
        return False
    if (state.get("fallback_trace") or {}).get("aborted"):
        return False

    configurable = (config or {}).get("configurable") or {}
    connection = configurable.get("connection")
    catalog_snapshot = configurable.get("catalog_snapshot")
    db_type = str(
        state.get("db_type") or getattr(connection, "type", None) or "mysql"
    )

    from knowledge_base.governance.readiness_service import catalog_direct_can_run

    return catalog_direct_can_run(
        db_type=db_type,
        catalog_snapshot=catalog_snapshot,
        catalog_pins=_catalog_pins_from_state(state),
        connection_error=state.get("connection_error"),
        connection_obj=connection,
        run_sql=str(state.get("run_sql") or ""),
        is_resume=False,
        is_skip=False,
        use_full_nlsql_graph=False,
    )


def should_trigger_simple_nlsql_fallback(
    state: NLSQLState | Mapping[str, Any],
    *,
    after_validation: bool = False,
) -> bool:
    """Return True when the outer graph should route to fallback_prepare.

    When ``after_validation`` is True, exhausted main-path SQL validation is an
    eligible trigger even if ``generated_sql`` is still set (handoff clears it).
    """
    validation_exhausted = after_validation and _validation_exhausted(state)
    if not _passes_global_gates(state, allow_generated_sql=validation_exhausted):
        return False
    if validation_exhausted:
        return True
    return _has_failure_signal(state)


__all__ = [
    "MAX_SQL_VALIDATION_RETRIES",
    "should_try_catalog_graph_fallback",
    "should_trigger_simple_nlsql_fallback",
]
