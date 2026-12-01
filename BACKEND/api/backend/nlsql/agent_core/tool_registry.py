"""Tool registry for the dynamic executor.

Each tool is an async function: (state, search_query) -> dict of state updates.
Tools read accumulated state and return new KB field values that are merged
by the state reducers defined in state.py.
"""
import logging
import re as _re
from typing import Callable

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_adapter import KBAdapter, transform_query_for_retrieval
from nlsql.agent_core.kb_types import KBBusinessRuleResult, KBConstraintResult, KBMandatoryFilterResult
from nlsql.agent_core.graph_join_planner import plan_join_paths, build_nx_graph, get_cached_graph
from nlsql.agent_core.grounding import ground_tables
from nlsql.agent_core.tools import get_langchain_db, parse_column_map_from_ddl
from services.schema_cache import get_cached_table_schema


def _looks_like_sql(s: str) -> bool:
    """True if string is a SQL condition fragment rather than a plain-English description."""
    return bool(_re.search(
        r'[`]|'
        r'\b(IS\s+NULL|IS\s+NOT\s+NULL|CURRENT_DATE|CURRENT_TIMESTAMP|CURDATE)\b|'
        r'\bIN\s*\(|'
        r'(?<![a-zA-Z])(=|!=|<>|<=|>=|<(?!<)|>(?!>))(?![a-zA-Z])',
        s, _re.IGNORECASE
    ))


def _constraints_to_mandatory_filters(
    constraints: list,
    existing: list,
) -> list:
    """Convert KBConstraintResult list to KBMandatoryFilterResult and merge with existing.

    Only promotes records whose `bound` field is a SQL condition (not a description).
    Deduplicates by sql_fragment to avoid double-enforcing the same condition.
    """
    existing_frags = {f["sql_fragment"] for f in existing}
    result = list(existing)
    for c in constraints:
        frag = (c.get("bound") or "").strip()
        if not frag or not _looks_like_sql(frag):
            continue
        if frag in existing_frags:
            continue
        result.append(KBMandatoryFilterResult(
            sql_fragment=frag,
            description=c.get("business_context") or c.get("bound") or "",
            primary_table=c.get("table") or "",
            filter_table=c.get("table") or "",
            requires_join=False,
            join_table="",
            join_condition="",
        ))
        existing_frags.add(frag)
    return result


def _business_rules_to_mandatory_filters(
    rules: list[KBBusinessRuleResult],
    existing: list,
) -> list:
    """Promote agent7 business rules whose sql_hint is a SQL condition to mandatory filters."""
    existing_frags = {f["sql_fragment"] for f in existing}
    result = list(existing)
    for r in rules:
        frag = (r.get("sql_hint") or "").strip()
        if not frag or not _looks_like_sql(frag):
            continue
        if frag in existing_frags:
            continue
        tables = r.get("affected_tables") or []
        result.append(KBMandatoryFilterResult(
            sql_fragment=frag,
            description=r.get("description") or frag,
            primary_table=tables[0] if tables else "",
            filter_table=tables[0] if tables else "",
            requires_join=False,
            join_table="",
            join_condition="",
        ))
        existing_frags.add(frag)
    return result


_log = logging.getLogger("nlsql.agent_core.tool_registry")


def _effective_map(state: SQLAgentState) -> dict[str, str]:
    return {t.lower(): t for t in state["effective_tables"]}


async def _get_transformed_queries(state: SQLAgentState) -> tuple[dict[str, str], bool]:
    """Get or compute transformed queries for KB retrieval.

    Returns (queries, is_fresh) where is_fresh=True means the queries were
    just computed and should be written to state["kb_transformed_queries"] by
    the calling tool so subsequent tools within the same request hit the cache.
    """
    cached = state.get("kb_transformed_queries")
    if cached:
        return cached, False

    raw_query = state["query"]
    transformed = await transform_query_for_retrieval(
        raw_query,
        record_types=["table", "column", "metric", "constraint", "derived_logic",
                      "business_rule", "role_mapping", "flow", "kpi", "join"]
    )
    return transformed, True


# ---------------------------------------------------------------------------
# Individual tool implementations
# ---------------------------------------------------------------------------

async def _tool_kb_table_search(state: SQLAgentState, search_query: str) -> dict:
    """Executor-side re-grounding tool.

    Thin wrapper over `grounding.ground_tables()`. Used when the reflector or
    validator injects a `kb_table_search` step into the executor plan to re-run
    grounding with a refined search_query. The dedicated `table_grounder_node`
    performs the initial grounding using the same shared helpers.
    """
    result = await ground_tables(state, search_query or state["query"])
    # Do NOT surface grounder's column_signal_count to state as it's not a
    # reducer-backed field; strip it out for a clean state update.
    update: dict = {
        "kb_tables": result.get("kb_tables", []),
        "grounded_tables": result.get("grounded_tables", []),
    }
    if result.get("kb_transformed_queries") and not state.get("kb_transformed_queries"):
        update["kb_transformed_queries"] = result["kb_transformed_queries"]
    return update


async def _tool_kb_column_search(state: SQLAgentState, search_query: str) -> dict:
    """Semantic KB search for columns — used to discover entities via FK column signals.

    NOTE: the matched column records are used ONLY for grounding discovery
    (surfacing tables that own matching columns). They are intentionally NOT
    written to `state["kb_columns"]` because they are cross-table hybrid-search
    hits and would pollute the context-assembler's "COLUMN INTELLIGENCE"
    section with records from unrelated tables. `_tool_kb_column_fetch` (which
    scrolls columns scoped to the grounded tables) is the authoritative
    populator of `state["kb_columns"]`.
    """
    query = search_query or state["query"]
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_columns = await adapter.get_columns_by_query(
            query, state["company_code"], state["connection_id"], transformed_queries=transformed_queries
        )
    except Exception as e:
        _log.warning(f"[tool] kb_column_search failed: {e}")
        return {}

    # Surface the tables owning matched columns as additional grounding candidates
    effective_map = _effective_map(state)
    extra_tables = [
        effective_map[r["table"].lower()]
        for r in kb_columns
        if r.get("table") and r["table"].lower() in effective_map
    ]

    result: dict = {"grounded_tables": extra_tables}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_schema_fetch(state: SQLAgentState, search_query: str) -> dict:
    """Fetch DDL and column map for currently grounded tables."""
    grounded = state.get("grounded_tables", [])
    if not grounded:
        _log.warning("[tool] kb_schema_fetch: no grounded tables yet")
        return {}

    langchain_db = get_langchain_db(state["connection_id"])
    try:
        schema_ddl = await get_cached_table_schema(
            state["connection_id"], grounded, langchain_db, state["user_id"]
        )
    except Exception as e:
        _log.warning(f"[tool] kb_schema_fetch failed: {e}")
        return {}

    column_map = parse_column_map_from_ddl(schema_ddl)
    return {"schema_ddl": schema_ddl, "column_map": column_map}


async def _tool_kb_join_discovery(state: SQLAgentState, search_query: str) -> dict:
    """Fetch documented join paths for all currently grounded tables."""
    if state.get("db_type", "").lower() in {"excel", "gsheet"}:
        _log.info("[tool] kb_join_discovery skipped — file source is non-relational")
        return {}

    grounded = state.get("grounded_tables", [])
    if not grounded:
        return {}

    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        kb_joins = await adapter.get_joins(grounded, state["company_code"], state["connection_id"])
    except Exception as e:
        _log.warning(f"[tool] kb_join_discovery failed: {e}")
        return {}

    # Validate INFERRED joins against FK column metadata from accumulated kb_columns
    kb_columns = state.get("kb_columns", [])
    fk_column_set: set[tuple[str, str]] = {
        (r["table"].lower(), r["column"].lower())
        for r in kb_columns
        if r.get("is_foreign")
    }
    if fk_column_set:
        validated: list = []
        for j in kb_joins:
            if (j.get("edge_type") or "").upper() != "INFERRED":
                validated.append(j)
                continue
            lt, lc = j.get("left_table", "").lower(), j.get("left_column", "").lower()
            rt, rc = j.get("right_table", "").lower(), j.get("right_column", "").lower()
            if (lt, lc) in fk_column_set or (rt, rc) in fk_column_set:
                validated.append(j)
            else:
                _log.warning(
                    f"[tool] Dropping suspect INFERRED join: "
                    f"{j.get('left_table')}.{lc} = {j.get('right_table')}.{rc}"
                )
        kb_joins = validated

    return {"kb_joins": kb_joins}


async def _tool_kb_metric_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find business metric definitions for grounded tables."""
    query = search_query or state["query"]
    grounded = state.get("grounded_tables", [])
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_metrics = await adapter.get_metrics(
            query, state["company_code"], state["connection_id"], grounded,
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_metric_lookup failed: {e}")
        return {}
    result: dict = {"kb_metrics": kb_metrics}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_constraint_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find table-specific constraints and value rules."""
    query = search_query or state["query"]
    grounded = state.get("grounded_tables", [])
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_constraints = await adapter.get_constraints(
            query, grounded, state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_constraint_lookup failed: {e}")
        return {}

    # Agent4 stores both constraint and business_rule records in the same Qdrant
    # collection. Split them here so that only real constraints flow into
    # kb_constraints and agent4 business_rule records are converted to
    # KBBusinessRuleResult and routed to kb_business_rules — the same state key
    # used by agent7, giving the context assembler a single unified source.
    real_constraints: list[KBConstraintResult] = []
    agent4_rules: list[KBConstraintResult] = []
    for c in kb_constraints:
        if c.get("record_type") == "business_rule" or c.get("table", "*") == "*" or c.get("operator", "") == "global":
            agent4_rules.append(c)
        else:
            real_constraints.append(c)

    converted_rules: list[KBBusinessRuleResult] = [
        KBBusinessRuleResult(
            rule_id=(
                c.get("column_id")
                or f"{c.get('table', '')}_{c.get('column', '')}".strip("_")
                or "agent4_rule"
            ),
            rule_type="restriction",
            description=c.get("description") or c.get("business_context") or "",
            sql_hint=c.get("bound") or "",
            affected_tables=[c["table"]] if c.get("table") and c["table"] not in ("*", "") else [],
            affected_columns=[c["column_id"]] if c.get("column_id") else [],
            unknown_tables=[],
            unknown_columns=[],
            has_schema_binding=bool(c.get("table") and c["table"] not in ("*", "")),
            confidence=c.get("confidence", 0.5),
        )
        for c in agent4_rules
    ]

    merged_filters = _constraints_to_mandatory_filters(
        real_constraints, list(state.get("mandatory_filters") or [])
    )
    merged_filters = _business_rules_to_mandatory_filters(converted_rules, merged_filters)

    result: dict = {
        "kb_constraints": real_constraints,
        "kb_business_rules": converted_rules,
        "mandatory_filters": merged_filters,
    }
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_derived_logic_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find CASE WHEN expressions and computed column definitions."""
    query = search_query or state["query"]
    grounded = state.get("grounded_tables", [])
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_derived_logic = await adapter.get_derived_logic(
            query, grounded, state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_derived_logic_lookup failed: {e}")
        return {}
    result: dict = {"kb_derived_logic": kb_derived_logic}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_business_rule_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find global company business rules and data governance rules."""
    query = search_query or state["query"]
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        business_rules = await adapter.get_business_rules(
            query, state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_business_rule_lookup failed: {e}")
        return {}
    merged_filters = _business_rules_to_mandatory_filters(
        business_rules, list(state.get("mandatory_filters") or [])
    )
    result: dict = {"kb_business_rules": business_rules, "mandatory_filters": merged_filters}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_role_mapping_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find schema columns representing business roles (manager, owner, approver, etc.)."""
    query = search_query or state["query"]
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_role_mappings = await adapter.get_role_mappings(
            query, state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_role_mapping_lookup failed: {e}")
        return {}
    result: dict = {"kb_role_mappings": kb_role_mappings}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_flow_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find process flow definitions (status lifecycle, stage sequences) from agent9."""
    query = search_query or state["query"]
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_flows = await adapter.get_flows(
            query, state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_flow_lookup failed: {e}")
        return {}
    result: dict = {"kb_flows": kb_flows}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


async def _tool_kb_kpi_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Find KPI formula definitions composed from metrics and derived logic (agent10)."""
    query = search_query or state["query"]
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        kb_kpis = await adapter.get_kpis(
            query, state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
        )
    except Exception as e:
        _log.warning(f"[tool] kb_kpi_lookup failed: {e}")
        return {}
    result: dict = {"kb_kpis": kb_kpis}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


def _is_referential_integrity_record(mf: dict) -> bool:
    """Detect and reject FK/referential-integrity records that are tagged as
    mandatory filters in the KB but aren't actually business governance rules.

    Example of a record we want to skip:
        sql_fragment: "oim_projects.proposal_fk = proposals.proposal_id"
        description:  "Referential constraint: oim_projects.proposal_fk must
                       reference proposals.proposal_id"

    These are schema-level FK integrity assertions (they belong in JOIN PATHS,
    not in WHERE clauses). Surfacing them as mandatory filters pollutes the
    context and drowns out the real governance filters like
    `groups.is_testing_account = 0`.
    """
    desc = (mf.get("description") or "").lower().strip()
    sql = (mf.get("sql_fragment") or "").strip()
    if any(marker in desc for marker in (
        "referential constraint",
        "referential integrity",
        "foreign key constraint",
        "must reference",
    )):
        return True
    # Shape check: "tableA.col = tableB.col" with no operator other than `=`
    # and no quoted literal is a join predicate, not a filter.
    if sql and "=" in sql:
        stripped = sql.replace(" ", "")
        # crude but effective — looks like "a.b=c.d" with two dotted idents
        if "." in stripped:
            left, _, right = stripped.partition("=")
            if (
                left.count(".") == 1
                and right.count(".") == 1
                and "'" not in stripped
                and '"' not in stripped
                and " and " not in sql.lower()
                and " or " not in sql.lower()
            ):
                return True
    return False


async def _tool_kb_mandatory_filter_lookup(state: SQLAgentState, search_query: str) -> dict:
    """Get non-negotiable business filters relevant to grounded tables.

    Two-pass retrieval:
    1. Deterministic scroll: fetches ALL company mandatory filters (allow_global=True),
       then keeps any filter whose primary_table, join_table, or `tables` list intersects
       with grounded tables OR join-neighbour tables. Catches cross-table governance
       filters (e.g. groups.is_testing_account=0 applies whenever proposals joins groups).
    2. Semantic search: runs get_constraints() with the pre-computed constraint retrieval
       query, then promotes any results flagged is_mandatory_filter=True in structureddata.
       Rescues records with incorrect table metadata that the scroll-pass would miss.

    Also filters out FK / referential-integrity records that the KB may have
    mis-tagged as mandatory filters — see `_is_referential_integrity_record`.
    """
    grounded = state.get("grounded_tables", [])
    if not grounded:
        return {}

    # Build the "relevant table" universe: grounded ∪ any neighbour in kb_joins
    relevant: set[str] = {t.lower() for t in grounded}
    for j in state.get("kb_joins", []):
        lt = (j.get("left_table") or "").lower()
        rt = (j.get("right_table") or "").lower()
        if lt in relevant or rt in relevant:
            if lt:
                relevant.add(lt)
            if rt:
                relevant.add(rt)

    adapter = KBAdapter(connection_id=state.get("connection_id"))

    # Pass 1 — deterministic scroll for all mandatory-tagged records
    try:
        all_filters = await adapter.get_mandatory_filters(
            [], state["company_code"], state["connection_id"], allow_global=True
        )
    except Exception as e:
        _log.warning(f"[tool] kb_mandatory_filter_lookup (scroll pass) failed: {e}")
        all_filters = []

    kept: list = []
    kept_frags: set[str] = set()
    rejected_ri = 0
    for mf in all_filters:
        if _is_referential_integrity_record(mf):
            rejected_ri += 1
            continue
        primary = (mf.get("primary_table") or "").lower()
        join_tbl = (mf.get("join_table") or "").lower()
        filter_tbl = (mf.get("filter_table") or "").lower()
        if primary in relevant or join_tbl in relevant or filter_tbl in relevant:
            kept.append(mf)
            kept_frags.add((mf.get("sql_fragment") or "").strip())

    # Pass 2 — semantic search using cached constraint retrieval query
    transformed_queries: dict = {}
    is_fresh = False
    try:
        transformed_queries, is_fresh = await _get_transformed_queries(state)
        constraint_query = (
            transformed_queries.get("constraint")
            or search_query
            or state["query"]
        )
        semantic_constraints = await adapter.get_constraints(
            constraint_query, list(grounded), state["company_code"], state["connection_id"],
            transformed_queries=transformed_queries,
            top_k=20,
        )
        semantic_added = 0
        for c in semantic_constraints:
            # Only promote constraints whose bound value is a real SQL filter condition
            frag = (c.get("bound") or "").strip()
            if not frag or not _looks_like_sql(frag):
                continue
            if frag in kept_frags:
                continue
            mf = KBMandatoryFilterResult(
                sql_fragment=frag,
                description=c.get("description") or c.get("business_context") or frag,
                primary_table=c.get("primary_entity") or c.get("table") or "",
                filter_table=c.get("table") or "",
                requires_join=bool(c.get("requires_join_table")),
                join_table=c.get("requires_join_table") or "",
                join_condition=c.get("requires_join_condition") or "",
            )
            if _is_referential_integrity_record(mf):
                continue
            kept.append(mf)
            kept_frags.add(frag)
            semantic_added += 1
    except Exception as e:
        _log.warning(f"[tool] kb_mandatory_filter_lookup (semantic pass) failed: {e}")
        is_fresh = False

    _log.info(
        f"[tool] kb_mandatory_filter_lookup: kept {len(kept)} filters "
        f"for grounded={grounded} (relevant_tables={len(relevant)}, "
        f"rejected_referential_integrity={rejected_ri})"
    )

    result: dict = {"mandatory_filters": kept}
    if is_fresh:
        result["kb_transformed_queries"] = transformed_queries
    return result


_TEMPORAL_NOISE = _re.compile(
    r'\b(?:last|this|next|previous|current|past|today|yesterday|ytd|mtd)'
    r'(?:\s+(?:quarter|month|week|year|day))?\b',
    _re.IGNORECASE,
)
_QUESTION_NOISE = _re.compile(
    r'\b(?:what|are|the|top|most|get|find|show|list|give|me|how|many|'
    r'which|count|of|a|an|and|or|by|for|in|on|at|be|is|was|were|'
    r'has|have|had|do|does|did|\d+)\b',
    _re.IGNORECASE,
)


def _extract_entity_terms(query: str) -> str:
    """Strip temporal and question noise; return entity-focused terms for Qdrant."""
    q = _TEMPORAL_NOISE.sub(' ', query)
    q = _QUESTION_NOISE.sub(' ', q)
    q = _re.sub(r'\s+', ' ', q).strip()
    return q if len(q) >= 3 else query


async def _tool_graph_table_join_discovery(state: SQLAgentState, search_query: str) -> dict:
    """Graph-first table and join discovery.

    Unlike kb_table_search (which relies purely on semantic similarity to ground
    tables) this tool:
      1. Semantically finds seed candidate tables for the query.
      2. Fetches ALL join edges touching those seeds from Qdrant — this surfaces
         first-order graph neighbours even if they did not rank in the semantic
         search (e.g. sales_order_items discovered as a neighbour of products).
      3. Expands the candidate set to include every direct graph neighbour of the
         seeds so the LLM can evaluate which neighbour table is the correct one
         (e.g. sales_order_items.qty vs oim_job_items.sale_price).
      4. Runs plan_join_paths() to produce an ordered, minimal join sequence.
      5. Fetches DDL for all discovered tables so the LLM can inspect columns.

    Use this EARLY for queries involving multiple business entities that need
    joining (e.g. "most sold products", "revenue by customer", "orders by
    category"). The graph neighbourhood expansion is the key advantage: it
    surfaces tables connected to the seed via FK edges that semantic search
    alone would miss.
    """
    if state.get("db_type", "").lower() in {"excel", "gsheet"}:
        _log.info("[tool] graph_table_join_discovery skipped — file source is non-relational")
        return {}

    if not search_query:
        search_query = state.get("query", "")

    adapter = KBAdapter(connection_id=state.get("connection_id"))
    company_code = state["company_code"]
    effective_map = _effective_map(state)
    existing_grounded = list(state.get("grounded_tables", []))

    # Step 1 — semantic table search with entity-focused query
    entity_query = _extract_entity_terms(search_query)
    try:
        kb_tables = await adapter.get_tables(entity_query, company_code, state["connection_id"], top_k=10)
        # If cleaned query returned sparse results, also try original and merge
        if len(kb_tables) < 3 and entity_query != search_query:
            fallback = await adapter.get_tables(search_query, company_code, state["connection_id"], top_k=10)
            seen = {r["table"] for r in kb_tables if r.get("table")}
            kb_tables = kb_tables + [r for r in fallback if r.get("table") not in seen]
        # Phase 5: never seed a framework/internal (cruft) table for graph expansion
        _cruft_rows = [r for r in kb_tables if r.get("is_cruft")]
        if _cruft_rows:
            kb_tables = [r for r in kb_tables if not r.get("is_cruft")]
            _log.info(
                f"[tool] graph_table_join_discovery: excluded {len(_cruft_rows)} "
                f"framework/internal table(s): {[r.get('table') for r in _cruft_rows]}"
            )
    except Exception as e:
        _log.warning(f"[tool] graph_table_join_discovery: table search failed: {e}")
        return {}

    seed_tables = [
        effective_map[r["table"].lower()]
        for r in kb_tables
        if r.get("table") and r["table"].lower() in effective_map
    ]

    # Direct injection: if any effective table name appears literally in the
    # original search_query, seed it regardless of Qdrant ranking.
    query_lower = search_query.lower()
    for tbl_lower, canonical in effective_map.items():
        if tbl_lower in query_lower and canonical not in seed_tables:
            seed_tables.append(canonical)

    # Merge with already-grounded tables so neighbour expansion covers the full
    # working set.
    all_query_tables = list(dict.fromkeys(seed_tables + existing_grounded))

    if not all_query_tables:
        _log.debug("[tool] graph_table_join_discovery: no candidate tables found")
        return {"kb_tables": kb_tables}

    # Step 2 — fetch ALL join edges for the candidate set
    # MatchAny means "either left_table OR right_table is in my list", so this
    # returns first-order neighbours automatically.
    try:
        kb_joins = await adapter.get_joins(all_query_tables, company_code, state["connection_id"])
    except Exception as e:
        _log.warning(f"[tool] graph_table_join_discovery: join fetch failed: {e}")
        kb_joins = []

    # Step 3 — expand to graph neighbours of seed tables
    neighbour_tables: list[str] = []
    if kb_joins:
        G = build_nx_graph(kb_joins)
        all_query_lower = {t.lower() for t in all_query_tables}
        for node in list(G.nodes()):
            if node.lower() not in all_query_lower:
                continue
            for neighbour in G.neighbors(node):
                n_lower = neighbour.lower()
                if n_lower not in all_query_lower and n_lower in effective_map:
                    canonical = effective_map[n_lower]
                    if canonical not in neighbour_tables:
                        neighbour_tables.append(canonical)

    # Step 4 — run join path planning for seed + neighbour combined set
    planning_targets = list(dict.fromkeys(all_query_tables + neighbour_tables))
    if kb_joins and len(planning_targets) >= 2:
        full_graph = await get_cached_graph(company_code, state["connection_id"])
        planned_joins, intermediates, path_failed = plan_join_paths(
            kb_joins, planning_targets, G=full_graph
        )
        if path_failed:
            _log.warning(
                "[tool] graph_table_join_discovery: no join path found for tables %s",
                planning_targets,
            )
    else:
        planned_joins, intermediates = kb_joins, []

    # Step 5 — fetch DDL for seeds + neighbours (so LLM can inspect columns)
    ddl_targets = list(dict.fromkeys(all_query_tables + neighbour_tables))
    extra_ddl = ""
    extra_column_map: dict = {}
    if ddl_targets:
        langchain_db = get_langchain_db(state["connection_id"])
        try:
            extra_ddl = await get_cached_table_schema(
                state["connection_id"], ddl_targets, langchain_db, state["user_id"]
            )
            extra_column_map = parse_column_map_from_ddl(extra_ddl)
        except Exception as e:
            _log.warning(f"[tool] graph_table_join_discovery: DDL fetch failed: {e}")

    new_grounded = list(dict.fromkeys(
        seed_tables
        + neighbour_tables
        + [effective_map[t.lower()] for t in intermediates if t.lower() in effective_map]
    ))

    result: dict = {
        "kb_tables": kb_tables,
        "grounded_tables": new_grounded,
        "kb_joins": planned_joins,
    }
    if extra_ddl:
        result["schema_ddl"] = extra_ddl
    if extra_column_map:
        result["column_map"] = extra_column_map

    _log.info(
        f"[tool] graph_table_join_discovery: seeds={seed_tables}, "
        f"neighbours={neighbour_tables}, planned_joins={len(planned_joins)}, "
        f"intermediates={intermediates}"
    )
    return result


async def _tool_schema_graph_analysis(state: SQLAgentState, search_query: str) -> dict:
    """Run graph-based join path planning to discover intermediate tables."""
    kb_joins = state.get("kb_joins", [])
    grounded = state.get("grounded_tables", [])

    if not kb_joins or not grounded:
        return {}

    try:
        full_graph = await get_cached_graph(state["company_code"], state["connection_id"])
        planned_joins, intermediate_tables, path_failed = plan_join_paths(
            kb_joins, grounded, G=full_graph
        )
        if path_failed:
            _log.warning(
                "[tool] schema_graph_analysis: no join path found for tables %s", grounded
            )
    except Exception as e:
        _log.warning(f"[tool] schema_graph_analysis failed: {e}")
        return {}

    if not intermediate_tables:
        return {"kb_joins": planned_joins}

    effective_map = _effective_map(state)
    existing_lower = {t.lower() for t in grounded}
    ddl_targets = [
        effective_map[t.lower()]
        for t in intermediate_tables
        if t.lower() in effective_map and t.lower() not in existing_lower
    ]

    extra_ddl = ""
    extra_column_map: dict = {}
    if ddl_targets:
        langchain_db = get_langchain_db(state["connection_id"])
        try:
            extra_ddl = await get_cached_table_schema(
                state["connection_id"], ddl_targets, langchain_db, state["user_id"]
            )
            extra_column_map = parse_column_map_from_ddl(extra_ddl)
        except Exception as e:
            _log.warning(f"[tool] schema_graph_analysis: DDL fetch failed: {e}")

    new_grounded = [effective_map[t.lower()] for t in intermediate_tables if t.lower() in effective_map]

    result: dict = {"kb_joins": planned_joins, "grounded_tables": new_grounded}
    if extra_ddl:
        result["schema_ddl"] = extra_ddl
    if extra_column_map:
        result["column_map"] = extra_column_map
    return result


# ---------------------------------------------------------------------------
# Also fetch schema for grounded tables if needed (used by column fetch)
# ---------------------------------------------------------------------------

async def _tool_kb_column_fetch(state: SQLAgentState, search_query: str) -> dict:
    """Fetch all column intelligence for currently grounded tables (by table, not semantic)."""
    grounded = state.get("grounded_tables", [])
    if not grounded:
        return {}
    adapter = KBAdapter(connection_id=state.get("connection_id"))
    try:
        kb_columns = await adapter.get_columns(grounded, state["company_code"], state["connection_id"])
    except Exception as e:
        _log.warning(f"[tool] kb_column_fetch failed: {e}")
        return {}
    return {"kb_columns": kb_columns}


# ---------------------------------------------------------------------------
# Registry — maps tool_name → async function
# ---------------------------------------------------------------------------

TOOL_REGISTRY: dict[str, Callable] = {
    "kb_table_search":              _tool_kb_table_search,
    "kb_column_search":             _tool_kb_column_search,
    "kb_column_fetch":              _tool_kb_column_fetch,
    "kb_schema_fetch":              _tool_kb_schema_fetch,
    "kb_join_discovery":            _tool_kb_join_discovery,
    "kb_metric_lookup":             _tool_kb_metric_lookup,
    "kb_constraint_lookup":         _tool_kb_constraint_lookup,
    "kb_derived_logic_lookup":      _tool_kb_derived_logic_lookup,
    "kb_business_rule_lookup":      _tool_kb_business_rule_lookup,
    "kb_role_mapping_lookup":       _tool_kb_role_mapping_lookup,
    "kb_flow_lookup":               _tool_kb_flow_lookup,
    "kb_kpi_lookup":                _tool_kb_kpi_lookup,
    "kb_mandatory_filter_lookup":   _tool_kb_mandatory_filter_lookup,
    "schema_graph_analysis":        _tool_schema_graph_analysis,
    "graph_table_join_discovery":   _tool_graph_table_join_discovery,
}

VALID_TOOL_NAMES: set[str] = set(TOOL_REGISTRY.keys())


def get_tool_description(tool_name: str) -> str:
    """Return a short description for a tool name (for UI display)."""
    _DESC = {
        "kb_table_search":              "Searching for relevant tables in the knowledge base",
        "kb_column_search":             "Discovering columns matching query entities",
        "kb_column_fetch":              "Loading column intelligence for grounded tables",
        "kb_schema_fetch":              "Fetching schema definitions for identified tables",
        "kb_join_discovery":            "Finding join paths between tables",
        "kb_metric_lookup":             "Looking up business metric definitions",
        "kb_constraint_lookup":         "Finding applicable constraints and value rules",
        "kb_derived_logic_lookup":      "Checking for computed column definitions",
        "kb_business_rule_lookup":      "Loading global business rules and governance filters",
        "kb_role_mapping_lookup":       "Resolving business roles to schema columns",
        "kb_flow_lookup":               "Loading process flow and status lifecycle definitions",
        "kb_kpi_lookup":                "Looking up KPI formula definitions",
        "kb_mandatory_filter_lookup":   "Retrieving non-negotiable business filters",
        "schema_graph_analysis":        "Analyzing join graph for intermediate tables",
        "graph_table_join_discovery":   "Graph-based table and join path discovery",
    }
    return _DESC.get(tool_name, f"Running {tool_name}")
