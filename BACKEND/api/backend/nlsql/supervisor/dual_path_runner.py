"""Run two grounded SQL arms for neck-and-neck table candidates.

shared_tables + option_a  vs  shared_tables + option_b
Each arm: grounding → phase2 → phase3 → phase5 → validator → executer (sequential).

# ponytail: skip planner (its interrupts); patch phase5 clarifications to no-op.
"""
from __future__ import annotations

import logging
from typing import Any

_log = logging.getLogger("nlsql.supervisor.dual_path_runner")


def _arm_table_set(shared: list[str], option: str) -> list[str]:
    tables = [t for t in shared if t]
    if option and option not in tables:
        tables.append(option)
    return tables


async def run_one_arm(base_state: dict, *, option: str, other: str, shared: list[str]) -> dict[str, Any]:
    """Generate + execute SQL for one disputed table. Never raises to caller."""
    from nlsql.supervisor.grounding_node import grounding_node
    from nlsql.supervisor.phase2_parallel import phase2_parallel_node
    from nlsql.supervisor.phase3_assembler import phase3_assembler_node
    from nlsql.supervisor.phase5_sql_gen import phase5_sql_gen_node
    from nlsql.post_graph.validator import validator_node
    from nlsql.post_graph.executer import executer_node

    tables = _arm_table_set(shared, option)
    hints = dict(base_state.get("hints") or {})
    table_hints = list(hints.get("table_hints") or [])
    exclude = list(hints.get("exclude_tables") or [])
    for t in tables:
        if t not in table_hints:
            table_hints.append(t)
    if other and other not in exclude:
        exclude.append(other)
    if other in table_hints:
        table_hints = [t for t in table_hints if t != other]
    hints["table_hints"] = table_hints
    hints["exclude_tables"] = exclude

    arm: dict[str, Any] = {
        **base_state,
        "hints": hints,
        "grounding_dual_candidates": None,
        "dual_path_results": None,
        "bypass_interrupts": True,
        "ambiguous_values": [],
        "plan_approved": True,
        "grounded_tables": [],
        "column_context": {},
        "join_conditions": [],
        "generated_sql": "",
        "query_result": [],
        "assembled_context": "",
        "validation_errors": [],
        "execution_error": None,
    }

    out: dict[str, Any] = {
        "option": option,
        "grounded_tables": tables,
        "sql": "",
        "query_result": [],
        "rows_count": 0,
        "error": None,
        "column_context": {},
        "join_conditions": [],
        "assembled_context": "",
    }

    try:
        gr = await grounding_node(arm)
        arm.update(gr)
        if gr.get("grounding_dual_candidates") or gr.get("stale_hint") or gr.get("grounding_conflict"):
            out["error"] = "arm grounding re-interrupted"
            out["grounded_tables"] = list(arm.get("grounded_tables") or tables)
            return out
        if not arm.get("grounded_tables"):
            out["error"] = "arm grounding returned no tables"
            return out

        arm.update(await phase2_parallel_node(arm))
        kb = dict(arm.get("kb_agent_result") or {})
        mandatory_filters = list(arm.get("mandatory_filters") or [])
        if mandatory_filters:
            kb["mandatory_filters"] = mandatory_filters
        arm["planner_context"] = {
            "grounded_tables": arm.get("grounded_tables") or [],
            "kb_results": kb,
            "filter_hints": list((base_state.get("hints") or {}).get("filter_hints") or []),
            "column_context": arm.get("column_context") or {},
            "join_conditions": arm.get("join_conditions") or [],
        }
        arm.update(await phase3_assembler_node(arm))
        arm.update(await phase5_sql_gen_node(arm))
        arm.update(await validator_node(arm))
        if arm.get("validation_passed") is not True:
            out["error"] = "; ".join(arm.get("validation_errors") or ["validation failed"])
            out["sql"] = arm.get("generated_sql") or ""
            out["grounded_tables"] = list(arm.get("grounded_tables") or tables)
            return out
        arm.update(await executer_node(arm))
    except Exception as e:
        _log.warning("[dual_path] arm option=%r failed: %s", option, e, exc_info=True)
        out["error"] = str(e)[:300]
        return out

    out.update({
        "grounded_tables": list(arm.get("grounded_tables") or tables),
        "sql": arm.get("generated_sql") or "",
        "query_result": arm.get("query_result") or [],
        "rows_count": int(arm.get("rows_count") or 0),
        "error": arm.get("execution_error"),
        "column_context": arm.get("column_context") or {},
        "join_conditions": arm.get("join_conditions") or [],
        "assembled_context": arm.get("assembled_context") or "",
    })
    return out


async def run_both_arms(base_state: dict, dual: dict) -> dict[str, Any]:
    """Sequential dual run (safer for DB pool / LLM rate limits)."""
    option_a = dual.get("option_a") or ""
    option_b = dual.get("option_b") or ""
    shared = list(dual.get("shared_tables") or [])
    scores = dual.get("scores") or {}

    path_a = await run_one_arm(base_state, option=option_a, other=option_b, shared=shared)
    path_b = await run_one_arm(base_state, option=option_b, other=option_a, shared=shared)

    return {
        "option_a": option_a,
        "option_b": option_b,
        "shared_tables": shared,
        "scores": scores,
        "paths": {
            "option_a": path_a,
            "option_b": path_b,
        },
    }
