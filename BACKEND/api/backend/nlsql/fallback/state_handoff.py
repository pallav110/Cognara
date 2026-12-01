"""State preserve/reset contract for main-path → simple_nlsql fallback handoff."""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.runnables import RunnableConfig

from nlsql.fallback.question import build_fallback_explorer_question
from nlsql.state import NLSQLState
from simple_nlsql.catalog_pins import (
    jev_pins_from_state,
    metakb_pins_from_state,
    metakb_visible_catalog_tables,
    should_restore_jev_catalog_source,
    should_restore_metakb_catalog_source,
)
from simple_nlsql.settings import SIMPLE_NLSQL_JOIN_POLICY

_log = logging.getLogger(__name__)


class FallbackNotReadyError(ValueError):
    """Raised when fallback cannot start safely."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# Shared turn context — read-only for fallback; never cleared at handoff (§3.3).
PRESERVE_KEYS: frozenset[str] = frozenset(
    {
        "query",
        "explorer_question",
        "structured_intent",
        "clarification_pairs",
        "session_goal",
        "planner_clarification_notes",
        "intent_classification",
        "follow_up_type",
        "company_code",
        "connection_id",
        "user_id",
        "user_name",
        "user_localtime",
        "user_tz",
        "db_session_id",
        "chat_history",
        "response_style",
        "user_tone",
        "greeting_context",
        "effective_tables",
        "available_tables",
        "sql_dialect",
        "db_type",
        "sql_only",
        "bypass_interrupts",
    }
)

# Main-path artifacts — cleared at handoff so fallback does not consume stale outputs (§3.4).
RESET_KEYS: frozenset[str] = frozenset(
    {
        "final_response",
        "generated_sql",
        "validation_passed",
        "validation_errors",
        "join_guardrail_blocked",
        "query_result",
        "rows_count",
        "execution_error",
        "raw_execution_error",
        "assembled_context",
        "planner_context",
        "investigation_plan",
        "schema_commitments",
        "join_proofs",
        "join_conditions",
        "grounded_tables",
        "column_context",
        "context_decision",
        "context_gaps",
        "context_conflicts",
        "grounding_failure",
        "schema_explorer_trace",
        "sql_retry_count",
        "reflection_count",
        "reflection_decision",
        "reflection_feedback",
        "reflection_strategy",
    }
)

_RESET_DEFAULTS: dict[str, Any] = {
    "final_response": "",
    "generated_sql": "",
    "validation_passed": False,
    "validation_errors": [],
    "join_guardrail_blocked": False,
    "query_result": [],
    "rows_count": 0,
    "execution_error": None,
    "raw_execution_error": None,
    "assembled_context": None,
    "planner_context": None,
    "investigation_plan": {},
    "schema_commitments": [],
    "join_proofs": {},
    "join_conditions": [],
    "grounded_tables": [],
    "column_context": {},
    "context_decision": None,
    "context_gaps": [],
    "context_conflicts": [],
    "grounding_failure": {},
    "schema_explorer_trace": {},
    "sql_retry_count": 0,
    "reflection_count": 0,
    "reflection_decision": "",
    "reflection_feedback": [],
    "reflection_strategy": "",
}


def resolve_explorer_tables(state: NLSQLState) -> list[str]:
    """Tables for explorer/snapshot scope: prefer full catalog over selected subset."""
    available = [str(t) for t in (state.get("available_tables") or []) if str(t).strip()]
    if available:
        return available
    return [str(t) for t in (state.get("effective_tables") or []) if str(t).strip()]


async def resolve_catalog_tables(
    state: NLSQLState,
    config: RunnableConfig | dict | None = None,
) -> list[str]:
    """Full RBAC introspection catalog (not is_selected subset)."""
    available = [str(t) for t in (state.get("available_tables") or []) if str(t).strip()]
    if available:
        return available
    return await _resolve_catalog_tables_from_rbac(state, config)


async def resolve_effective_tables(
    state: NLSQLState,
    config: RunnableConfig | dict | None = None,
) -> list[str]:
    """Resolve RBAC table scope: effective_tables → available_tables → RBAC resolve."""
    effective = [str(t) for t in (state.get("effective_tables") or []) if str(t).strip()]
    if effective:
        return effective

    available = [str(t) for t in (state.get("available_tables") or []) if str(t).strip()]
    if available:
        return available

    return await _resolve_effective_tables_from_rbac(state, config)


async def _resolve_catalog_tables_from_rbac(
    state: NLSQLState,
    config: RunnableConfig | dict | None = None,
) -> list[str]:
    configurable = ((config or {}).get("configurable") or {}) if isinstance(config, dict) else {}
    db = configurable.get("db")
    user = configurable.get("user")
    connection = configurable.get("connection")
    if db is None or user is None or connection is None:
        return []

    try:
        conn_id = int(state.get("connection_id") or 0)
    except (TypeError, ValueError):
        return []
    if conn_id <= 0:
        return []

    from nlsql.agent_core.tools import get_langchain_db
    from services.schema_cache import get_cached_table_names

    langchain_db = get_langchain_db(conn_id)
    if langchain_db is None:
        return []

    try:
        user_id_raw = state.get("user_id")
        if user_id_raw is not None and str(user_id_raw).isdigit():
            user_id = int(user_id_raw)
        else:
            user_id = int(getattr(user, "id", 0) or 0)
        raw_tables = await get_cached_table_names(conn_id, langchain_db, user_id)
        return [str(t) for t in raw_tables if str(t).strip()]
    except Exception as exc:
        _log.warning("[fallback] catalog table resolve failed: %s", exc)
        return []


async def _resolve_effective_tables_from_rbac(
    state: NLSQLState,
    config: RunnableConfig | dict | None = None,
) -> list[str]:
    configurable = ((config or {}).get("configurable") or {}) if isinstance(config, dict) else {}
    db = configurable.get("db")
    user = configurable.get("user")
    connection = configurable.get("connection")
    if db is None or user is None or connection is None:
        return []

    try:
        conn_id = int(state.get("connection_id") or 0)
    except (TypeError, ValueError):
        return []
    if conn_id <= 0:
        return []

    from nlsql.agent_core.tools import get_langchain_db
    from services.schema_cache import get_cached_table_names
    from services.table_recommendation_service import ensure_effective_table_names

    langchain_db = get_langchain_db(conn_id)
    if langchain_db is None:
        return []

    try:
        user_id_raw = state.get("user_id")
        if user_id_raw is not None and str(user_id_raw).isdigit():
            user_id = int(user_id_raw)
        else:
            user_id = int(getattr(user, "id", 0) or 0)
        raw_tables = await get_cached_table_names(conn_id, langchain_db, user_id)
        return await ensure_effective_table_names(
            db,
            user=user,
            connection=connection,
            available_table_names=raw_tables,
        )
    except Exception as exc:
        _log.warning("[fallback] RBAC table resolve failed: %s", exc)
        return []


async def validate_fallback_readiness(
    state: NLSQLState,
    config: RunnableConfig | dict | None = None,
) -> None:
    """Fail closed when fallback prerequisites are missing (§11.2)."""
    if state.get("mini_explainer_pending_clarification"):
        raise FallbackNotReadyError(
            "PENDING_MINI_EXPLAINER_CLARIFICATION",
            "I still need your answer to a clarification question before I can continue.",
        )
    if state.get("mini_explainer_pending_intent_clarification"):
        raise FallbackNotReadyError(
            "PENDING_MINI_EXPLAINER_INTENT_CLARIFICATION",
            "I still need your answer to a clarification question before I can continue.",
        )

    structured_intent = state.get("structured_intent")
    if structured_intent is None:
        raise FallbackNotReadyError(
            "MISSING_STRUCTURED_INTENT",
            "I couldn't prepare an alternate approach for this question. Please try again.",
        )
    if state.get("direct_simple_nlsql_fallback") and not structured_intent:
        _log.warning(
            "[fallback] direct simple-nlsql handoff with empty structured_intent; "
            "phase1 should run before fallback_prepare"
        )

    if not str(state.get("company_code") or "").strip():
        raise FallbackNotReadyError(
            "MISSING_COMPANY_CODE",
            "I couldn't prepare an alternate approach for this question. Please try again.",
        )
    if not str(state.get("connection_id") or "").strip():
        raise FallbackNotReadyError(
            "MISSING_CONNECTION_ID",
            "I couldn't prepare an alternate approach for this question. Please try again.",
        )

    configurable = ((config or {}).get("configurable") or {}) if isinstance(config, dict) else {}
    if configurable.get("connection") is None:
        raise FallbackNotReadyError(
            "MISSING_CONNECTION_CONFIG",
            "I couldn't prepare an alternate approach for this question. Please try again.",
        )

    if not await resolve_effective_tables(state, config):
        raise FallbackNotReadyError(
            "EMPTY_EFFECTIVE_TABLES",
            "I couldn't find any accessible tables to explore for this question.",
        )


async def prepare_fallback_state(
    state: NLSQLState,
    config: RunnableConfig | dict | None = None,
) -> dict[str, Any]:
    """Reset main-path failure artifacts and initialize fallback fields (§3.6)."""
    resolved_effective_tables = await resolve_effective_tables(state, config)
    catalog_source = str(state.get("catalog_source") or "")
    if catalog_source in {"metakb", "jev_luna", "kb_chat"}:
        # Router sets available_tables to the connection-visible catalog; effective_tables
        # may be a narrower is_selected subset. Explorer needs the visible catalog to
        # discover joins (e.g. products/category tables not in the selected subset).
        explorer_tables = metakb_visible_catalog_tables(state)
        if not explorer_tables:
            explorer_tables = list(resolved_effective_tables)
    else:
        explorer_tables = resolve_explorer_tables(state)
        if not explorer_tables:
            explorer_tables = await resolve_catalog_tables(state, config)
        if not explorer_tables:
            explorer_tables = list(resolved_effective_tables)
    grounding_failure = dict(state.get("grounding_failure") or {})

    updates: dict[str, Any] = {key: _RESET_DEFAULTS[key] for key in RESET_KEYS}
    updates.update(
        {
            "fallback_attempted": True,
            "fallback_source": "simple_nlsql",
            "explorer_question": build_fallback_explorer_question(state),
            "join_execution_policy": SIMPLE_NLSQL_JOIN_POLICY,
            "skip_join_guardrail": False,
            "effective_tables": explorer_tables,
            "fallback_trace": {
                "trigger": _build_trigger_trace(state),
                "main_grounded_tables": list(state.get("grounded_tables") or []),
                "clarification_count": len(state.get("clarification_pairs") or []),
                "grounding_failure": grounding_failure or None,
            },
        }
    )
    if explorer_tables and not (state.get("available_tables") or []):
        updates["available_tables"] = explorer_tables
    if should_restore_jev_catalog_source(state):
        restored = jev_pins_from_state(state)
        if restored is not None:
            updates.update(restored)
            updates["schema_explorer_blocked"] = False
            updates["schema_explorer_blocked_message"] = ""
            updates.pop("final_response", None)
    elif should_restore_metakb_catalog_source(state):
        restored = metakb_pins_from_state(state)
        if restored is not None:
            updates.update(restored)
            updates["schema_explorer_blocked"] = False
            updates["schema_explorer_blocked_message"] = ""
            updates.pop("final_response", None)

    # Group chat: grounding may re-pin connection_id to the grounded member while
    # router MetaKB pins still belong to the group anchor. Refresh pins for the
    # active connection so explorer snapshot_id matches the catalog we load.
    if state.get("group_id"):
        pin_refresh = await _refresh_group_metakb_pins(
            {**state, **updates},
            config,
            explorer_tables=explorer_tables,
        )
        if pin_refresh:
            updates.update(pin_refresh)
            updates["schema_explorer_blocked"] = False
            updates["schema_explorer_blocked_message"] = ""
    return updates


async def _refresh_group_metakb_pins(
    state: NLSQLState,
    config: RunnableConfig | dict | None,
    *,
    explorer_tables: list[str],
) -> dict[str, Any]:
    configurable = ((config or {}).get("configurable") or {}) if isinstance(config, dict) else {}
    db = configurable.get("db")
    if db is None:
        return {}
    company_code = str(state.get("company_code") or "").strip()
    try:
        connection_id = int(state.get("connection_id") or 0)
    except (TypeError, ValueError):
        return {}
    if not company_code or connection_id <= 0:
        return {}
    tables = [t for t in (explorer_tables or []) if str(t).strip()]
    if not tables:
        tables = metakb_visible_catalog_tables(state)
    if not tables:
        return {}
    try:
        from simple_nlsql.catalog_resolve import resolve_catalog_context

        _readiness, _catalog, pins = await resolve_catalog_context(
            db,
            company_code=company_code,
            connection_id=connection_id,
            effective_tables=tables,
        )
        if pins.get("catalog_source") in {"metakb", "jev_luna"} and pins.get("snapshot_id"):
            _log.info(
                "[fallback] refreshed MetaKB pins for group member connection_id=%s snapshot_id=%s",
                connection_id,
                pins.get("snapshot_id"),
            )
            return pins
    except Exception as exc:
        _log.warning(
            "[fallback] group MetaKB pin refresh failed connection_id=%s: %s",
            connection_id,
            exc,
        )
    return {}


def _build_trigger_trace(state: NLSQLState) -> dict[str, Any]:
    from nlsql.fallback.trigger import _validation_exhausted

    grounding_failure = dict(state.get("grounding_failure") or {})
    context_decision = state.get("context_decision")
    if _validation_exhausted(state):
        abort_stage = "validation_exhausted"
    elif str(context_decision or "") == "blocked":
        abort_stage = "supervisor_end"
    else:
        abort_stage = "grounding"
    return {
        "grounding_failure_code": grounding_failure.get("code"),
        "commitment_status": state.get("commitment_status"),
        "context_decision": context_decision,
        "abort_stage": abort_stage,
        "sql_retry_count": state.get("sql_retry_count") or 0,
        "validation_errors": list(state.get("validation_errors") or []),
    }
