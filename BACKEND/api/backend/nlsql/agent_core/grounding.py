"""Shared table-grounding helpers.

Single source of truth for:
  - Parallel KB retrieval (table hits, column signals, global mandatory filters)
  - Candidate pool assembly with priority ordering
  - High-signal gating (refuse lexical-only grounding)
  - LLM table selector invocation

Used by both:
  - `nlsql.agent_core.nodes.table_grounder.table_grounder_node` — initial grounding
  - `nlsql.agent_core.tool_registry._tool_kb_table_search` — executor-side re-grounding
"""
from __future__ import annotations

import asyncio
import logging

from nlsql.agent_core.kb_adapter import KBAdapter, transform_query_for_retrieval
from nlsql.agent_core.kb_types import TableSelection
from nlsql.agent_core.prompts import TABLE_SELECTOR_PROMPT
from nlsql.agent_core.state import SQLAgentState
from services.large_db_planning import rank_table_names_for_query
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.grounding")

# Upper bound on tables handed to the selector LLM — keeps the prompt bounded
# while still giving the model enough context to make a good pick.
TABLE_SELECTOR_CANDIDATE_POOL = 20
TABLE_SELECTOR_MAX_OUTPUT = 5


async def _schema_column_signals(
    connection_id: int,
    effective_tables: list,
    query: str,
    user_id: int | None = None,
) -> list[dict]:
    """Return {table, column} dicts for cached schema columns matching query tokens.

    Reads Redis schema cache only — no DB hit, no KB required.
    Empty result when cache cold or Redis unavailable.
    """
    if not connection_id or not effective_tables or not query:
        return []
    try:
        from services.schema_cache import get_cached_columns_for_connection
        columns = await asyncio.wait_for(
            get_cached_columns_for_connection(connection_id, list(effective_tables), user_id=user_id),
            timeout=3.0,
        )
    except Exception as exc:
        _log.warning(f"[grounding] _schema_column_signals failed: {exc}")
        return []

    import re as _re

    # Tokenize + expand suffix variants: leads→lead, leaders→lead, leader→lead
    raw_tokens = _re.findall(r'[a-z]{3,}', query.lower())
    _STOP = {
        'the', 'and', 'for', 'all', 'are', 'not', 'was', 'has', 'had', 'can', 'but',
        'from', 'this', 'that', 'with', 'have', 'will', 'what', 'give', 'list', 'show',
        'get', 'find', 'how', 'many', 'much', 'who', 'their', 'each', 'per', 'into',
    }
    tokens: set = set()
    for t in raw_tokens:
        if t not in _STOP:
            tokens.add(t)
            if t.endswith('ers') and len(t) > 5:
                tokens.add(t[:-3])        # leaders → lead
            elif t.endswith('er') and len(t) > 4:
                tokens.add(t[:-2])        # leader  → lead
            elif t.endswith('ing') and len(t) > 5:
                tokens.add(t[:-3])        # leading → lead
            elif t.endswith('s') and len(t) > 4:
                tokens.add(t[:-1])        # leads   → lead

    if not tokens:
        return []

    results: list = []
    seen: set = set()
    for item in columns:
        tbl = item.get('table', '')
        col = item.get('column', '')
        if not tbl or not col:
            continue
        col_parts = set(_re.findall(r'[a-z]{2,}', col.lower()))
        score = sum(
            1.0 for tok in tokens
            if tok in col_parts or any(p.startswith(tok) for p in col_parts)
        )
        if score > 0:
            key = (tbl.lower(), col.lower())
            if key not in seen:
                seen.add(key)
                results.append({'table': tbl, 'column': col, '_score': score})

    results.sort(key=lambda x: -x['_score'])
    return results[:40]


def effective_map(state: SQLAgentState) -> dict[str, str]:
    """Lower-case → original-case map of the effective_tables list."""
    return {t.lower(): t for t in state["effective_tables"]}


async def fetch_grounding_signals(
    state: SQLAgentState,
    search_query: str,
) -> tuple[list, list, list, list, dict]:
    """Fetch KB table hits, column signals, mandatory filters, and business rules in parallel.

    Runs KB table search with both the caller-supplied search_query AND the raw
    user query (when they differ) so we don't drop entity terms during query
    rewriting. Returns (kb_tables, column_signals, global_filter_records, business_rules,
    transformed_queries).

    Uses Query-Aware Retrieval: transforms the raw user query into type-specific
    retrieval phrases for each KB record type to improve retrieval accuracy.
    """
    raw_query = state["query"]
    adapter = KBAdapter(connection_id=state.get("connection_id"))

    # Query-Aware Retrieval: transform query for each record type
    # This ensures search vectors align with stored document vectors
    transformed_queries = await transform_query_for_retrieval(
        raw_query,
        record_types=["table", "column", "constraint", "business_rule"]
    )
    _log.debug(f"[grounding] Transformed queries for {len(transformed_queries)} record types")

    async def _safe(coro, label: str, default):
        try:
            return await coro
        except Exception as e:
            _log.warning(f"[grounding] {label} failed: {e}")
            return default

    tasks = [
        _safe(adapter.get_tables(search_query or raw_query, state["company_code"], state["connection_id"],
                                  transformed_queries=transformed_queries),
              "get_tables(search_query)", []),
        _safe(adapter.get_columns_by_query(raw_query, state["company_code"], state["connection_id"],
                                            transformed_queries=transformed_queries),
              "column_signals", []),
        _safe(adapter.get_mandatory_filters([], state["company_code"], state["connection_id"], allow_global=True),
              "global_mandatory_filters", []),
        _safe(_schema_column_signals(state["connection_id"], state["effective_tables"], raw_query, user_id=state.get("user_id")),
              "schema_column_signals", []),
        _safe(adapter.get_business_rules(search_query or raw_query, state["company_code"], state["connection_id"],
                                          transformed_queries=transformed_queries),
              "business_rules", []),
    ]
    if search_query and search_query.strip().lower() != raw_query.strip().lower():
        tasks.append(
            _safe(adapter.get_tables(raw_query, state["company_code"], state["connection_id"],
                                      transformed_queries=transformed_queries),
                  "get_tables(raw_query)", [])
        )

    results = await asyncio.gather(*tasks)
    kb_tables = list(results[0])
    column_signals = list(results[1])
    filter_records = list(results[2])
    schema_col_signals = list(results[3])
    business_rules = list(results[4])

    # Merge schema-cache column signals into column_signals (dedup by table+column)
    _seen_cols = {(r.get("table", "").lower(), r.get("column", "").lower()) for r in column_signals}
    for r in schema_col_signals:
        key = (r.get("table", "").lower(), r.get("column", "").lower())
        if key not in _seen_cols:
            column_signals.append(r)
            _seen_cols.add(key)

    if len(results) > 5:
        existing = {r.get("table", "").lower() for r in kb_tables}
        for r in results[5]:
            if r.get("table", "").lower() not in existing:
                kb_tables.append(r)
                existing.add(r.get("table", "").lower())

    # Phase 5: exclude framework/internal (cruft) tables from grounding entirely.
    # agent1 flags them `structureddata.iscruft`; they carry no business meaning and
    # must never anchor table selection or SQL generation.
    _cruft_rows = [r for r in kb_tables if r.get("is_cruft")]
    if _cruft_rows:
        kb_tables = [r for r in kb_tables if not r.get("is_cruft")]
        _log.info(
            f"[grounding] dropped {len(_cruft_rows)} framework/internal table(s) from grounding: "
            f"{[r.get('table') for r in _cruft_rows]}"
        )
    return kb_tables, column_signals, filter_records, business_rules, transformed_queries


def build_candidate_pool(
    state: SQLAgentState,
    kb_tables: list,
    column_signals: list,
    filter_records: list,
    business_rules: list | None = None,
) -> tuple[list[str], set[str]]:
    """Assemble a priority-ordered candidate pool for the LLM selector.

    Priority order:
      1. Tables named as primary_entity / join_table in any mandatory filter (authoritative)
      2. Tables matched by KB semantic table search (business_purpose match)
      3. Tables owning columns that matched the query (column signals)
      4. Tables named in business rule affected_tables (schema-validated, high-signal)
      5. Lexical keyword rank — HIGH_SIGNAL=False, only used by the selector as a fallback pool filler

    Returns (candidates, high_signal_set). Lexical-only tables DO NOT appear in
    the high_signal set — callers must check `high_signal` before grounding on
    anything to avoid alphabetical-fallback garbage.
    """
    emap = effective_map(state)
    seen: set[str] = set()
    candidates: list[str] = []
    high_signal: set[str] = set()

    def _add(name_lower: str, high: bool) -> None:
        if name_lower and name_lower in emap and name_lower not in seen:
            seen.add(name_lower)
            candidates.append(emap[name_lower])
            if high:
                high_signal.add(name_lower)

    # User-explicitly-pinned tables always treated as high-signal.
    # When list exceeds pool cap, rank by relevance first so the cap keeps the
    # most-relevant tables rather than the first N alphabetically.
    user_pinned = list(state.get("user_pinned_tables") or [])
    if len(user_pinned) > TABLE_SELECTOR_CANDIDATE_POOL:
        try:
            user_pinned = rank_table_names_for_query(
                user_pinned, search_terms=state["query"], limit=TABLE_SELECTOR_CANDIDATE_POOL
            )
        except Exception:
            pass
    for t in user_pinned:
        _add(t.lower(), high=True)
    for mf in filter_records:
        _add((mf.get("primary_table") or "").lower(), high=True)
        _add((mf.get("join_table") or "").lower(), high=True)
    for r in kb_tables:
        _add((r.get("table") or "").lower(), high=True)
    for r in column_signals:
        _add((r.get("table") or "").lower(), high=True)
    # Business rule affected_tables are schema-validated names — treat as high-signal.
    # Only rules with has_schema_binding=True contain verified table names.
    for r in (business_rules or []):
        if r.get("has_schema_binding"):
            for t in (r.get("affected_tables") or []):
                _add(t.lower(), high=True)

    try:
        lex = rank_table_names_for_query(
            state["effective_tables"], search_terms=state["query"], limit=15
        )
        for t in lex:
            _add(t.lower(), high=False)
    except Exception:
        pass

    return candidates[:TABLE_SELECTOR_CANDIDATE_POOL], high_signal


def _format_table_profiles(kb_tables: list) -> str:
    lines = []
    for r in kb_tables:
        if not r.get("table"):
            continue
        header = f"- [SCHEMA PROFILE: {r['table']}] [{r.get('table_type', 'unknown')}"
        if r.get("entity_type"):
            header += f" | {r['entity_type']}"
        header += f"] {r.get('business_purpose', '') or 'No purpose documented'}"
        if r.get("is_cruft"):
            header += "  [FRAMEWORK/INTERNAL TABLE — do not use]"
        lines.append(header)
        if r.get("primary_key"):
            lines.append(f"  PK: {', '.join(r['primary_key'])} ({r.get('pk_source', 'ddl')})")
        if r.get("foreign_keys"):
            fk_strs = [f"{fk['column']} → {fk['ref_table']}.{fk['ref_column']}" for fk in r["foreign_keys"]]
            lines.append(f"  FK: {', '.join(fk_strs)}")
        hints = []
        if r.get("has_status_column"):
            hints.append("has status column")
        if r.get("has_time_columns"):
            hints.append("has time columns")
        if hints:
            lines.append(f"  Hints: {', '.join(hints)}")
    return "\n".join(lines) or "(no KB profiles retrieved)"


def _format_column_signals(column_signals: list) -> str:
    lines: list[str] = []
    seen_cols: set[tuple[str, str]] = set()
    for r in column_signals[:40]:
        tbl, col = r.get("table", ""), r.get("column", "")
        if not tbl or not col or (tbl.lower(), col.lower()) in seen_cols:
            continue
        seen_cols.add((tbl.lower(), col.lower()))
        hints: list[str] = []
        role = r.get("role", "") or ""
        if role:
            hints.append(f"role={role}")
        if r.get("is_primary"):
            hints.append("PK")
        if r.get("is_foreign"):
            hints.append("FK")
        agg = r.get("aggregation") or "NONE"
        if agg not in ("NONE", ""):
            hints.append(f"agg={agg}")
        lines.append(f"- {tbl}.{col} ({r.get('datatype', '')}): {', '.join(hints)}")
    return "\n".join(lines) or "(no column signals retrieved)"


def _format_primary_entities(filter_records: list, emap: dict) -> str:
    lines = [
        f"- {mf.get('primary_table')} (from mandatory filter: {mf.get('description', '')[:80]})"
        for mf in filter_records
        if mf.get("primary_table", "").lower() in emap
    ]
    return "\n".join(lines[:10]) or "(no mandatory-filter entities found)"


def _format_business_rules(business_rules: list) -> str:
    lines: list[str] = []
    for r in business_rules[:10]:
        desc = r.get("description", "")
        if not desc:
            continue
        rule_type = r.get("rule_type", "other")
        rule_id = r.get("rule_id", "")
        parts = [f"- [{rule_type}] {rule_id}: {desc}"]
        if r.get("sql_hint"):
            parts.append(f"  SQL: {r['sql_hint']}")
        if r.get("affected_tables"):
            parts.append(f"  Tables: {', '.join(r['affected_tables'])}")
        lines.append("\n".join(parts))
    return "\n".join(lines) or "(no business rules retrieved)"


async def run_table_selector(
    state: SQLAgentState,
    candidates: list[str],
    high_signal: set[str],
    kb_tables: list,
    column_signals: list,
    filter_records: list,
    business_rules: list,
) -> tuple[list[str], bool]:
    """Invoke the LLM table selector on the pre-assembled candidate pool.

    Returns (selected_tables, llm_succeeded).
      - On success: selected_tables contains the LLM's choice (possibly empty
        — we RESPECT that as "no candidate fits").
      - On failure: selected_tables is empty and the caller should fall back
        to high-signal candidates via `fallback_selection`.
    """
    if not state["effective_tables"]:
        return [], True  # nothing to select from; treat as "LLM returned empty"

    emap = effective_map(state)
    intent = state.get("structured_intent") or {}
    intent_summary = intent.get("intent_summary") or state["query"]
    metric = intent.get("metric", "")
    key_entities = ", ".join(intent.get("key_entities", []) or [])

    selector_input = f"""User Query: {state["query"]}

⚡ FIRST SOURCE OF TRUTH — Read and apply these before all other signals below:

KB BUSINESS RULES (authoritative domain terminology — business terms mapped to exact table names):
{_format_business_rules(business_rules)}

AUTHORITATIVE PRIMARY ENTITIES (tables required by mandatory business filters — must be included):
{_format_primary_entities(filter_records, emap)}

---

Query Intent:
- Metric: {metric or 'N/A'}
- Key entities: {key_entities or 'N/A'}
- Summary: {intent_summary}

KB TABLE PROFILES:
{_format_table_profiles(kb_tables)}

COLUMN SIGNALS (tables owning columns that match query terms):
{_format_column_signals(column_signals)}

Available Tables (choose ONLY from this list, exact names):
{', '.join(state["effective_tables"])}

Select the tables needed to answer this query. KB BUSINESS RULES and AUTHORITATIVE PRIMARY ENTITIES are your primary signal — prefer tables named there. Use COLUMN SIGNALS to resolve entity-name ambiguity, and ignore tables that only lexically resemble the query."""

    try:
        selector_llm = get_llm_lite().with_structured_output(
            TableSelection, method="function_calling"
        )
        selection: TableSelection = await selector_llm.ainvoke([
            {"role": "system", "content": TABLE_SELECTOR_PROMPT},
            {"role": "user", "content": selector_input},
        ])
    except Exception as e:
        _log.warning(f"[grounding] LLM selector failed: {e}")
        return [], False

    selected: list[str] = []
    seen_low: set[str] = set()
    for name in selection.selected_tables:
        low = name.lower()
        if low in emap and low not in seen_low:
            seen_low.add(low)
            selected.append(emap[low])
    _log.info(
        f"[grounding] LLM selector picked {selected} "
        f"(confidence={selection.confidence}) from {len(state['effective_tables'])} available tables"
    )
    return selected, True


def fallback_selection(candidates: list[str], high_signal: set[str]) -> list[str]:
    """Deterministic fallback: pick HIGH-SIGNAL candidates in priority order.

    Used ONLY when the LLM selector errored out. Never picks lexical-only
    candidates — prevents alphabetical-table regressions.
    """
    return [t for t in candidates if t.lower() in high_signal][:TABLE_SELECTOR_MAX_OUTPUT]


async def _expand_candidates_via_joins(
    state: SQLAgentState,
    candidates: list[str],
    high_signal: set[str],
) -> None:
    """Secondary pass: fetch KB join records for high-signal tables and add their
    join partners to the candidate pool as additional high-signal candidates.

    Mutates `candidates` and `high_signal` in-place.  This means a query that
    grounds only `oim_jobs` will also surface `campaign_codes` as a candidate
    when a join record `oim_jobs ↔ campaign_codes` exists — even before any
    agent1 record for `campaign_codes` is present.
    """
    if not high_signal:
        return
    emap = effective_map(state)
    high_signal_tables = [emap[t] for t in high_signal if t in emap]
    if not high_signal_tables:
        return
    try:
        adapter = KBAdapter()
        join_records = await adapter.get_joins(high_signal_tables, state["company_code"], state["connection_id"])
        seen_candidates = {c.lower() for c in candidates}
        for jr in join_records:
            for partner in (jr.get("left_table", ""), jr.get("right_table", "")):
                partner_lower = partner.lower()
                if not partner_lower or partner_lower in high_signal:
                    continue
                if partner_lower in emap and partner_lower not in seen_candidates:
                    candidates.append(emap[partner_lower])
                    high_signal.add(partner_lower)
                    seen_candidates.add(partner_lower)
                    _log.debug(f"[grounding] join-partner expansion added {partner!r}")
    except Exception as exc:
        _log.warning(f"[grounding] join partner expansion failed: {exc}")


async def ground_tables(
    state: SQLAgentState,
    search_query: str,
) -> dict:
    """Full grounding pipeline: signals → candidate pool → join expansion → LLM selector → fallback.

    Returns a state-update dict with keys: kb_tables, column_signal_count, grounded_tables.
    `grounded_tables` is capped at TABLE_SELECTOR_MAX_OUTPUT and is guaranteed
    to contain only high-signal tables (never alphabetical lexical noise).
    Note: kb_columns is intentionally NOT returned here — column_signals are
    cross-table hits used only for candidate discovery. kb_columns is populated
    by _tool_kb_column_fetch (scoped to grounded tables) via the tool executor.
    """
    kb_tables, column_signals, filter_records, business_rules, transformed_queries = await fetch_grounding_signals(state, search_query)
    candidates, high_signal = build_candidate_pool(state, kb_tables, column_signals, filter_records, business_rules)

    if not state["effective_tables"]:
        _log.warning(f"[grounding] No effective_tables for query={state['query']!r}. Returning empty.")
        return {
            "kb_tables": kb_tables,
            "column_signal_count": len(column_signals),
            "grounded_tables": [],
            "kb_transformed_queries": transformed_queries,
        }

    # Expand candidates with join partners of high-signal tables before the LLM sees them.
    # This surfaces tables like `campaign_codes` when only `oim_jobs` was initially grounded.
    await _expand_candidates_via_joins(state, candidates, high_signal)

    selected, llm_succeeded = await run_table_selector(
        state, candidates, high_signal, kb_tables, column_signals, filter_records, business_rules,
    )

    # LLM succeeded & returned empty → respect that; it means nothing fits.
    # LLM failed → fall back to high-signal candidates only.
    if not selected and not llm_succeeded:
        selected = fallback_selection(candidates, high_signal)
        _log.info(f"[grounding] LLM error fallback -> {selected}")

    return {
        "kb_tables": kb_tables,
        "column_signal_count": len(column_signals),
        "grounded_tables": selected[:TABLE_SELECTOR_MAX_OUTPUT],
        "kb_transformed_queries": transformed_queries,
    }
