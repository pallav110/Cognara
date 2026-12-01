"""Grain-aware result reflector for simple_nlsql (isolated from nlsql.post_graph.reflector)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict

from nlsql.agent_core.reasoning import ainvoke_with_reasoning_stream
from services.llm_provider import get_llm_reasoning
from simple_nlsql import settings as simple_nlsql_settings
from simple_nlsql.grain_conflict import apply_grain_conflict_bypass, detect_grain_conflict
from simple_nlsql.prompts import GRAIN_REFLECTOR_SYSTEM_PROMPT
from simple_nlsql.schema_explorer.grain_structure import format_structural_grain_section
from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain
from simple_nlsql.schema_explorer.contracts import ExplorerResult
from simple_nlsql.state import SimpleNLSQLState
from simple_nlsql.validation_reexplore import validation_reexplore_target

_log = logging.getLogger("simple_nlsql.reflector")

MAX_REFLECTIONS = 2

_GRAIN_SAFE_JOIN_RETRY_HINT = (
    "Performance repair: compute each measure in its own CTE at the correct grain; "
    "when linking an entity to a secondary metric through a bridge key, dedupe "
    "(entity_key, bridge_key) before joining the secondary table; join aggregated "
    "CTEs on shared keys only; never join at detail/line grain and fix duplication "
    "with DISTINCT afterward (aggregate-then-join, not join-then-deduplicate)."
)

_QUERY_TIMEOUT_MARKERS = (
    "timeout",
    "timed out",
    "3024",
    "1317",
    "57014",
    "maximum statement execution time",
    "query execution was interrupted",
    "execution time exceeded",
    "statement timeout",
    "max_statement_time",
)


def _is_query_timeout_error(*messages: str | None) -> bool:
    text = " ".join(str(message or "") for message in messages).lower()
    if not text.strip():
        return False
    return any(marker in text for marker in _QUERY_TIMEOUT_MARKERS)


def _execution_retry_feedback(
    execution_error: str | None,
    raw_err: str | None,
) -> list[str]:
    err_msg = f"Previous SQL failed at execution: {execution_error}"
    if raw_err:
        err_msg += f" (Technical details: {raw_err})"
    feedback = [err_msg]
    if _is_query_timeout_error(execution_error, raw_err):
        feedback.append(_GRAIN_SAFE_JOIN_RETRY_HINT)
    return feedback


class GrainReflection(BaseModel):
    # OpenAI Responses strict JSON schema requires additionalProperties=false.
    model_config = ConfigDict(extra="forbid")

    action: Literal["proceed", "retry_same_grain", "retry_alt_grain", "re_explore"]
    reason: str
    fix_hint: str = ""
    next_grain_id: str = ""
    result_plausible: bool = False


def _active_grain(state: SimpleNLSQLState) -> CandidateGrain | None:
    grains = state.get("candidate_grains") or []
    index = int(state.get("active_grain_index") or 0)
    if not grains or index < 0 or index >= len(grains):
        return None
    return CandidateGrain.model_validate(grains[index])


def _tried_grain_ids(state: SimpleNLSQLState) -> set[str]:
    tried: set[str] = set()
    for entry in state.get("tried_grains") or []:
        if isinstance(entry, dict) and entry.get("grain_id"):
            tried.add(str(entry["grain_id"]))
    active = _active_grain(state)
    if active is not None:
        tried.add(active.grain_id)
    return tried


def _unused_grains(state: SimpleNLSQLState) -> list[CandidateGrain]:
    tried = _tried_grain_ids(state)
    unused: list[CandidateGrain] = []
    for payload in state.get("candidate_grains") or []:
        grain = CandidateGrain.model_validate(payload)
        if grain.grain_id not in tried:
            unused.append(grain)
    return unused


def has_unused_grains(state: SimpleNLSQLState) -> bool:
    return bool(_unused_grains(state))


def can_switch_grain(state: SimpleNLSQLState) -> bool:
    """True when another grain may be attempted without exceeding reflection budget."""
    return has_unused_grains(state) and int(state.get("reflection_count") or 0) < MAX_REFLECTIONS


def _row_measure_value(row: Any, metric_column: str) -> float | None:
    if not isinstance(row, dict) or not metric_column:
        return None
    target = metric_column.lower()
    for key, value in row.items():
        if str(key).lower() != target:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def _has_nonzero_measure(sample: list[Any], metric_column: str) -> bool:
    if not sample:
        return False
    if not metric_column:
        return True
    for row in sample:
        value = _row_measure_value(row, metric_column)
        if value is not None and value != 0:
            return True
    return False


def _snapshot_from_state(state: SimpleNLSQLState, grain_id: str) -> dict[str, Any]:
    return {
        "sql": state.get("generated_sql") or "",
        "query_result": list(state.get("query_result") or []),
        "rows_count": int(state.get("rows_count") or 0),
        "grain_id": grain_id,
        "metric_column": (_active_grain(state).metric_column if _active_grain(state) else ""),
    }


def _snapshot_quality(snapshot: dict[str, Any]) -> tuple[int, int, int]:
    rows_count = int(snapshot.get("rows_count") or 0)
    metric_column = str(snapshot.get("metric_column") or "")
    sample = snapshot.get("query_result") or []
    nonzero_measure = 1 if _has_nonzero_measure(sample[:5], metric_column) else 0
    has_rows = 1 if rows_count > 0 else 0
    return (nonzero_measure, has_rows, rows_count)


def _snapshot_beats(candidate: dict[str, Any], incumbent: dict[str, Any] | None) -> bool:
    if not incumbent:
        return True
    return _snapshot_quality(candidate) > _snapshot_quality(incumbent)


def _maybe_update_best_snapshot(
    state: SimpleNLSQLState,
    *,
    grain_id: str,
) -> dict[str, Any]:
    current = _snapshot_from_state(state, grain_id)
    best = dict(state.get("best_result_snapshot") or {})
    if _snapshot_beats(current, best or None):
        return current
    return best


def _updates_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    if not snapshot:
        return {}
    return {
        "generated_sql": snapshot.get("sql", ""),
        "query_result": list(snapshot.get("query_result") or []),
        "rows_count": int(snapshot.get("rows_count") or 0),
    }


def _restore_best_snapshot(state: SimpleNLSQLState) -> dict[str, Any]:
    return _updates_from_snapshot(dict(state.get("best_result_snapshot") or {}))


def _would_exceed_reflection_budget(reflection_count: int) -> bool:
    return reflection_count + 1 > MAX_REFLECTIONS


def proceed_with_best_snapshot(
    state: SimpleNLSQLState,
    *,
    grain_id: str = "",
    best_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Proceed to synthesiser, restoring best rows when the current attempt is weaker."""
    if not grain_id:
        active = _active_grain(state)
        grain_id = active.grain_id if active else ""
    if best_snapshot is None:
        best_snapshot = _maybe_update_best_snapshot(state, grain_id=grain_id)
    updates: dict[str, Any] = {
        "reflection_decision": "proceed",
        "reflection_strategy": "",
        "best_result_snapshot": best_snapshot,
    }
    restored_rows = 0
    if best_snapshot:
        current = _snapshot_from_state(state, grain_id)
        if not _snapshot_beats(current, best_snapshot):
            updates.update(_updates_from_snapshot(best_snapshot))
            restored_rows = int(best_snapshot.get("rows_count") or 0)
    effective_rows = restored_rows or int(state.get("rows_count") or 0)
    if effective_rows > 0:
        updates["validation_passed"] = True
        updates["validation_errors"] = []
    return updates


def _grain_index_by_id(state: SimpleNLSQLState, grain_id: str) -> int | None:
    for index, payload in enumerate(state.get("candidate_grains") or []):
        if str(payload.get("grain_id")) == grain_id:
            return index
    return None


def _explorer_result(state: SimpleNLSQLState) -> ExplorerResult | None:
    payload = state.get("schema_explorer_result") or {}
    try:
        return ExplorerResult.model_validate(payload)
    except Exception:
        return None


def _unread_candidates(state: SimpleNLSQLState) -> list[str]:
    result = _explorer_result(state)
    if result is None:
        return []
    return list(result.unread_candidates or [])


def _record_tried_grain(state: SimpleNLSQLState, *, grain_id: str, reason: str) -> dict[str, Any]:
    active = _active_grain(state)
    return {
        "grain_id": grain_id,
        "fact_table": active.fact_table if active else "",
        "metric_column": active.metric_column if active else "",
        "sql": state.get("generated_sql") or "",
        "rows_count": int(state.get("rows_count") or 0),
        "reason": reason,
        "query_result": list(state.get("query_result") or [])[:5],
        "score": active.score if active else 0,
    }


async def _maybe_resolve_grain_conflict(state: SimpleNLSQLState) -> dict[str, Any]:
    question = detect_grain_conflict(state)
    if not question:
        return {}
    if state.get("bypass_interrupts"):
        return apply_grain_conflict_bypass(state)
    await adispatch_custom_event(
        "grain_conflict_clarification",
        {"question": question, "source": "grain_conflict"},
    )
    answer = interrupt(
        {
            "type": "clarification",
            "question": question,
            "source": "grain_conflict",
        }
    )
    answer_text = str(answer or "").strip()
    if not answer_text:
        return apply_grain_conflict_bypass(state)
    clarified_query = str(state.get("query") or "").strip()
    if answer_text:
        clarified_query = f"{clarified_query}\n\nGrain clarification: {answer_text}"
    return {"query": clarified_query}


def _next_unused_grain_index(state: SimpleNLSQLState, grain_id: str = "") -> int | None:
    if grain_id:
        found = _grain_index_by_id(state, grain_id)
        if found is not None and grain_id not in _tried_grain_ids(state):
            return found
    for index, payload in enumerate(state.get("candidate_grains") or []):
        grain = CandidateGrain.model_validate(payload)
        if grain.grain_id not in _tried_grain_ids(state):
            return index
    return None


def _retry_alt_grain_updates(
    state: SimpleNLSQLState,
    *,
    grain_id: str,
    reason: str,
    reflection_count: int,
    best_snapshot: dict[str, Any],
    strategy_source: str,
    next_grain_id: str = "",
) -> dict[str, Any] | None:
    next_index = _next_unused_grain_index(state, next_grain_id)
    if next_index is None:
        return None

    tried_entry = _record_tried_grain(state, grain_id=grain_id, reason=reason)
    tried_grains = list(state.get("tried_grains") or [])
    tried_grains.append(tried_entry)

    _log.warning(
        "[reflector] RETRY_ALT_GRAIN (%s): %s index=%d (retry %d/%d)",
        strategy_source,
        reason,
        next_index,
        reflection_count + 1,
        MAX_REFLECTIONS,
    )
    return {
        "reflection_decision": "retry",
        "reflection_strategy": "retry_alt_grain",
        "reflection_count": reflection_count + 1,
        "active_grain_index": next_index,
        "tried_grains": tried_grains,
        "reflection_feedback": [],
        "validation_errors": [],
        "validation_passed": False,
        "sql_retry_count": 0,
        "best_result_snapshot": best_snapshot,
    }


def _re_explore_updates(
    state: SimpleNLSQLState,
    *,
    table: str,
    reason: str,
    reflection_count: int,
    best_snapshot: dict[str, Any],
    strategy_source: str,
    grain_id: str = "",
) -> dict[str, Any]:
    tried_entry = _record_tried_grain(state, grain_id=grain_id, reason=reason)
    tried_grains = list(state.get("tried_grains") or [])
    tried_grains.append(tried_entry)
    _log.warning(
        "[reflector] RE_EXPLORE (%s): %s table=%s (retry %d/%d)",
        strategy_source,
        reason,
        table,
        reflection_count + 1,
        MAX_REFLECTIONS,
    )
    return {
        "reflection_decision": "retry",
        "reflection_strategy": "re_explore",
        "reflection_count": reflection_count + 1,
        "explorer_required_reads": [table],
        "tried_grains": tried_grains,
        "reflection_feedback": [],
        "validation_errors": [],
        "sql_retry_count": 0,
        "best_result_snapshot": best_snapshot,
    }


def build_grain_reflector_user_message(state: SimpleNLSQLState) -> str:
    intent = state.get("structured_intent") or {}
    active = _active_grain(state)
    unused = _unused_grains(state)
    tried = state.get("tried_grains") or []
    sample = (state.get("query_result") or [])[:5]
    assumptions = str(state.get("sql_explanation") or "").strip()
    assumption_lines = [line.strip() for line in assumptions.split(";") if line.strip()]

    lines = [
        f"Question: {state.get('query', '')}",
        (
            "Intent: "
            f"metric={intent.get('metric', '')} "
            f"dimensions={intent.get('dimensions', [])} "
            f"output_preference={intent.get('output_preference', '')} "
            f"summary={intent.get('summary', '')}"
        ),
    ]

    if active is not None:
        lines.append(
            "Active grain: "
            f"{active.grain_id} fact={active.fact_table} "
            f"metric={active.metric_column} dimension={active.dimension_table or 'none'}"
        )
    else:
        lines.append("Active grain: none")

    lines.append("")
    lines.append("Unused grains:")
    if unused:
        for grain in unused:
            lines.append(
                f"- {grain.grain_id} fact={grain.fact_table} "
                f"metric={grain.metric_column} notes={grain.notes or 'none'}"
            )
    else:
        lines.append("- none")

    unread = _unread_candidates(state)
    lines.append("")
    lines.append("Unread candidates:")
    if unread:
        for table_name in unread:
            lines.append(f"- {table_name}")
    else:
        lines.append("- none")

    explorer = _explorer_result(state)
    if explorer is not None:
        structural = format_structural_grain_section(
            explorer.observed_catalog,
            explorer.dangling_keys,
            str(state.get("query") or ""),
            structured_intent=state.get("structured_intent"),
        )
        if structural:
            lines.append("")
            lines.extend(structural)

    lines.append("")
    lines.append("Tried grains:")
    if tried:
        for entry in tried:
            if not isinstance(entry, dict):
                continue
            lines.append(
                f"- {entry.get('grain_id', '?')} rows={entry.get('rows_count', 0)} "
                f"reason={entry.get('reason', '')}"
            )
    else:
        lines.append("- none")

    lines.extend(
        [
            "",
            "SQL:",
            str(state.get("generated_sql") or ""),
            "",
            "Assumptions:",
        ]
    )
    if assumption_lines:
        lines.extend(f"- {line}" for line in assumption_lines)
    else:
        lines.append("- none")

    lines.extend(
        [
            "",
            f"Row count: {state.get('rows_count', 0)}",
            f"Execution error: {state.get('execution_error') or 'none'}",
            f"Sample rows: {sample}",
        ]
    )
    return "\n".join(lines)


async def reflector_node(state: SimpleNLSQLState) -> dict:
    reflection_count = int(state.get("reflection_count") or 0)
    execution_error = state.get("execution_error")
    active = _active_grain(state)
    grain_id = active.grain_id if active else ""

    _log.info(
        "[reflector] START count=%d rows=%d error=%s grain=%s",
        reflection_count,
        state.get("rows_count") or 0,
        bool(execution_error),
        grain_id or "none",
    )
    await adispatch_custom_event("reflection_start", {"iteration": reflection_count + 1})

    best_snapshot = _maybe_update_best_snapshot(state, grain_id=grain_id)

    if reflection_count >= MAX_REFLECTIONS:
        _log.warning("[reflector] BUDGET_EXHAUSTED (max=%d)", MAX_REFLECTIONS)
        await adispatch_custom_event(
            "reflection_decision",
            {"action": "proceed", "reason": "budget", "strategy": "budget_exhausted"},
        )
        return proceed_with_best_snapshot(
            state,
            grain_id=grain_id,
            best_snapshot=best_snapshot,
        )

    validation_errors = [
        str(err).strip()
        for err in (state.get("validation_errors") or [])
        if str(err).strip()
    ]
    reexplore_table = validation_reexplore_target(state)
    if (
        not state.get("validation_passed", True)
        and validation_errors
        and not execution_error
        and reexplore_table
    ):
        reason = "Validator rejected SQL: " + "; ".join(validation_errors[:2])
        if _would_exceed_reflection_budget(reflection_count):
            await adispatch_custom_event(
                "reflection_decision",
                {"action": "proceed", "reason": reason, "strategy": "budget_exhausted"},
            )
            return proceed_with_best_snapshot(
                state,
                grain_id=grain_id,
                best_snapshot=best_snapshot,
            )
        reexplore_updates = _re_explore_updates(
            state,
            table=reexplore_table,
            reason=reason,
            reflection_count=reflection_count,
            best_snapshot=best_snapshot,
            strategy_source="validator_exhausted",
            grain_id=grain_id,
        )
        await adispatch_custom_event(
            "reflection_decision",
            {
                "action": "retry",
                "reason": reason,
                "strategy": "re_explore",
                "source": "validator_exhausted",
                "required_read": reexplore_table,
            },
        )
        return reexplore_updates
    if (
        not state.get("validation_passed", True)
        and validation_errors
        and not execution_error
        and can_switch_grain(state)
    ):
        reason = "Validator rejected SQL: " + "; ".join(validation_errors[:2])
        if _would_exceed_reflection_budget(reflection_count):
            await adispatch_custom_event(
                "reflection_decision",
                {"action": "proceed", "reason": reason, "strategy": "budget_exhausted"},
            )
            return proceed_with_best_snapshot(
                state,
                grain_id=grain_id,
                best_snapshot=best_snapshot,
            )
        alt_updates = _retry_alt_grain_updates(
            state,
            grain_id=grain_id,
            reason=reason,
            reflection_count=reflection_count,
            best_snapshot=best_snapshot,
            strategy_source="validator_exhausted",
        )
        if alt_updates is not None:
            await adispatch_custom_event(
                "reflection_decision",
                {
                    "action": "retry",
                    "reason": reason,
                    "strategy": "retry_alt_grain",
                    "source": "validator_exhausted",
                    "next_grain_index": alt_updates["active_grain_index"],
                },
            )
            return alt_updates

    if execution_error:
        raw_err = state.get("raw_execution_error")
        retry_feedback = _execution_retry_feedback(execution_error, raw_err)
        if _would_exceed_reflection_budget(reflection_count):
            _log.warning(
                "[reflector] EXECUTION_ERROR_BUDGET_CLAMP (max=%d)",
                MAX_REFLECTIONS,
            )
            await adispatch_custom_event(
                "reflection_decision",
                {"action": "proceed", "reason": "execution_error", "strategy": "budget_exhausted"},
            )
            return proceed_with_best_snapshot(
                state,
                grain_id=grain_id,
                best_snapshot=best_snapshot,
            )
        _log.warning(
            "[reflector] EXECUTION_ERROR_RETRY (retry %d/%d)",
            reflection_count + 1,
            MAX_REFLECTIONS,
        )
        await adispatch_custom_event(
            "reflection_decision",
            {"action": "retry", "reason": "execution_error", "strategy": "retry_same_grain"},
        )
        return {
            "reflection_decision": "retry",
            "reflection_strategy": "retry_same_grain",
            "reflection_count": reflection_count + 1,
            "reflection_feedback": retry_feedback,
            "validation_errors": retry_feedback,
            "execution_error": None,
            "raw_execution_error": None,
            "sql_retry_count": 0,
            "best_result_snapshot": best_snapshot,
        }

    reflection: GrainReflection | None = None
    try:
        llm = get_llm_reasoning(effort="medium")
        reflection = await ainvoke_with_reasoning_stream(
            llm,
            [
                {"role": "system", "content": GRAIN_REFLECTOR_SYSTEM_PROMPT},
                {"role": "user", "content": build_grain_reflector_user_message(state)},
            ],
            GrainReflection,
            node="reflection",
            step="sql_generation",
            stream_reasoning=simple_nlsql_settings.SIMPLE_NLSQL_STREAM_REASONING,
        )
    except Exception as exc:
        _log.debug("[reflector] LLM_AUDIT_FAILED: %s (proceed anyway)", str(exc)[:60])
        await adispatch_custom_event(
            "reflection_decision",
            {"action": "proceed", "reason": "audit_failed"},
        )
        updates = proceed_with_best_snapshot(
            state,
            grain_id=grain_id,
            best_snapshot=best_snapshot,
        )
        return updates

    assert reflection is not None
    action = reflection.action
    reason = reflection.reason

    if action == "retry_alt_grain" and not _unused_grains(state):
        unread = _unread_candidates(state)
        if unread:
            action = "re_explore"
            reason = f"{reason} (no unused grains — re-explore {unread[0]})".strip()
        else:
            action = "proceed"
            reason = f"{reason} (no unused grains — clamped to proceed)".strip()

    if action in {"retry_same_grain", "retry_alt_grain", "re_explore"} and _would_exceed_reflection_budget(
        reflection_count
    ):
        _log.warning(
            "[reflector] LLM_RETRY_BUDGET_CLAMP action=%s (max=%d)",
            action,
            MAX_REFLECTIONS,
        )
        await adispatch_custom_event(
            "reflection_decision",
            {"action": "proceed", "reason": reason, "strategy": "budget_exhausted"},
        )
        return proceed_with_best_snapshot(
            state,
            grain_id=grain_id,
            best_snapshot=best_snapshot,
        )

    if action == "re_explore":
        unread = _unread_candidates(state)
        if not unread or _unused_grains(state):
            action = "proceed"
            reason = f"{reason} (re-explore unavailable — clamped to proceed)".strip()
        else:
            await adispatch_custom_event(
                "reflection_decision",
                {
                    "action": "retry",
                    "reason": reason,
                    "strategy": "re_explore",
                    "required_read": unread[0],
                },
            )
            return _re_explore_updates(
                state,
                table=unread[0],
                reason=reason,
                reflection_count=reflection_count,
                best_snapshot=best_snapshot,
                strategy_source="llm",
                grain_id=grain_id,
            )

    if action == "retry_same_grain":
        fix_hint = reflection.fix_hint.strip()
        _log.warning(
            "[reflector] RETRY_SAME_GRAIN: %s (retry %d/%d)",
            reason,
            reflection_count + 1,
            MAX_REFLECTIONS,
        )
        await adispatch_custom_event(
            "reflection_decision",
            {
                "action": "retry",
                "reason": reason,
                "strategy": "retry_same_grain",
                "grain_id": grain_id,
            },
        )
        feedback = [fix_hint] if fix_hint else [reason]
        return {
            "reflection_decision": "retry",
            "reflection_strategy": "retry_same_grain",
            "reflection_count": reflection_count + 1,
            "reflection_feedback": feedback,
            "validation_errors": [],
            "sql_retry_count": 0,
            "best_result_snapshot": best_snapshot,
        }

    if action == "retry_alt_grain":
        alt_updates = _retry_alt_grain_updates(
            state,
            grain_id=grain_id,
            reason=reason,
            reflection_count=reflection_count,
            best_snapshot=best_snapshot,
            strategy_source="llm",
            next_grain_id=reflection.next_grain_id.strip(),
        )
        if alt_updates is None:
            await adispatch_custom_event(
                "reflection_decision",
                {"action": "proceed", "reason": "no_unused_grain", "strategy": ""},
            )
            updates = proceed_with_best_snapshot(
                state,
                grain_id=grain_id,
                best_snapshot=best_snapshot,
            )
            return updates

        await adispatch_custom_event(
            "reflection_decision",
            {
                "action": "retry",
                "reason": reason,
                "strategy": "retry_alt_grain",
                "grain_id": grain_id,
                "next_grain_index": alt_updates["active_grain_index"],
            },
        )
        return alt_updates

    _log.info("[reflector] PROCEED: %s", reason)
    await adispatch_custom_event(
        "reflection_decision",
        {"action": "proceed", "reason": reason, "strategy": ""},
    )
    conflict_updates = await _maybe_resolve_grain_conflict(state)
    updates = {
        **proceed_with_best_snapshot(
            state,
            grain_id=grain_id,
            best_snapshot=best_snapshot,
        ),
        **conflict_updates,
    }
    return updates
