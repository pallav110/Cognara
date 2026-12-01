"""Dynamic executor node — runs one or more plan steps per invocation.

Single-step mode: dispatches the current step and returns KB state updates.
Parallel mode: after foundation steps are done, batches all remaining
parallel-safe steps via asyncio.gather and executes them concurrently.
"""
import asyncio
import logging
from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.tool_registry import TOOL_REGISTRY, get_tool_description

_log = logging.getLogger("nlsql.agent_core.nodes.dynamic_executor")

# Tools that depend on earlier results (must run sequentially and first)
_FOUNDATION_TOOLS = {"kb_table_search", "kb_schema_fetch", "kb_column_search", "kb_join_discovery"}

# Tools that are independent of each other and safe to run concurrently
_PARALLEL_SAFE_TOOLS = {
    "kb_metric_lookup",
    "kb_constraint_lookup",
    "kb_derived_logic_lookup",
    "kb_business_rule_lookup",
    "kb_mandatory_filter_lookup",
    "kb_flow_lookup",
    "kb_kpi_lookup",
    "kb_role_mapping_lookup",
    "schema_graph_analysis",
}


def _step_has_data(tool_name: str, result: dict) -> bool:
    """Return True only when the tool actually returned useful data.

    Used by the validator to decide whether a missing assembled_context section
    is a real gap (data was found but not assembled) vs. expected absence (nothing
    in KB for this query).
    """
    if not result:
        return False
    _DATA_KEYS: dict[str, str] = {
        "kb_column_fetch":           "kb_columns",
        "kb_join_discovery":         "kb_joins",
        "kb_metric_lookup":          "kb_metrics",
        "kb_constraint_lookup":      "kb_constraints",
        "kb_derived_logic_lookup":   "kb_derived_logic",
        "kb_mandatory_filter_lookup": "mandatory_filters",
        "kb_business_rule_lookup":   "kb_constraints",
        "kb_flow_lookup":            "kb_flows",
        "kb_kpi_lookup":             "kb_kpis",
        "kb_role_mapping_lookup":    "kb_role_mappings",
        "schema_graph_analysis":     "kb_joins",
        "kb_schema_fetch":           "column_map",
        "kb_table_search":           "grounded_tables",
        "kb_column_search":          "kb_columns",
    }
    key = _DATA_KEYS.get(tool_name)
    if not key:
        return bool(result)
    val = result.get(key)
    if isinstance(val, list):
        return len(val) > 0
    if isinstance(val, dict):
        return len(val) > 0
    return bool(val)


def _build_step_result_summary(tool_name: str, result: dict, state: SQLAgentState) -> str:
    """Build a conversational reasoning message from tool results."""
    if not result:
        return "Step completed — no new context found (this may be expected)."

    if tool_name == "kb_table_search":
        tables = result.get("grounded_tables", [])
        if not tables:
            return (
                "The table search came up empty for these terms. "
                "That's unusual — the reflector will check if we need a broader search."
            )
        names = ", ".join(tables[:4]) + ("..." if len(tables) > 4 else "")
        return (
            f"Found {len(tables)} candidate table{'s' if len(tables) != 1 else ''}: {names}. "
            f"{'These look like the right entities for your query.' if len(tables) <= 3 else 'I will narrow these down as more context is gathered.'}"
        )

    if tool_name == "kb_column_search":
        cols = result.get("kb_columns", [])
        extra_tables = result.get("grounded_tables", [])
        if not cols:
            return "Column search found no direct matches — the entity may be named differently in the schema."
        sample = ", ".join(f"{c['table']}.{c['column']}" for c in cols[:3])
        extra = f" Also surfaced {len(extra_tables)} additional candidate table(s)." if extra_tables else ""
        return f"Discovered {len(cols)} relevant column(s): {sample}.{extra}"

    if tool_name == "kb_schema_fetch":
        col_map = result.get("column_map", {})
        total_cols = sum(len(v) for v in col_map.values())
        tables = list(col_map.keys())
        names = ", ".join(tables[:3]) + ("..." if len(tables) > 3 else "")
        return (
            f"Schema loaded for {len(tables)} table(s): {names}. "
            f"Total of {total_cols} column definition(s) available for SQL generation."
        )

    if tool_name == "kb_join_discovery":
        joins = result.get("kb_joins", [])
        if not joins:
            return (
                "No documented join paths found. The schema graph analysis step "
                "(if planned) will attempt to infer connections from column naming."
            )
        pairs = [f"{j['left_table']} → {j['right_table']}" for j in joins[:3]]
        return (
            f"Found {len(joins)} documented join path(s): {', '.join(pairs)}. "
            "These verified join conditions will be used directly in the SQL."
        )

    if tool_name == "kb_metric_lookup":
        metrics = result.get("kb_metrics", [])
        if not metrics:
            return "No pre-defined metrics found — the metric will be derived from schema columns directly."
        names = ", ".join(m["metric_name"] for m in metrics[:3])
        return f"Found {len(metrics)} metric definition(s): {names}."

    if tool_name == "kb_constraint_lookup":
        constraints = result.get("kb_constraints", [])
        return f"Found {len(constraints)} applicable constraint(s) / value rule(s)." if constraints else "No specific constraints found for these tables."

    if tool_name == "kb_derived_logic_lookup":
        derived = result.get("kb_derived_logic", [])
        if not derived:
            return "No computed column definitions found — the metric may need to be expressed directly."
        names = ", ".join(d.get("output_column") or "?" for d in derived[:3])
        return f"Found {len(derived)} derived logic definition(s): {names}."

    if tool_name == "kb_business_rule_lookup":
        rules = result.get("kb_constraints", [])
        return f"Found {len(rules)} global business rule(s) to apply as scope filters." if rules else "No additional global rules found."

    if tool_name == "kb_mandatory_filter_lookup":
        filters = result.get("mandatory_filters", [])
        if not filters:
            return "No mandatory filters defined for these tables — proceed with standard query scope."
        frags = [f.get("sql_fragment", "") for f in filters[:3]]
        sample = "; ".join(frags)
        return (
            f"Found {len(filters)} mandatory filter(s) that will be injected into every query: {sample}. "
            "These are non-negotiable governance rules."
        )

    if tool_name == "kb_flow_lookup":
        flows = result.get("kb_flows", [])
        if not flows:
            return "No process flow definitions found — status values will be inferred from schema directly."
        names = ", ".join(f["flow_name"] for f in flows[:3])
        return f"Found {len(flows)} process flow definition(s): {names}. Stage sequences and terminal states loaded."

    if tool_name == "schema_graph_analysis":
        joins = result.get("kb_joins", [])
        extra_tables = result.get("grounded_tables", [])
        return (
            f"Graph analysis complete — {len(joins)} optimized join path(s) planned. "
            f"{f'Discovered {len(extra_tables)} intermediate linking table(s) needed for the join chain.' if extra_tables else 'No intermediate tables needed.'}"
        )

    return "Step completed — retrieved new context."


def _merge_tool_results(results: list[dict]) -> dict:
    """Merge multiple tool result dicts into a single state update dict.

    For list-valued fields, concatenates. For dict-valued fields, merges with
    later entries winning on key conflict. Scalar fields: last non-None wins.
    """
    list_fields = {
        "grounded_tables", "kb_tables", "kb_columns", "kb_joins",
        "kb_metrics", "kb_constraints", "kb_derived_logic",
        "mandatory_filters",
    }
    merged: dict = {}
    for result in results:
        for key, value in result.items():
            if key in list_fields:
                merged[key] = merged.get(key, []) + (value if isinstance(value, list) else [])
            elif isinstance(value, dict):
                existing = merged.get(key, {})
                if isinstance(existing, dict):
                    merged[key] = {**existing, **value}
                else:
                    merged[key] = value
            elif value is not None:
                # For DDL strings, concatenate; for other scalars, last wins
                if key == "schema_ddl" and merged.get(key):
                    merged[key] = merged[key] + "\n\n" + value
                else:
                    merged[key] = value
    return merged


def _merge_into_state(state: SQLAgentState, tool_result: dict) -> dict:
    """Return a shallow-copied state view with tool_result merged in.

    Used to give parallel-batch tools visibility into the just-completed
    foundation step's output (grounded_tables, kb_joins, schema_ddl, etc.)
    without mutating the original state.
    """
    if not tool_result:
        return state
    working: dict = dict(state)
    for key, value in tool_result.items():
        existing = working.get(key)
        if isinstance(value, list) and isinstance(existing, list):
            if key == "grounded_tables":
                seen = {t.lower() for t in existing if isinstance(t, str)}
                working[key] = existing + [
                    t for t in value if isinstance(t, str) and t.lower() not in seen
                ]
            else:
                working[key] = existing + value
        elif isinstance(value, dict) and isinstance(existing, dict):
            working[key] = {**existing, **value}
        elif key == "schema_ddl" and isinstance(existing, str) and isinstance(value, str):
            working[key] = (existing + "\n\n" + value) if existing else value
        elif value is not None:
            working[key] = value
    return working


async def _run_single_step(
    state: SQLAgentState,
    step: dict,
    emit_events: bool = True,
) -> tuple[dict, str, str]:
    """Run one plan step and return (state_update_fragment, step_status, result_summary)."""
    tool_name: str = step["tool_name"]
    search_query: str = step.get("search_query", "")
    description: str = step.get("description", get_tool_description(tool_name))

    if emit_events:
        await adispatch_custom_event("step_start", {
            "step_id": step["step_id"],
            "tool_name": tool_name,
            "description": description,
            "plan_step_label": step.get("plan_step_label", ""),
        })

    tool_fn = TOOL_REGISTRY.get(tool_name)
    tool_result: dict = {}
    step_status = "done"

    if tool_fn is None:
        _log.error(f"[executor] Unknown tool: {tool_name}")
        step_status = "failed"
    else:
        try:
            tool_result = await tool_fn(state, search_query)
        except Exception as e:
            _log.error(f"[executor] Tool {tool_name} raised: {e}")
            step_status = "failed"

    try:
        result_summary = _build_step_result_summary(tool_name, tool_result, state)
    except Exception as e:
        _log.warning(f"[executor] result summary failed for {tool_name}: {e}")
        result_summary = "Step completed."

    if emit_events:
        await adispatch_custom_event("step_reasoning_start", {"step_id": step["step_id"]})
        words = result_summary.split()
        chunk_size = 5
        for i in range(0, len(words), chunk_size):
            chunk = " ".join(words[i:i + chunk_size]) + " "
            await adispatch_custom_event("step_reasoning_token", {
                "step_id": step["step_id"],
                "content": chunk,
            })
            await asyncio.sleep(0)

        await adispatch_custom_event("step_complete", {
            "step_id": step["step_id"],
            "tool_name": tool_name,
            "result_summary": result_summary,
        })

    return tool_result, step_status, result_summary


async def dynamic_executor_node(state: SQLAgentState) -> dict:
    """Execute the current plan step (and possibly a parallel batch) and return state updates."""
    dynamic_plan = state.get("dynamic_plan", [])
    idx = state.get("current_step_index", 0)

    if idx >= len(dynamic_plan):
        _log.warning("[executor] current_step_index out of range — nothing to execute")
        return {"current_step_index": idx}

    step: dict = dynamic_plan[idx]
    tool_name: str = step["tool_name"]
    _log.info(f"[executor] Step {idx}: {tool_name} — {step.get('description', '')}")

    # Update step status to running
    updated_plan = list(dynamic_plan)
    updated_plan[idx] = {**step, "status": "running"}

    # ── Skip join-related tools for non-relational file sources ─────────────
    # Excel and GSheet are single-table flat files — joins don't exist.
    _JOIN_TOOLS = {"kb_join_discovery", "graph_table_join_discovery"}
    if tool_name in _JOIN_TOOLS and state.get("db_type", "").lower() in {"excel", "gsheet"}:
        _log.info("[executor] Skipping %s for file source (non-relational)", tool_name)
        skip_summary = f"Skipped {tool_name} — file sources are non-relational."
        updated_plan[idx] = {**step, "status": "done", "result_summary": skip_summary}
        return {
            "dynamic_plan": updated_plan,
            "current_step_index": idx + 1,
            "scratchpad": [{
                "step": f"tool:{tool_name}",
                "step_id": step["step_id"],
                "status": "skipped",
                "result_summary": skip_summary,
            }],
        }

    # ── Skip redundant kb_table_search when the grounder already succeeded ─
    # The dedicated table_grounder_node owns the initial grounding pass. If a
    # planner-era kb_table_search step slips into the plan, skip it to avoid
    # wasting an LLM call. Re-grounding requests explicitly injected by the
    # reflector/validator will have grounding_attempts already bumped past 1
    # AND will supply a non-empty search_query, so we let those through.
    if (
        tool_name == "kb_table_search"
        and state.get("grounded_tables")
        and state.get("grounding_attempts", 0) >= 1
        and not step.get("search_query")
    ):
        _log.info(
            f"[executor] Skipping kb_table_search at step {idx}: grounder already "
            f"ran (grounded={state['grounded_tables']})"
        )
        skip_summary = "Skipped redundant table search — grounder already produced a confident selection."
        updated_plan[idx] = {**step, "status": "done", "result_summary": skip_summary}
        return {
            "dynamic_plan": updated_plan,
            "current_step_index": idx + 1,
            "scratchpad": [{
                "step": f"tool:{tool_name}",
                "step_id": step["step_id"],
                "status": "skipped",
                "result_summary": skip_summary,
            }],
        }

    # Run the current step
    tool_result, step_status, result_summary = await _run_single_step(state, step)

    # Mark current step done
    updated_plan[idx] = {
        **updated_plan[idx],
        "status": step_status,
        "result_summary": result_summary,
        "has_data": _step_has_data(tool_name, tool_result),
    }

    new_idx = idx + 1
    scratchpad_entries = [{
        "step": f"tool:{tool_name}",
        "step_id": step["step_id"],
        "status": step_status,
        "result_summary": result_summary[:200],
    }]

    state_update: dict = {
        "dynamic_plan": updated_plan,
        "current_step_index": new_idx,
        "scratchpad": scratchpad_entries,
    }
    state_update.update(tool_result)

    # ── Parallel batch opportunity ────────────────────────────────────────
    # After running a foundation step, check if all remaining steps are
    # parallel-safe and there are at least 2 of them. If so, run them now.
    remaining = [s for s in updated_plan[new_idx:] if s["status"] == "pending"]
    foundation_done = any(
        s["tool_name"] in _FOUNDATION_TOOLS and s["status"] == "done"
        for s in updated_plan[:new_idx]
    )
    if (
        len(remaining) > 1
        and foundation_done
        and all(s["tool_name"] in _PARALLEL_SAFE_TOOLS for s in remaining)
    ):
        _log.info(f"[executor] Batching {len(remaining)} parallel-safe steps: {[s['tool_name'] for s in remaining]}")

        # Emit start events for all parallel steps
        for ps in remaining:
            await adispatch_custom_event("step_start", {
                "step_id": ps["step_id"],
                "tool_name": ps["tool_name"],
                "description": ps.get("description", get_tool_description(ps["tool_name"])),
            })
            updated_plan_idx = next(
                (i for i, s in enumerate(updated_plan) if s["step_id"] == ps["step_id"]), None
            )
            if updated_plan_idx is not None:
                updated_plan[updated_plan_idx] = {**updated_plan[updated_plan_idx], "status": "running"}

        # Build a working_state that reflects the current step's just-produced results
        # so parallel tools can see updated grounded_tables, kb_joins, schema_ddl, etc.
        working_state = _merge_into_state(state, tool_result)

        # Run all in parallel
        parallel_tasks = [
            _run_single_step(working_state, ps, emit_events=False)
            for ps in remaining
        ]
        parallel_results = await asyncio.gather(*parallel_tasks, return_exceptions=True)

        parallel_tool_results = []
        for ps, outcome in zip(remaining, parallel_results):
            p_idx = next(
                (i for i, s in enumerate(updated_plan) if s["step_id"] == ps["step_id"]), None
            )
            if isinstance(outcome, Exception):
                _log.error(f"[executor] Parallel step {ps['tool_name']} failed: {outcome}")
                p_result, p_status, p_summary = {}, "failed", "Step failed with an error."
            else:
                p_result, p_status, p_summary = outcome

            parallel_tool_results.append(p_result)
            if p_idx is not None:
                updated_plan[p_idx] = {
                    **updated_plan[p_idx],
                    "status": p_status,
                    "result_summary": p_summary,
                    "has_data": _step_has_data(ps["tool_name"], p_result),
                }

            # Emit completion event for each parallel step
            await adispatch_custom_event("step_complete", {
                "step_id": ps["step_id"],
                "tool_name": ps["tool_name"],
                "result_summary": p_summary,
            })
            scratchpad_entries.append({
                "step": f"tool:{ps['tool_name']}",
                "step_id": ps["step_id"],
                "status": p_status,
                "result_summary": p_summary[:200],
            })

        # Merge all parallel results into state_update
        merged_parallel = _merge_tool_results(parallel_tool_results)
        for key, value in merged_parallel.items():
            existing = state_update.get(key)
            if isinstance(existing, list) and isinstance(value, list):
                state_update[key] = existing + value
            elif isinstance(existing, dict) and isinstance(value, dict):
                state_update[key] = {**existing, **value}
            elif key == "schema_ddl" and isinstance(existing, str) and isinstance(value, str):
                state_update[key] = (existing + "\n\n" + value) if existing else value
            else:
                state_update[key] = value

        state_update["dynamic_plan"] = updated_plan
        state_update["current_step_index"] = len(dynamic_plan)  # skip to end
        state_update["scratchpad"] = scratchpad_entries

    return state_update
