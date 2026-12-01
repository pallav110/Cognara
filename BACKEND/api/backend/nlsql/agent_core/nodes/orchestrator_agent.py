"""Orchestrator Agent — ReAct-based KB investigation replacing planner→grounder→executor→reflector.

Uses a full LLM with tool calling to dynamically decide which KB tools to invoke.
Runs up to MAX_ITERS iterations, accumulating context until ready for SQL generation.
"""
import asyncio
import logging
import re
from typing import Any

from langchain_core.tools import tool
from langchain_core.messages import SystemMessage, HumanMessage, ToolMessage
from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt

from nlsql.agent_core.state import (
    SQLAgentState,
    _merge_by,
    _merge_unique_tables,
    _merge_ddl,
    _merge_column_map,
)
from nlsql.agent_core.tool_registry import TOOL_REGISTRY, get_tool_description
from services.llm_provider import get_llm

_logger = logging.getLogger("nlsql.agent_core.nodes.orchestrator_agent")

MAX_ITERS = 12
DEAD_END_THRESHOLD = 3  # iterations with no tables found

# ---------------------------------------------------------------------------
# Reducer map — mirrors the Annotated reducers in state.py so we can
# accumulate KB results correctly across iterations inside the node.
# ---------------------------------------------------------------------------
_FIELD_REDUCERS = {
    "kb_tables":             _merge_by("table"),
    "kb_columns":            _merge_by("table", "column"),
    "kb_joins":              _merge_by("left_table", "right_table", "left_column"),
    "kb_metrics":            _merge_by("table", "column", "metric_name"),
    "kb_constraints":        _merge_by("table", "column", "bound"),
    "kb_derived_logic":      _merge_by("table", "output_column"),
    "mandatory_filters":     _merge_by("primary_table", "sql_fragment"),
    "kb_table_descriptions": _merge_by("table"),
    "grounded_tables":       _merge_unique_tables,
    "schema_ddl":            _merge_ddl,
    "column_map":            _merge_column_map,
}


def _merge_into(accumulated: dict, new_updates: dict) -> None:
    """Merge new KB result dict into the running accumulator using state reducers."""
    for key, new_val in new_updates.items():
        if new_val is None:
            continue
        existing = accumulated.get(key)
        reducer = _FIELD_REDUCERS.get(key)
        if reducer:
            empty: Any = [] if isinstance(new_val, list) else ("" if isinstance(new_val, str) else {})
            accumulated[key] = reducer(existing if existing is not None else empty, new_val)
        else:
            accumulated[key] = new_val


def _live_state(state: SQLAgentState, accumulated: dict) -> dict:
    """Return a merged view of state + accumulated so intra-run tool calls see
    tables/columns discovered earlier in the same orchestrator invocation.

    Without this, tools like kb_schema_fetch and kb_column_fetch read
    state.grounded_tables (empty on the first orchestrator run) even though
    kb_table_search already populated accumulated_updates["grounded_tables"].
    That causes schema_ddl to stay empty → context_assembler fires a metric-gap
    replan → full orchestrator re-run (the loop we're fixing here).
    """
    view = dict(state)
    for key, reducer in _FIELD_REDUCERS.items():
        if key not in accumulated:
            continue
        existing = view.get(key)
        new_val = accumulated[key]
        if existing is None:
            empty: Any = [] if isinstance(new_val, list) else ("" if isinstance(new_val, str) else {})
            view[key] = reducer(empty, new_val)
        else:
            view[key] = reducer(existing, new_val)
    # scalar fields (not reducer-managed)
    for key, val in accumulated.items():
        if key not in _FIELD_REDUCERS:
            view[key] = val
    return view


def _build_system_prompt(state: SQLAgentState) -> str:
    """Build system prompt with all available context."""
    query = state.get("query", "")
    structured_intent = state.get("structured_intent", {})
    effective_tables = state.get("effective_tables", [])
    kb_table_descriptions = state.get("kb_table_descriptions", [])
    company_context = state.get("company_context", {})
    user_context = state.get("user_context", {})
    prompt_context_block = state.get("prompt_context_block", "")

    parts = [
        "You are Ally, an expert AI data analyst. Your job is to gather all necessary context",
        "from the knowledge base to help generate accurate SQL for user queries.",
        "",
        "USER QUERY:",
        query,
        "",
    ]

    if structured_intent:
        parts.extend([
            "STRUCTURED INTENT:",
            f"  Metric: {structured_intent.get('metric', 'N/A')}",
            f"  Dimensions: {structured_intent.get('dimensions', [])}",
            f"  Filters: {structured_intent.get('filters', [])}",
            f"  Time Range: {structured_intent.get('time_range', 'N/A')}",
            f"  Key Entities: {structured_intent.get('key_entities', [])}",
            f"  Complexity: {structured_intent.get('complexity', 'N/A')}",
            "",
        ])

    if company_context:
        parts.append("COMPANY CONTEXT:")
        if company_context.get("name"):
            parts.append(f"  Name: {company_context['name']}")
        if company_context.get("description"):
            parts.append(f"  Description: {company_context['description']}")
        if company_context.get("technical_context"):
            parts.append(f"  Technical: {company_context['technical_context']}")
        parts.append("")

    if user_context:
        parts.append("USER CONTEXT:")
        if user_context.get("role"):
            parts.append(f"  Role: {user_context['role']}")
        if user_context.get("team"):
            parts.append(f"  Team: {user_context['team']}")
        if user_context.get("preferences"):
            parts.append(f"  Preferences: {user_context['preferences']}")
        parts.append("")

    if prompt_context_block:
        parts.extend([prompt_context_block, ""])

    context_gap_hint = state.get("context_gap_hint", "")
    replan_count = state.get("replan_count", 0)
    if context_gap_hint and replan_count > 0:
        parts.extend([
            "⚠️  PREVIOUS ATTEMPT FAILED — METRIC TABLE NOT FOUND:",
            f"  {context_gap_hint[:400]}",
            "",
            "The previous investigation did NOT ground the table that stores the requested metric column.",
            "MANDATORY recovery steps for this re-run:",
            "  1. FIRST: call kb_column_search('<metric keyword>') to find which table has qty/amount/count",
            "  2. THEN: call graph_table_join_discovery('<entity> <metric keyword>') to surface join paths",
            "  3. Do NOT repeat searches that already ran without finding the metric table.",
            "",
        ])

    if kb_table_descriptions:
        parts.append("AVAILABLE TABLES (seed from KB):")
        for table in kb_table_descriptions[:20]:
            name = table.get("table", "")
            purpose = table.get("business_purpose", "")
            if name:
                parts.append(f"  - {name}: {purpose or 'No description'}")
        parts.append("")

    parts.append(f"Total effective tables: {len(effective_tables)}")
    parts.append("")

    parts.extend([
        "INSTRUCTIONS:",
        "1. Use the available tools to gather context about relevant tables, columns, joins, and metrics.",
        "2. Start with table discovery, then explore columns, joins, and metrics for relevant tables.",
        "3. Continue until you have enough context to answer the query accurately.",
        "4. When you have sufficient context, stop and let the system proceed to SQL generation.",
        "",
        "TOOL GUIDANCE:",
        "- graph_table_join_discovery: **USE THIS FIRST for any multi-entity query.**",
        "  Does semantic table search + graph neighborhood expansion + join path planning in one call.",
        "  It surfaces tables connected via FK to the seed tables even if semantic search alone would",
        "  miss them. Example: searching 'sold products sales order' finds 'products' semantically,",
        "  then expands to reveal 'sales_order_items' as a graph neighbor (FK: module_id=product_id).",
        "  The returned join paths show the exact ON conditions from the schema graph.",
        "  Use this for: 'top N products by X', 'sales by Y', 'orders by Z', any ranking/aggregation",
        "  across multiple business entities.",
        "- kb_table_search: Search for tables matching query terms (semantic only, no graph expansion)",
        "- kb_column_search: Discover columns matching entities in the query",
        "- kb_column_fetch: Get full column details for grounded tables",
        "- kb_schema_fetch: Get DDL/schema for grounded tables",
        "- kb_join_discovery: Find join paths between grounded tables",
        "- kb_metric_lookup: Find business metrics for relevant tables",
        "- kb_constraint_lookup: Find constraints and value rules",
        "- kb_derived_logic_lookup: Find computed columns and CASE expressions",
        "- kb_business_rule_lookup: Find global business rules",
        "- kb_mandatory_filter_lookup: Get non-negotiable business filters",
        "- kb_flow_lookup: Find process flow definitions — stage sequences, terminal states, status columns (use when query references statuses, lifecycle stages, or process steps)",
        "- kb_kpi_lookup: Find composed KPI formulas (from agent10) — use when the query asks for ratios, efficiency metrics, or higher-order business indicators built from multiple base metrics",
        "- schema_graph_analysis: Analyze join graph for intermediate tables (after join_discovery)",
        "",
        "RECOMMENDED INVESTIGATION ORDER for multi-entity/aggregation queries:",
        "  1. graph_table_join_discovery('<entity1> <entity2> <metric>')  ← discovers correct tables+joins",
        "  2. kb_column_fetch()                                           ← column intelligence",
        "  3. kb_metric_lookup('<metric name>')                            ← confirm aggregation formula",
        "  4. kb_mandatory_filter_lookup()                                 ← governance filters",
        "  5. kb_business_rule_lookup('<domain>')                          ← data governance rules",
        "",
        "IMPORTANT: When the query asks for 'most sold', 'top by sales', 'highest revenue', or any",
        "ranking of one entity by a metric from another entity — always call graph_table_join_discovery",
        "first. The graph join paths show WHICH table actually stores the metric column (e.g. qty is in",
        "sales_order_items, not oim_jobs) and HOW it joins to the primary entity table.",
        "",
        "Proceed with tool calls to gather context. Think step by step.",
    ])

    return "\n".join(parts)


def build_orchestrator_tools(state: SQLAgentState, accumulated_updates: dict) -> list:
    """Build @tool-decorated wrappers closing over state and accumulated_updates.

    Each wrapper calls TOOL_REGISTRY exactly once, merges the result into the
    shared accumulator, and returns a text summary string to the LLM.
    """

    @tool
    async def kb_table_search(search_query: str) -> str:
        """Search for tables matching the query terms.

        Args:
            search_query: The search query to find relevant tables
        """
        tool_fn = TOOL_REGISTRY.get("kb_table_search")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        total_grounded = len(accumulated_updates.get("grounded_tables", []))
        return f"Found {len(result.get('kb_tables', []))} tables, total grounded so far: {total_grounded}"

    @tool
    async def kb_column_search(search_query: str) -> str:
        """Search for columns matching query entities (cross-table semantic search).

        Args:
            search_query: The entity or concept to search for in columns
        """
        tool_fn = TOOL_REGISTRY.get("kb_column_search")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Discovered columns in {len(result.get('grounded_tables', []))} additional tables"

    @tool
    async def kb_column_fetch() -> str:
        """Fetch all column intelligence for currently grounded tables."""
        tool_fn = TOOL_REGISTRY.get("kb_column_fetch")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), "")
        _merge_into(accumulated_updates, result)
        return f"Loaded {len(result.get('kb_columns', []))} column definitions"

    @tool
    async def kb_schema_fetch() -> str:
        """Fetch DDL and schema definitions for currently grounded tables."""
        tool_fn = TOOL_REGISTRY.get("kb_schema_fetch")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), "")
        _merge_into(accumulated_updates, result)
        ddl = result.get("schema_ddl", "")
        return f"Fetched schema DDL ({len(ddl)} chars)"

    @tool
    async def kb_join_discovery() -> str:
        """Discover join paths between currently grounded tables."""
        tool_fn = TOOL_REGISTRY.get("kb_join_discovery")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), "")
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_joins', []))} join paths"

    @tool
    async def kb_metric_lookup(search_query: str) -> str:
        """Look up business metric definitions for relevant tables.

        Args:
            search_query: The metric or measure to search for
        """
        tool_fn = TOOL_REGISTRY.get("kb_metric_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_metrics', []))} metric definitions"

    @tool
    async def kb_constraint_lookup(search_query: str) -> str:
        """Find constraints and value rules for grounded tables.

        Args:
            search_query: The constraint or business rule to search for
        """
        tool_fn = TOOL_REGISTRY.get("kb_constraint_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_constraints', []))} constraints/rules"

    @tool
    async def kb_derived_logic_lookup(search_query: str) -> str:
        """Find computed columns and CASE WHEN expressions.

        Args:
            search_query: The derived field or computed value to search for
        """
        tool_fn = TOOL_REGISTRY.get("kb_derived_logic_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_derived_logic', []))} derived logic definitions"

    @tool
    async def kb_business_rule_lookup(search_query: str) -> str:
        """Find global business rules and data governance rules.

        Args:
            search_query: The business rule or governance policy to search for
        """
        tool_fn = TOOL_REGISTRY.get("kb_business_rule_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_constraints', []))} business rules"

    @tool
    async def kb_flow_lookup(search_query: str) -> str:
        """Look up process flow definitions — stage sequences, terminal states, and status columns.

        Use when the query references entity statuses, lifecycle stages, process steps,
        or state transitions (e.g. "open proposals", "orders by stage", "approved vs rejected").

        Args:
            search_query: The process, lifecycle, or status concept to search for
        """
        tool_fn = TOOL_REGISTRY.get("kb_flow_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_flows', []))} process flow definition(s)"

    @tool
    async def kb_kpi_lookup(search_query: str) -> str:
        """Find composed KPI formula definitions built from metrics and derived logic (agent10).

        Use when the query asks for ratios, efficiency metrics, or higher-order business
        indicators (e.g. "profit margin", "average quantity per charge", "conversion rate")
        that combine multiple base metrics or CASE expressions.

        Args:
            search_query: The KPI concept or metric combination to search for
        """
        tool_fn = TOOL_REGISTRY.get("kb_kpi_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('kb_kpis', []))} KPI formula definition(s)"

    @tool
    async def kb_mandatory_filter_lookup() -> str:
        """Get non-negotiable business filters for grounded tables."""
        tool_fn = TOOL_REGISTRY.get("kb_mandatory_filter_lookup")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), "")
        _merge_into(accumulated_updates, result)
        return f"Found {len(result.get('mandatory_filters', []))} mandatory filters"

    @tool
    async def schema_graph_analysis() -> str:
        """Analyze join graph to discover intermediate tables for multi-table queries."""
        tool_fn = TOOL_REGISTRY.get("schema_graph_analysis")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), "")
        _merge_into(accumulated_updates, result)
        return f"Analyzed graph: {len(result.get('kb_joins', []))} joins, discovered {len(result.get('grounded_tables', []))} intermediate tables"

    @tool
    async def graph_table_join_discovery(search_query: str) -> str:
        """Discover tables and graph-planned join paths for given entity terms.

        Combines semantic table search + graph neighbourhood expansion + join path
        planning in a single call. Unlike kb_table_search, this tool surfaces tables
        connected via FK edges to the seed tables even if semantic search alone would
        not rank them (e.g. sales_order_items discovered as a neighbour of products
        via FK module_id=product_id). Also fetches DDL for all discovered tables so
        you can inspect which columns (like qty, amount) live in which table.

        Use this FIRST for any query that involves ranking or aggregating one entity
        by a metric from another (e.g. "top products by sales", "most sold items",
        "revenue by customer", "orders by category").

        Args:
            search_query: Entity terms from the query, e.g. "sold products sales order quantity"
        """
        tool_fn = TOOL_REGISTRY.get("graph_table_join_discovery")
        if not tool_fn:
            return "Tool not available"
        result = await tool_fn(_live_state(state, accumulated_updates), search_query)
        _merge_into(accumulated_updates, result)

        tables = result.get("grounded_tables", [])
        joins = result.get("kb_joins", [])
        ddl_len = len(result.get("schema_ddl", ""))

        join_lines: list[str] = []
        for j in joins[:8]:
            lt = j.get("left_table", "?")
            lc = j.get("left_column", "?")
            rt = j.get("right_table", "?")
            rc = j.get("right_column", "?")
            et = j.get("edge_type", "?")
            join_lines.append(f"  {lt}.{lc} = {rt}.{rc} [{et}]")

        join_text = "\n".join(join_lines) if join_lines else "  (no join paths found)"
        return (
            f"Graph discovery complete.\n"
            f"Discovered tables: {', '.join(tables) if tables else '(none)'}\n"
            f"Graph-planned join paths ({len(joins)} total):\n{join_text}\n"
            f"Schema DDL loaded: {ddl_len} chars — inspect COLUMN MAP for metric columns (qty, amount, etc.)"
        )

    return [
        graph_table_join_discovery,
        kb_table_search,
        kb_column_search,
        kb_column_fetch,
        kb_schema_fetch,
        kb_join_discovery,
        kb_metric_lookup,
        kb_constraint_lookup,
        kb_derived_logic_lookup,
        kb_business_rule_lookup,
        kb_flow_lookup,
        kb_kpi_lookup,
        kb_mandatory_filter_lookup,
        schema_graph_analysis,
    ]


def _get_tool_description(tool_name: str, tool_args: dict) -> str:
    """Generate user-friendly description for tool execution."""
    descriptions = {
        "graph_table_join_discovery": f"Discovering tables and join paths via graph: {tool_args.get('search_query', 'entities')}",
        "kb_table_search":         f"Searching for tables related to: {tool_args.get('search_query', 'query')}",
        "kb_column_search":        f"Looking for columns related to: {tool_args.get('search_query', 'entities')}",
        "kb_column_fetch":         "Loading detailed column information",
        "kb_schema_fetch":         "Fetching table schemas and structure",
        "kb_join_discovery":       "Finding relationships between tables",
        "kb_metric_lookup":        f"Looking up business metrics: {tool_args.get('search_query', 'metrics')}",
        "kb_constraint_lookup":    f"Finding constraints: {tool_args.get('search_query', 'rules')}",
        "kb_derived_logic_lookup": f"Searching for computed fields: {tool_args.get('search_query', 'logic')}",
        "kb_business_rule_lookup": f"Finding business rules: {tool_args.get('search_query', 'policies')}",
        "kb_flow_lookup":           f"Looking up process flow definitions: {tool_args.get('search_query', 'lifecycle')}",
        "kb_kpi_lookup":            f"Looking up KPI formula definitions: {tool_args.get('search_query', 'kpi')}",
        "kb_mandatory_filter_lookup": "Getting required business filters",
        "schema_graph_analysis":   "Analyzing database structure for optimal joins",
    }
    return descriptions.get(tool_name, f"Executing {tool_name}")


def _detect_dead_end(iteration: int, accumulated: dict) -> bool:
    """Detect dead end by checking the running accumulator (not the immutable state snapshot)."""
    if iteration < DEAD_END_THRESHOLD:
        return False
    return (
        len(accumulated.get("kb_tables", [])) == 0
        and len(accumulated.get("grounded_tables", [])) == 0
    )


async def orchestrator_agent_node(state: SQLAgentState) -> dict:
    """ReAct orchestrator for KB investigation.

    Dynamically decides which tools to call, accumulates context across all
    iterations, and exits when sufficient context is gathered or a dead end
    is detected.
    """
    query = state.get("query", "")

    # Shared mutable accumulator — all tool invocations write here.
    # Declared OUTSIDE the iteration loop so updates survive across iterations.
    accumulated_updates: dict = {}

    # Tools close over both the immutable state snapshot (for reads) and the
    # accumulator (for writes). Each tool is invoked exactly once per call.
    tools = build_orchestrator_tools(state, accumulated_updates)
    tools_by_name = {t.name: t for t in tools}

    llm = get_llm().bind_tools(tools)
    system_prompt = _build_system_prompt(state)

    # Proper LangChain message history — avoids manual dict reconstruction and
    # format-mismatch bugs when passing tool_calls back to the model.
    messages: list = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=query),
    ]

    # Separate tracking list for state (not used as LLM input).
    orchestrator_messages: list = []

    # ── Stream initial reasoning ────────────────────────────────────────
    try:
        await adispatch_custom_event("orchestrator_reasoning_start", {})

        reasoning_prompt = (
            f'Analyze this query and explain your investigation approach: "{query}"\n\n'
            "What do I need to find:\n"
            "1. What tables might contain the answer?\n"
            "2. What columns or metrics are relevant?\n"
            "3. What joins might be needed?\n\n"
            "Keep it brief and conversational."
        )

        reasoning_messages = [
            {"role": "system", "content": "You are an expert data analyst explaining your investigation approach. Be brief and clear."},
            {"role": "user", "content": reasoning_prompt},
        ]

        async for chunk in get_llm().astream(reasoning_messages):
            content = getattr(chunk, "content", "") or ""
            if content:
                await adispatch_custom_event("orchestrator_reasoning_token", {"content": content})
                await asyncio.sleep(0)

    except Exception as e:
        _logger.warning(f"[orchestrator] Reasoning streaming failed: {e}")

    # ── ReAct loop ──────────────────────────────────────────────────────
    for iteration in range(MAX_ITERS):
        _logger.info(f"[orchestrator] Iteration {iteration + 1}/{MAX_ITERS}")

        response = await llm.ainvoke(messages)
        messages.append(response)  # AIMessage appended directly; LangChain handles format

        content = getattr(response, "content", "") or ""
        tool_calls = response.tool_calls if hasattr(response, "tool_calls") else []

        orchestrator_messages.append({
            "type": "assistant",
            "content": content,
            "iteration": iteration + 1,
        })

        if not tool_calls:
            _logger.info("[orchestrator] No more tool calls — exiting with context_ready")
            break

        for tool_call in tool_calls:
            tool_name = tool_call.get("name", "")
            tool_args = tool_call.get("args", {})
            tool_id   = tool_call.get("id", "")

            _logger.info(f"[orchestrator] Calling tool: {tool_name}")

            step_description = _get_tool_description(tool_name, tool_args)
            await adispatch_custom_event("orchestrator_step_start", {
                "step_id": f"step_{iteration + 1}_{tool_name}",
                "tool_name": tool_name,
                "description": step_description,
            })

            if tool_name in tools_by_name:
                try:
                    result_text = await tools_by_name[tool_name].ainvoke(tool_args)
                except Exception as e:
                    _logger.warning(f"[orchestrator] Tool {tool_name} failed: {e}")
                    result_text = f"Error: {str(e)}"
            else:
                result_text = f"Tool {tool_name} not found"

            # Append ToolMessage — LangChain handles the OpenAI wire format internally.
            messages.append(ToolMessage(content=result_text, tool_call_id=tool_id))

            # Record once in tracking list (no duplicate append).
            orchestrator_messages.append({
                "type": "tool",
                "tool_call_id": tool_id,
                "tool_name": tool_name,
                "content": result_text,
                "iteration": iteration + 1,
            })

            await adispatch_custom_event("orchestrator_step_complete", {
                "step_id": f"step_{iteration + 1}_{tool_name}",
                "tool_name": tool_name,
                "result": result_text,
            })

        # Dead-end detection uses the accumulator, not the immutable state snapshot.
        if _detect_dead_end(iteration + 1, accumulated_updates):
            _logger.warning("[orchestrator] Dead end — no tables after %d iterations", iteration + 1)
            break

    return {
        **accumulated_updates,  # all iterations' KB data
        "orchestrator_messages": orchestrator_messages,
        "orchestrator_exit": "context_ready",
    }
