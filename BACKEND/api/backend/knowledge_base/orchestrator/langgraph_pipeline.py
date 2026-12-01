"""
KB Creator — LangGraph Orchestration Pipeline (Async)

Execution order:
  agent0 → agent1 → agent2 → agent3 → graph_builder_temp
         → [agent4, agent5, agent6, agent7, agent8, agent9] (parallel via Send API)
         → agent10 → agent12
         → graph_persist_final → kb_persist_final

Agents 4-9 run in TRUE parallel using LangGraph's Send API (fan-out/fan-in).
All agents are async. LLM calls use ainvoke(). Sleeps use asyncio.sleep().

KEY RULE for parallel agents (4-9):
  - They receive full state via Send
  - They MUST return ONLY their single output key + _agent_timings
  - They must NOT return any other state fields (ddl, sop, tables, etc.)
  - LangGraph merges parallel results using Annotated reducers
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from typing import Any, Dict, List, Optional, Annotated, Tuple
import operator

from typing_extensions import TypedDict
from langgraph.graph import StateGraph, END
from langgraph.types import Send

from knowledge_base.agents.agent0_capability import agent0_capability_detector
from knowledge_base.agents.agent1_tables import agent1_tables
from knowledge_base.agents.agent2_columns import agent2_columns, agent2_structural, agent2_enricher
from knowledge_base.agents.categorical_profiler import categorical_profiler_node
from knowledge_base.agents.agent3_relationships import agent3_relationships
from knowledge_base.agents.agent4_constraints import agent4_constraints
from knowledge_base.agents.agent5_metrics import agent5_metrics
from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
from knowledge_base.agents.agent7_business_rules import agent7_business_rules
from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
from knowledge_base.agents.agent9_flows import agent9_flows
from knowledge_base.agents.agent10_kpis import agent10_kpis
from knowledge_base.agents.agent12_validation import agent12_validation
from knowledge_base.graph.build_graph import build_temp_graph, build_final_graph
from services.table_recommendation_service import recommend_tables
from config.database import db_manager as _db_manager

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Reducer for _agent_timings — merges dicts from parallel agents
# ---------------------------------------------------------------------------

def _merge_timings(a: Dict[str, float], b: Dict[str, float]) -> Dict[str, float]:
    """Merge two timing dicts — used as Annotated reducer for _agent_timings."""
    merged = dict(a or {})
    merged.update(b or {})
    return merged


# operator.add list fields written by the parallel fan-out (agents 4-9) and agent10.
# Sequential nodes after fan-in MUST NOT re-emit sibling lists — LangGraph would
# concatenate them onto themselves and double every record.
_ACCUMULATOR_KEYS: Tuple[str, ...] = (
    "constraints",
    "metrics",
    "derivedlogic",
    "businessrules",
    "rolemappings",
    "flows",
    "kpis",
)


def _without_foreign_accumulators(
    result: Dict[str, Any],
    own_keys: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    """Drop operator.add lists the sequential node does not own."""
    own = set(own_keys)
    return {k: v for k, v in result.items() if k not in _ACCUMULATOR_KEYS or k in own}


# ---------------------------------------------------------------------------
# Pipeline State
# ---------------------------------------------------------------------------

class PipelineState(TypedDict, total=False):
    # Inputs — read-only, never written by agents
    ddl: str
    sop: str
    doc_context: Optional[Any]   # DocContext | None — enrichment for agents 1-3 only

    # Optional context for table recommendations
    user: Optional[Any]  # User object
    connection: Optional[Any]  # Connection object
    connection_id: Optional[int]  # Connection ID for tracking
    company_code: Optional[str]
    db: Optional[Any]  # AsyncSession
    db_engine: Optional[Any]  # Callable[[str], List[Dict]] — live query executor for categorical_profiler
    dialect: Optional[str]  # SQL dialect for db_engine queries (e.g. "mysql")

    # Agent 0
    input_hash: str
    halt: bool
    error: Optional[str]
    capabilitymap: Dict[str, Any]

    # Agent 1
    tables: List[Dict[str, Any]]
    table_annotations: List[Dict[str, Any]]

    # Agent 2
    columns: List[Dict[str, Any]]
    column_annotations: List[Dict[str, Any]]
    categorical_profiles: Optional[Dict[str, List[str]]]
    value_sampling_result: Dict[str, Any]

    # Agent 3
    relationships: List[Dict[str, Any]]
    relationship_candidates: List[Dict[str, Any]]
    relationship_candidates_raw: List[Dict[str, Any]]
    relationships_all: List[Dict[str, Any]]
    confident_relationships: List[Dict[str, Any]]  # relationships_all minus pairs queued for Gate 1 (see 3F)
    relationship_annotations: List[Dict[str, Any]]
    join_clarification_queue: List[Any]

    # Graph
    graph_temp: Any
    graph: Any
    dependency_graph: Optional[Any]
    coverage_report: Optional[Dict[str, Any]]
    orphan_tables: Optional[List[str]]

    # Table Recommendations (generated before agents 4-9)
    table_recommendations: List[Dict[str, Any]]
    table_recommendations_debug: List[str]

    # Agent 4-9 outputs — MUST be Annotated because 6 agents write them in parallel
    constraints:   Annotated[List[Dict[str, Any]], operator.add]
    metrics:       Annotated[List[Dict[str, Any]], operator.add]
    derivedlogic:  Annotated[List[Dict[str, Any]], operator.add]
    businessrules: Annotated[List[Dict[str, Any]], operator.add]
    rolemappings:  Annotated[List[Dict[str, Any]], operator.add]
    flows:         Annotated[List[Dict[str, Any]], operator.add]

    # Agent 10 — MUST be Annotated with operator.add so agent12 reset does not overwrite accumulated state
    kpis:          Annotated[List[Dict[str, Any]], operator.add]

    # Agent 12
    knowledgebase: List[Dict[str, Any]]
    review_records: List[Dict[str, Any]]
    issueslog: List[Dict[str, Any]]
    validation_summary: Dict[str, Any]
    relationships_validated: List[Dict[str, Any]]

    graph_build_summary: Dict[str, Any]

    _kb_output_path: Optional[str]
    _graph_output_path: Optional[str]
    _issues_output_path: Optional[str]

    # Timings — Annotated so parallel agents can each contribute their timing
    _agent_timings: Annotated[Dict[str, float], _merge_timings]

    # Optional progress callback — set by run_pipeline() when streaming is requested.
    # Callable[[dict], Awaitable[None]]. Not serialized; parallel agents receive a copy
    # of the full state so they all share the same callable reference.
    _progress_callback: Optional[Any]

    # -----------------------------------------------------------------------
    # Incremental update fields (ddl_update / doc_update modes)
    # -----------------------------------------------------------------------
    pipeline_mode: str                         # "fresh" | "ddl_update" | "doc_update"

    # DDL diff outputs (set by _diff_schema in run_smart_pipeline)
    new_table_names: List[str]
    deleted_table_names: List[str]
    new_columns: Dict[str, List[str]]          # table → added col names
    deleted_columns: Dict[str, List[str]]      # table → removed col names
    affected_tables: List[str]                 # union of all four change sets
    snapshot: Dict[str, Any]                   # raw snapshot dict for post-run update
    parsed_tables: List[Dict[str, Any]]        # from parse_tables_from_ddl; carried to persist

    # Deletion targets (set by _compute_deletion_targets inside ddl_sub_paths_node)
    records_to_delete_by_table: List[str]      # table names for cascade delete
    records_to_delete_by_column: List[str]     # "table.col" ids for cascade delete

    # Qdrant fetch results (set by col_schema_fetch inside sub-path B)
    existing_column_point_ids: Dict[str, str]  # "table.col" → hex point_id
    existing_join_pair_ids: Any                # Set[str]

    # Doc handling
    sop_doc_hashes: Optional[Dict[str, str]]   # {filename: md5} — full set of incoming docs (fresh run)
    new_sop_hashes: Optional[Dict[str, str]]   # {filename: md5} — subset that are new/changed (incremental)
    sop_original: str                          # unfiltered SOP for doc_context_extractor

    # doc_update graph rebuild flag (set by doc_relationships_node)
    needs_graph_rebuild: bool

    # Agent record counts — persisted to kb_pipeline_state after every run.
    # Carried in state so _kb_persist_final can read them; must be in the schema
    # or LangGraph drops the key during node transitions.
    record_counts: Optional[Dict[str, int]]

    # Per-document SOP entries for isolated agent processing.
    # Each entry: {hash: md5_hex, name: filename, content: doc_text}
    # Populated by run_pipeline() from sop_doc_hashes + sop.
    # When set, wrappers loop over docs and stamp records with _source_doc_hash.
    sop_docs: Optional[List[Dict[str, Any]]]

    # Segment B1 rerun caches (schema fingerprint + SOP hash keyed)
    schema_fingerprint: Optional[str]
    kb_pipeline_cache_enabled: bool

    # Document→record tracking map. Built in _kb_persist_final from stored_pairs.
    # Persisted to kb_pipeline_state.doc_record_map after each run.
    # Shape: {doc_hash: {document_name, agent3: [{point_id, join_id, ...}], agent4: [...], ...}}
    doc_record_map: Optional[Dict[str, Any]]


# ---------------------------------------------------------------------------
# Trigger key map
# ---------------------------------------------------------------------------

MAX_RETRIES = 3
RETRY_DELAY = 2

_TRIGGER_KEY_MAP = {
    "constraints":    "run_agent4_constraints",
    "metrics":        "run_agent5_metrics",
    "derived_logic":  "run_agent6_derived_logic",
    "business_rules": "run_agent7_business_rules",
    # Agents 8 and 9 are always-run — not in this map; use _wrap_always_agent.
}


def _should_trigger_agent(state: PipelineState, agent_key: str) -> bool:
    capmap = state.get("capabilitymap", {})
    triggers = capmap.get("trigger_decisions", {})
    decision_key = _TRIGGER_KEY_MAP.get(agent_key, agent_key)
    return triggers.get(decision_key, False)


# ---------------------------------------------------------------------------
# Node wrappers
# ---------------------------------------------------------------------------

def _timed_node(node_func, node_name: str):
    """Wrap any pipeline node to record wall-clock time into _agent_timings.

    Works for both sequential and parallel nodes.
    _agent_timings is Annotated with _merge_timings so parallel agents
    can each contribute their timing without conflict.
    """
    import asyncio as _asyncio

    async def _invoke_callback(callback, event: Dict[str, Any]) -> None:
        """Invoke callback safely, supporting both sync and async callables."""
        import inspect
        try:
            result = callback(event)
            if _asyncio.iscoroutine(result) or inspect.isawaitable(result):
                await result
        except Exception as cb_exc:
            logger.warning("Progress callback raised: %s", cb_exc)

    async def wrapped(state: PipelineState) -> Dict[str, Any]:
        callback = state.get("_progress_callback")
        if callback:
            await _invoke_callback(callback, {"event": "agent_start", "agent": node_name})
        t0 = time.time()
        result = await node_func(state)
        elapsed = round(time.time() - t0, 3)
        logger.info("Node %s completed in %.3fs", node_name, elapsed)
        if callback:
            complete_evt: Dict[str, Any] = {"event": "agent_complete", "agent": node_name, "elapsed": elapsed}
            if node_name == "agent0" and isinstance(result, dict):
                cm = result.get("capabilitymap")
                print(f"[TIMED_NODE agent0] capabilitymap found={bool(cm)}", flush=True)
                if cm:
                    complete_evt["capabilitymap"] = cm
            await _invoke_callback(callback, complete_evt)

        if isinstance(result, dict):
            # Merge timing into existing timings in result (if any)
            existing = result.get("_agent_timings") or {}
            result["_agent_timings"] = {**existing, node_name: elapsed}

        return result
    return wrapped


async def _call_agent(agent_func, state: Any) -> Any:
    """Call an agent function whether it is sync or async."""
    if inspect.iscoroutinefunction(agent_func):
        return await agent_func(state)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, agent_func, state)
    if inspect.isawaitable(result):
        return await result
    return result


def _wrap_sequential_agent(
    agent_func,
    agent_name: str,
    own_accumulator_keys: Tuple[str, ...] = (),
):
    """Wrap a sequential agent (0-3, 10-12).

    Returns the agent's state update with sibling ``operator.add`` lists stripped
    so post-fan-in nodes (especially agent10) cannot double parallel outputs.
    ``own_accumulator_keys`` is the list field this node is allowed to append
    (``kpis`` for agent10; empty for everyone else).
    """
    async def wrapped(state: PipelineState) -> PipelineState:
        try:
            if agent_name == "Agent10":
                from knowledge_base.governance.pipeline_cache_service import read_agent_output_cache
                cached_kpis = await read_agent_output_cache(state, "kpis")
                if cached_kpis is not None:
                    logger.info("[Agent10] CACHE HIT — %d KPI records", len(cached_kpis))
                    return _without_foreign_accumulators({**state, "kpis": cached_kpis}, own_accumulator_keys)

            result = await _call_agent(agent_func, state)
            if not isinstance(result, dict):
                logger.error("Agent %s returned non-dict: %s", agent_name, type(result))
                return _without_foreign_accumulators(dict(state), own_accumulator_keys)

            if agent_name == "Agent10":
                from knowledge_base.governance.pipeline_cache_service import write_agent_output_cache
                kpis = result.get("kpis", []) if isinstance(result, dict) else []
                if isinstance(kpis, list) and kpis:
                    await write_agent_output_cache(state, "kpis", kpis)

            return _without_foreign_accumulators(result, own_accumulator_keys)
        except Exception as exc:
            logger.exception("%s raised an unhandled exception: %s", agent_name, exc)
            raise
    return wrapped


def _parse_sop_docs(sop: str, hashes: Dict[str, str]) -> List[Dict[str, Any]]:
    """Parse concatenated SOP into per-document entries using '--- fname ---' markers.

    The SOP format written by kb_creator.py is:
        --- filename.pdf ---
        content of that document...

        --- next_file.pdf ---
        ...

    Returns [{hash, name, content}, ...] for every filename present in hashes.
    Returns [] when no markers are found (old single-doc SOP or empty inputs).
    """
    if not hashes or not sop:
        return []

    docs = []
    for fname, hash_val in hashes.items():
        marker = f"--- {fname} ---"
        start = sop.find(marker)
        if start == -1:
            continue
        content_start = start + len(marker)
        if content_start < len(sop) and sop[content_start] == "\n":
            content_start += 1

        # Find the beginning of the NEXT document (any document in hashes)
        next_pos = len(sop)
        for other_fname in hashes:
            if other_fname == fname:
                continue
            other_marker = f"--- {other_fname} ---"
            p = sop.find(other_marker, content_start)
            if p != -1 and p < next_pos:
                next_pos = p

        content = sop[content_start:next_pos].strip()
        if content:
            docs.append({"hash": hash_val, "name": fname, "content": content})

    return docs


def _wrap_triggered_agent(agent_func, agent_key: str, output_key: str, agent_name: str):
    """Wrap a parallel agent (4-9) with trigger check and retry logic.

    CRITICAL: Returns ONLY {output_key: [...]} — never the full state.
    _agent_timings is added by the outer _timed_node wrapper.
    This prevents LangGraph's INVALID_CONCURRENT_GRAPH_UPDATE error.
    """
    async def wrapped(state: PipelineState) -> Dict[str, Any]:
        import logging as _logging
        company_code = state.get("company_code", "unknown")
        kb_log = _logging.getLogger(f"kb_run.{company_code}")

        sop_len = len((state.get("sop") or "").strip())
        triggered = _should_trigger_agent(state, agent_key)

        kb_log.info(
            "[%s] ENTER — triggered=%s  sop_len=%d  (sop empty=%s)",
            agent_name, triggered, sop_len, sop_len == 0,
        )

        if not triggered:
            kb_log.info("[%s] SKIP — not triggered by agent0 (capabilitymap said no)", agent_name)
            logger.debug("Agent %s not triggered, skipping", agent_name)
            return {output_key: []}

        from knowledge_base.governance.pipeline_cache_service import (
            read_agent_output_cache,
            write_agent_output_cache,
        )
        cached_records = await read_agent_output_cache(state, output_key)
        if cached_records is not None:
            kb_log.info("[%s] CACHE HIT — %d records", agent_name, len(cached_records))
            return {output_key: cached_records}

        if sop_len == 0:
            # Schema-only / DDL-only path may still invent records. Empty SOP is
            # not a hard failure — never ERROR-retry on zero results in that case.
            kb_log.info(
                "[%s] SOP empty at entry — running schema-only/DDL path (single attempt, no empty-result retry)",
                agent_name,
            )

        # ── Per-document processing (when sop_docs is available) ──────────────
        # Build sop_docs from state if not already present. Uses sop_original
        # (unfiltered) for doc_update mode and sop for fresh/ddl_update.
        sop_docs = state.get("sop_docs") or []
        if not sop_docs:
            _hashes = state.get("new_sop_hashes") or state.get("sop_doc_hashes") or {}
            _sop_src = state.get("sop_original") or state.get("sop") or ""
            if _hashes and _sop_src:
                sop_docs = _parse_sop_docs(_sop_src, _hashes)

        if sop_docs:
            kb_log.info("[%s] per-doc mode: %d document(s)", agent_name, len(sop_docs))
            all_records: List[Dict[str, Any]] = []
            for doc in sop_docs:
                doc_state = {**state, "sop": doc["content"]}
                for attempt in range(1, MAX_RETRIES + 1):
                    try:
                        result = await _call_agent(agent_func, doc_state)
                        doc_records = result.get(output_key, []) if isinstance(result, dict) else []
                        for r in doc_records:
                            r["_source_doc_hash"] = doc["hash"]
                        all_records.extend(doc_records)
                        kb_log.info(
                            "[%s] doc=%s produced %d records (attempt %d)",
                            agent_name, doc["name"], len(doc_records), attempt,
                        )
                        break
                    except Exception as e:
                        if attempt < MAX_RETRIES:
                            kb_log.warning("[%s] doc=%s error attempt %d: %s, retrying", agent_name, doc["name"], attempt, e)
                            await asyncio.sleep(RETRY_DELAY)
                        else:
                            kb_log.error("[%s] doc=%s FAILED after %d attempts: %s", agent_name, doc["name"], MAX_RETRIES, e)
            if all_records:
                await write_agent_output_cache(state, output_key, all_records)
            return {output_key: all_records}

        # ── Fallback: full-SOP or schema-only (no _source_doc_hash) ───────────
        # Empty SOP: one attempt only — zero records is a valid schema-only miss.
        max_attempts = 1 if sop_len == 0 else MAX_RETRIES
        for attempt in range(1, max_attempts + 1):
            logger.info("%s attempt %d/%d", agent_name, attempt, max_attempts)
            try:
                result = await _call_agent(agent_func, state)
                records = result.get(output_key, []) if isinstance(result, dict) else []
                if records:
                    kb_log.info("[%s] produced %d records", agent_name, len(records))
                    logger.info("%s produced %d records", agent_name, len(records))
                    await write_agent_output_cache(state, output_key, records)
                    # Return ONLY the output key — nothing else
                    return {output_key: records}
                if sop_len == 0:
                    kb_log.info(
                        "[%s] schema-only path produced 0 records — skipping without retry/ERROR",
                        agent_name,
                    )
                    logger.info("%s produced 0 records with empty SOP (ok)", agent_name)
                    return {output_key: []}
                kb_log.warning(
                    "[%s] attempt %d/%d produced 0 records  (sop_len=%d)",
                    agent_name, attempt, max_attempts, sop_len,
                )
                if attempt < max_attempts:
                    logger.warning("%s produced 0 records, retrying in %ds", agent_name, RETRY_DELAY)
                    await asyncio.sleep(RETRY_DELAY)
                else:
                    kb_log.error(
                        "[%s] EXHAUSTED %d attempts — final result is 0 records  sop_len=%d",
                        agent_name, max_attempts, sop_len,
                    )
                    logger.error("%s failed after %d attempts", agent_name, max_attempts)
            except Exception as e:
                if attempt < max_attempts:
                    kb_log.warning("[%s] error on attempt %d: %s, retrying", agent_name, attempt, e)
                    logger.warning("%s error on attempt %d: %s, retrying", agent_name, attempt, e)
                    await asyncio.sleep(RETRY_DELAY)
                else:
                    kb_log.error("[%s] FAILED with exception after %d attempts: %s", agent_name, max_attempts, e)
                    logger.error("%s failed with exception: %s", agent_name, e)

        return {output_key: []}
    return wrapped


def _wrap_always_agent(agent_func, output_key: str, agent_name: str):
    """Wrap an always-run parallel agent (8, 9) — no trigger check, no retry.

    Agents 8 and 9 run regardless of SOP. They internally branch between
    SOP-chunk mode and DDL-only mode. Retrying on empty results is wrong
    for deterministic/DDL-only paths — a single attempt is correct.
    CRITICAL: Returns ONLY {output_key: [...]} — never the full state.
    _agent_timings is added by the outer _timed_node wrapper.
    """
    async def wrapped(state: PipelineState) -> Dict[str, Any]:
        from knowledge_base.governance.pipeline_cache_service import (
            read_agent_output_cache,
            write_agent_output_cache,
        )
        cached_records = await read_agent_output_cache(state, output_key)
        if cached_records is not None:
            logger.info("%s CACHE HIT — %d records", agent_name, len(cached_records))
            return {output_key: cached_records}

        # ── Per-document processing (when sop_docs is available) ──────────────
        sop_docs = state.get("sop_docs") or []
        if not sop_docs:
            _hashes = state.get("new_sop_hashes") or state.get("sop_doc_hashes") or {}
            _sop_src = state.get("sop_original") or state.get("sop") or ""
            if _hashes and _sop_src:
                sop_docs = _parse_sop_docs(_sop_src, _hashes)

        if sop_docs:
            import logging as _logging
            kb_log = _logging.getLogger(f"kb_run.{state.get('company_code', 'unknown')}")
            kb_log.info("[%s] per-doc mode: %d document(s)", agent_name, len(sop_docs))
            all_records: List[Dict[str, Any]] = []
            for doc in sop_docs:
                doc_state = {**state, "sop": doc["content"]}
                try:
                    result = await _call_agent(agent_func, doc_state)
                    doc_records = result.get(output_key, []) if isinstance(result, dict) else []
                    for r in doc_records:
                        r["_source_doc_hash"] = doc["hash"]
                    all_records.extend(doc_records)
                    kb_log.info("[%s] doc=%s produced %d records", agent_name, doc["name"], len(doc_records))
                except Exception as e:
                    kb_log.error("[%s] doc=%s failed: %s", agent_name, doc["name"], e)
            if all_records:
                await write_agent_output_cache(state, output_key, all_records)
            return {output_key: all_records}

        # ── Fallback: existing full-SOP behaviour (no _source_doc_hash) ───────
        try:
            result = await _call_agent(agent_func, state)
            records = result.get(output_key, []) if isinstance(result, dict) else []
            logger.info("%s produced %d records", agent_name, len(records))
            if records:
                await write_agent_output_cache(state, output_key, records)
            return {output_key: records}
        except Exception as e:
            logger.error("%s failed: %s", agent_name, e)
            return {output_key: []}
    return wrapped


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _route_after_agent0(state: PipelineState) -> str:
    if state.get("halt"):
        logger.warning("Pipeline halted by Agent 0: %s", state.get("error"))
        return "halt"
    return "continue"


# ---------------------------------------------------------------------------
# Parallel fan-out: dispatch agents 4-9 via Send API
# ---------------------------------------------------------------------------

def _dispatch_semantic_agents(state: PipelineState) -> List[Send]:
    """Fan-out: send state to each of agents 4-9 in parallel."""
    return [
        Send("agent4", state),
        Send("agent5", state),
        Send("agent6", state),
        Send("agent7", state),
        Send("agent8", state),
        Send("agent9", state),
    ]


# ---------------------------------------------------------------------------
# Persistence nodes
# ---------------------------------------------------------------------------

async def _table_recommendations_node(state: PipelineState) -> PipelineState:
    """Generate and store enriched table recommendations based on schema analysis.
    
    This node runs after the temp graph is built but before parallel agents 4-9.
    It uses the recommend_tables service to generate AI-based recommendations
    and enriches them with agent annotations (tables, columns, relationships).
    """
    # Only run if user and connection are provided
    if not state.get("user") or not state.get("connection"):
        logger.warning(
            "Table recommendations: skipped — user=%s connection=%s. "
            "Governed B1 must load ORM User + Connection into pipeline state "
            "(user_id/connection_id alone are not enough).",
            bool(state.get("user")), bool(state.get("connection")),
        )
        print("[TABLE_RECOMMENDER_NODE] Skipped: no user or connection in state", flush=True)
        state["table_recommendations"] = []
        state["table_recommendations_debug"] = ["Skipped: no user or connection provided"]
        return state

    user = state.get("user")
    connection = state.get("connection")
    company_code = state.get("company_code")
    db = state.get("db")
    connection_id = state.get("connection_id")

    try:
        print(f"\n[TABLE_RECOMMENDER_NODE] ========== STARTING TABLE RECOMMENDATIONS ==========")
        print(f"[TABLE_RECOMMENDER_NODE] User ID: {user.id}")
        print(f"[TABLE_RECOMMENDER_NODE] Connection ID: {connection.id} (from state: {connection_id})")
        print(f"[TABLE_RECOMMENDER_NODE] Company Code: {company_code}")

        logger.info(f"Table recommendations: generating for user {user.id}, connection {connection.id}")

        table_annotations = state.get("table_annotations", [])
        column_annotations = state.get("column_annotations", [])
        relationship_annotations = state.get("relationship_annotations", [])

        print(f"[TABLE_RECOMMENDER_NODE] Agent Annotations Available:")
        print(f"  - Table annotations: {len(table_annotations)}")
        print(f"  - Column annotations: {len(column_annotations)}")
        print(f"  - Relationship annotations: {len(relationship_annotations)}")

        from services.table_recommendation_service import refresh_connection_table_preferences

        # Use caller-supplied session if present; otherwise open a short-lived one
        # so this node never holds a connection for the entire pipeline duration.
        async def _run_with_db(_db):
            recs, debug_logs = await recommend_tables(
                db=_db,
                user=user,
                connection=connection,
                company_code=company_code,
                enrich_with_annotations=True,
                table_annotations=table_annotations,
                column_annotations=column_annotations,
                relationship_annotations=relationship_annotations,
            )
            saved_recs, save_logs = await refresh_connection_table_preferences(
                db=_db,
                user=user,
                connection=connection,
                company_code=company_code,
                recommendations=recs,
            )
            return recs, debug_logs + save_logs

        if db:
            recommendations, all_logs = await _run_with_db(db)
        else:
            async with _db_manager.SessionLocal() as _own_db:
                recommendations, all_logs = await _run_with_db(_own_db)

        state["table_recommendations"] = recommendations
        state["table_recommendations_debug"] = all_logs

        print(f"\n[TABLE_RECOMMENDER_NODE] ========== RECOMMENDATIONS GENERATED ==========")
        print(f"[TABLE_RECOMMENDER_NODE] Total recommendations: {len(recommendations)}")
        print(f"[TABLE_RECOMMENDER_NODE] Recommended tables: {len([r for r in recommendations if r.get('is_recommended')])}")
        print(f"[TABLE_RECOMMENDER_NODE] ========== DATABASE SAVE COMPLETE ==========")

        logger.info(f"Table recommendations: generated {len(recommendations)} enriched recommendations")
    except Exception as e:
        print(f"[TABLE_RECOMMENDER_NODE] ERROR: {e}")
        logger.error(f"Table recommendations failed: {e}", exc_info=True)
        state["table_recommendations"] = []
        state["table_recommendations_debug"] = [f"Error: {str(e)}"]

    return state


async def _graph_persist_final(state: PipelineState) -> PipelineState:
    state = await build_final_graph(state)
    return state


async def _patch_joins_json_for_new_relationships(
    connection_id: int,
    relationship_annotations: list,
    db,
) -> None:
    """Append new join entries to joins_json in connection_table_preferences for affected tables.

    Builds the same join_info dict format as _enrich_recommendations_with_annotations so the
    data is consistent with what a full recommend_tables run would have written.
    Only appends entries whose join_id is not already present — never overwrites existing joins.
    """
    import hashlib as _hashlib
    import json as _json
    from models import ConnectionTablePreference
    from sqlalchemy import select

    if not relationship_annotations or not connection_id or not db:
        return

    join_map: dict = {}
    for rel in relationship_annotations:
        structured = rel.get("structureddata", {})
        left_table  = structured.get("left_table", "")
        right_table = structured.get("right_table", "")
        left_col    = structured.get("left_column", "")
        right_col   = structured.get("right_column", "")
        if not (left_table and right_table):
            continue
        ann = structured.get("annotations", {})
        join_id = rel.get("inputhash") or _hashlib.md5(
            f"{left_table}:{left_col}:{right_table}:{right_col}".encode()
        ).hexdigest()
        join_info = {
            "join_id":      join_id,
            "left_table":   left_table,
            "right_table":  right_table,
            "left_column":  left_col,
            "right_column": right_col,
            "join_sql": (
                structured.get("joinsql")
                or f"LEFT JOIN {right_table} ON {left_table}.{left_col} = {right_table}.{right_col}"
            ),
            "join_type":    structured.get("jointype", "INNER"),
            "edge_type":    structured.get("edgetype", ""),
            "join_desc":    (ann.get("confidence_reason") if isinstance(ann, dict) else "") or f"Join to {right_table}",
            "target_table": right_table,
            "source":       rel.get("sourceagent", "agent3"),
        }
        for tbl in (left_table.lower(), right_table.lower()):
            join_map.setdefault(tbl, []).append(join_info)

    if not join_map:
        return

    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name.in_(list(join_map.keys())),
        )
    )
    prefs = result.scalars().all()
    if not prefs:
        return

    for pref in prefs:
        new_joins = join_map.get(pref.table_name.lower(), [])
        if not new_joins:
            continue
        try:
            existing = _json.loads(pref.joins_json or "[]")
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
        existing_ids = {j.get("join_id") for j in existing if j.get("join_id")}
        for jj in new_joins:
            if jj.get("join_id") not in existing_ids:
                existing.append(jj)
                existing_ids.add(jj["join_id"])
        pref.joins_json = _json.dumps(existing)

    await db.commit()
    logger.info(
        "_patch_joins_json: updated joins_json for %d connection_table_preferences rows",
        len(prefs),
    )


async def _patch_columns_json_for_changed_tables(
    connection_id: int,
    column_annotations: list,
    deleted_columns: dict,
    db,
) -> None:
    """Sync columns_json in connection_table_preferences for existing tables whose columns changed.

    column_annotations   — new column KB records (from sub-path B or A); adds these entries.
    deleted_columns      — {table_name: [col_name, ...]}; removes these entries.
    Both additions and removals are deduped/idempotent.
    """
    import json as _json
    from models import ConnectionTablePreference
    from sqlalchemy import select

    if not (column_annotations or deleted_columns) or not connection_id or not db:
        return

    # Build {table_lower: {col_name: {datatype, description}}} from new column annotations
    add_map: dict = {}
    for col in (column_annotations or []):
        structured = col.get("structureddata", {})
        table  = structured.get("table", "")
        column = structured.get("column", "")
        if not (table and column):
            continue
        add_map.setdefault(table.lower(), {})[column] = {
            "datatype":    structured.get("datatype", ""),
            "description": col.get("embeddingtext", "") or structured.get("datatype", ""),
        }

    # Build {table_lower: set(col_name)} for deletions
    del_map: dict = {
        t.lower(): set(cols)
        for t, cols in (deleted_columns or {}).items()
        if cols
    }

    affected_tables = set(add_map.keys()) | set(del_map.keys())
    if not affected_tables:
        return

    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name.in_(list(affected_tables)),
        )
    )
    prefs = result.scalars().all()
    if not prefs:
        return

    for pref in prefs:
        tbl = pref.table_name.lower()
        try:
            existing = _json.loads(pref.columns_json or "{}")
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            existing = {}

        # Remove deleted columns first
        for col_name in del_map.get(tbl, set()):
            existing.pop(col_name, None)

        # Add/update new columns (overwrite if already present — annotation is fresher)
        for col_name, col_info in add_map.get(tbl, {}).items():
            existing[col_name] = col_info

        pref.columns_json = _json.dumps(existing)

    await db.commit()
    logger.info(
        "_patch_columns_json: updated columns_json for %d connection_table_preferences rows",
        len(prefs),
    )


async def _patch_joins_json_remove_deleted_tables(
    connection_id: int,
    deleted_table_names: list,
    db,
) -> None:
    """Remove stale join entries from all connection_table_preferences rows that reference a deleted table.

    When Table B is deleted, Table A's joins_json may still contain a join pointing to B.
    This function scrubs those dead references across ALL preference rows for the connection.
    """
    import json as _json
    from models import ConnectionTablePreference
    from sqlalchemy import select

    if not deleted_table_names or not connection_id or not db:
        return

    deleted_lower = {t.lower() for t in deleted_table_names}

    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.connection_id == connection_id,
        )
    )
    prefs = result.scalars().all()
    updated = 0
    for pref in prefs:
        try:
            joins = _json.loads(pref.joins_json or "[]")
            if not isinstance(joins, list):
                continue
        except Exception:
            continue

        cleaned = [
            j for j in joins
            if j.get("left_table", "").lower()   not in deleted_lower
            and j.get("right_table", "").lower()  not in deleted_lower
            and j.get("target_table", "").lower() not in deleted_lower
        ]
        if len(cleaned) != len(joins):
            pref.joins_json = _json.dumps(cleaned)
            updated += 1

    if updated:
        await db.commit()
        logger.info(
            "_patch_joins_json_remove_deleted_tables: cleaned stale join refs from %d preference rows "
            "(deleted tables: %s)",
            updated, deleted_table_names,
        )


async def _patch_joins_json_remove_deleted_columns(
    connection_id: int,
    deleted_columns: dict,
    db,
) -> None:
    """Remove join entries that reference a deleted column from all connection_table_preferences rows.

    A join is invalid if either its left_table.left_column or right_table.right_column was dropped.
    Scans all rows for the connection so partner tables are cleaned up too.
    deleted_columns: {table_name: [col_name, ...]}
    """
    import json as _json
    from models import ConnectionTablePreference
    from sqlalchemy import select

    if not deleted_columns or not connection_id or not db:
        return

    deleted_pairs: set = set()
    for table, cols in deleted_columns.items():
        for col in cols:
            deleted_pairs.add((table.lower(), col.lower()))

    if not deleted_pairs:
        return

    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.connection_id == connection_id,
        )
    )
    prefs = result.scalars().all()
    updated = 0
    for pref in prefs:
        try:
            joins = _json.loads(pref.joins_json or "[]")
            if not isinstance(joins, list):
                continue
        except Exception:
            continue

        cleaned = [
            j for j in joins
            if (j.get("left_table",  "").lower(), j.get("left_column",  "").lower()) not in deleted_pairs
            and (j.get("right_table", "").lower(), j.get("right_column", "").lower()) not in deleted_pairs
        ]
        if len(cleaned) != len(joins):
            pref.joins_json = _json.dumps(cleaned)
            updated += 1

    if updated:
        await db.commit()
        logger.info(
            "_patch_joins_json_remove_deleted_columns: removed stale join entries from %d preference rows",
            updated,
        )


def _artifact_remove_deleted(
    records: list,
    deleted_table_names: list,
    deleted_columns: dict,
) -> list:
    """Return a copy of records with all entries for deleted tables/columns removed.

    Handles every KB record type by checking the relevant structureddata fields.
    Join records are removed if either endpoint table or column was deleted.
    """
    deleted_lower = {t.lower() for t in (deleted_table_names or [])}
    deleted_col_pairs: set = set()
    for tbl, cols in (deleted_columns or {}).items():
        for col in cols:
            deleted_col_pairs.add((tbl.lower(), col.lower()))

    surviving = []
    for rec in records:
        sd       = rec.get("structureddata", {}) or {}
        rec_type = rec.get("type", "")

        if rec_type == "join":
            left  = sd.get("left_table",   "").lower()
            right = sd.get("right_table",  "").lower()
            lc    = sd.get("left_column",  "").lower()
            rc    = sd.get("right_column", "").lower()
            if left in deleted_lower or right in deleted_lower:
                continue
            if deleted_col_pairs and (
                (left, lc) in deleted_col_pairs or (right, rc) in deleted_col_pairs
            ):
                continue

        elif rec_type == "column":
            tbl = sd.get("table", "").lower()
            col = sd.get("column", "").lower()
            if tbl in deleted_lower:
                continue
            if deleted_col_pairs and (tbl, col) in deleted_col_pairs:
                continue

        else:
            tbl = (sd.get("tablename") or sd.get("table") or "").lower()
            if tbl and tbl in deleted_lower:
                continue
            col = (sd.get("column") or "").lower()
            if deleted_col_pairs and tbl and col and (tbl, col) in deleted_col_pairs:
                continue

        surviving.append(rec)

    return surviving


def _artifact_merge_new(existing: list, new_records: list) -> list:
    """Merge new_records into existing, deduped by inputhash. New record wins on collision."""
    if not new_records:
        return existing
    new_hashes = {r.get("inputhash") for r in new_records if r.get("inputhash")}
    base = [r for r in existing if r.get("inputhash") not in new_hashes]
    return base + new_records


def _check_point_id_collisions(records, company_code, connection_id, kb_log):
    """Log per-type hash collision stats using _stable_point_id. Called from _kb_persist_final."""
    from knowledge_base.storage.qdrant_kb_store import _stable_point_id

    # Build: point_id → list of (record_type, record_id, hash_key)
    id_map = {}
    for r in records:
        pid = _stable_point_id(company_code, connection_id, r)
        id_map.setdefault(pid, []).append((r.get("type", "?"), r.get("id", "?"), pid))

    total    = len(records)
    unique   = len(id_map)
    lost     = total - unique
    kb_log.info("[HASH_CHECK] total=%d  unique_point_ids=%d  collisions=%d", total, unique, lost)

    # Per-type: total count vs unique point IDs
    type_total  = {}
    type_unique = {}
    for r in records:
        t = r.get("type", "?")
        type_total[t] = type_total.get(t, 0) + 1
    for entries in id_map.values():
        t = entries[0][0]
        type_unique[t] = type_unique.get(t, 0) + 1
    kb_log.info("[HASH_CHECK] per-type breakdown:")
    for t in sorted(type_total):
        tot = type_total[t]
        unq = type_unique.get(t, 0)
        kb_log.info("[HASH_CHECK]   %-20s  total=%d  unique=%d  lost=%d", t, tot, unq, tot - unq)

    # Log each collision group (capped at 20)
    colliding = {pid: entries for pid, entries in id_map.items() if len(entries) > 1}
    if colliding:
        kb_log.warning("[HASH_CHECK] %d point_ids shared by multiple records:", len(colliding))
        for pid, entries in list(colliding.items())[:20]:
            for i, (rtype, rid, hkey) in enumerate(entries):
                prefix = "FIRST   " if i == 0 else "DUPE    "
                kb_log.warning("[HASH_CHECK]   %s  point_id=%s  type=%-16s  id=%s  hash_key=%s",
                               prefix, pid, rtype, rid, hkey[:120])
        if len(colliding) > 20:
            kb_log.warning("[HASH_CHECK]   ... and %d more collision groups", len(colliding) - 20)
    else:
        kb_log.info("[HASH_CHECK] No collisions — all records produce unique point IDs.")


async def _value_sampling_node(state: PipelineState) -> PipelineState:
    """Build the optional tenant/connection-scoped row-value grounding index."""
    from config.settings import ENABLE_VALUE_GROUNDING

    if not ENABLE_VALUE_GROUNDING:
        state["value_sampling_result"] = {"skipped": True, "reason": "feature_disabled"}
        return state

    connection_id = state.get("connection_id")
    company_code = state.get("company_code")
    columns = state.get("columns") or []
    mode = state.get("pipeline_mode", "fresh")
    affected_tables = set(state.get("affected_tables") or [])
    if mode == "ddl_update" and affected_tables:
        scoped_columns = []
        for column in columns:
            data = column.get("structureddata") if isinstance(column, dict) else {}
            data = data if isinstance(data, dict) else column
            if (data.get("table") or data.get("table_name")) in affected_tables:
                scoped_columns.append(column)
        columns = scoped_columns
    if not connection_id or not company_code or not columns:
        state["value_sampling_result"] = {
            "skipped": True,
            "reason": "missing_connection_company_or_columns",
        }
        return state

    try:
        from nlsql.agent_core.tools import get_langchain_db
        from core.maven_db_guard import (
            MAVEN_DB_OFF_HOURS_ERROR_CODE,
            MavenDBAccessRestrictedError,
        )

        langchain_db = get_langchain_db(int(connection_id))
        if langchain_db is None:
            connection = state.get("connection")
            if connection is None:
                from models import Connection
                from sqlalchemy import select

                db = state.get("db")
                if db is not None:
                    connection = (
                        await db.execute(
                            select(Connection).where(Connection.id == int(connection_id))
                        )
                    ).scalar_one_or_none()
            if connection is None:
                state["value_sampling_result"] = {
                    "skipped": True,
                    "reason": "connection_not_available",
                }
                return state

            from services.agent_connection_utils import ensure_connection_pool_and_langchain_db

            langchain_db, pool_error = await ensure_connection_pool_and_langchain_db(
                connection,
                db=state.get("db"),
                user=state.get("user"),
            )
            if langchain_db is None:
                state["value_sampling_result"] = {
                    "skipped": True,
                    "reason": f"connection_pool_failed: {pool_error}",
                }
                return state

        from knowledge_base.agents.agent_value_sampler import sample_and_store_values

        result = await sample_and_store_values(
            langchain_db,
            columns,
            str(company_code),
            str(connection_id),
            progress_callback=state.get("_progress_callback"),
            replace_connection=mode == "fresh",
            replace_tables=sorted(affected_tables) if mode == "ddl_update" else None,
        )
        state["value_sampling_result"] = result
    except MavenDBAccessRestrictedError:
        logger.info(
            "[VALUE_SAMPLING] Maven DB access restricted connection_id=%s error_code=%s",
            connection_id,
            MAVEN_DB_OFF_HOURS_ERROR_CODE,
        )
        state["value_sampling_result"] = {
            "skipped": True,
            "reason": "restricted",
            "error_code": MAVEN_DB_OFF_HOURS_ERROR_CODE,
        }
    except Exception as exc:
        logger.exception("[VALUE_SAMPLING] Non-fatal sampling failure")
        state["value_sampling_result"] = {"skipped": True, "reason": str(exc)}

    return state


async def _kb_persist_final(state: PipelineState) -> PipelineState:
    import logging as _logging
    from knowledge_base.storage.qdrant_kb_store import (
        store_kb_records,
        delete_records_by_table_filter,
        delete_records_by_column_filter,
        patch_table_record_columns,
        fetch_all_inputhashes,
    )

    mode         = state.get("pipeline_mode", "fresh")
    company_code = state.get("company_code", "")
    connection_id = state.get("connection_id")
    kb_log = _logging.getLogger(f"kb_run.{company_code}")

    kb_log.info(
        "[KB_PERSIST_FINAL] ENTER — mode=%s  table_ann=%d  col_ann=%d  rel_ann=%d  "
        "constraints=%d  metrics=%d  derived=%d  rules=%d  mappings=%d  flows=%d  kpis=%d",
        mode,
        len(state.get("table_annotations", [])),
        len(state.get("column_annotations", [])),
        len(state.get("relationship_annotations", [])),
        len(state.get("constraints", [])),
        len(state.get("metrics", [])),
        len(state.get("derivedlogic", [])),
        len(state.get("businessrules", [])),
        len(state.get("rolemappings", [])),
        len(state.get("flows", [])),
        len(state.get("kpis", [])),
    )

    if mode == "fresh":
        # Fresh run: store the full knowledgebase produced by agent12
        records = state.get("knowledgebase", [])
        _fresh_stored_pairs: list = []
        if records:
            _check_point_id_collisions(records, company_code, connection_id, kb_log)
            _store_result = await store_kb_records(
                records=records,
                company_code=company_code,
                connection_id=connection_id,
                progress_callback=state.get("_progress_callback"),
                kb_run_logger=kb_log,
            )
            _fresh_stored_pairs = _store_result.get("stored_pairs", [])
        # Write initial snapshot after fresh run.
        # Opens its own session — the worker always passes db=None.
        from knowledge_base.orchestrator.snapshot_helpers import _write_snapshot_fresh
        parsed = state.get("tables", [])
        if parsed and company_code and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _snap_db:
                await _write_snapshot_fresh(
                    company_code, state["connection_id"], parsed, _snap_db
                )

        # Store per-file doc hashes so the next run skips files it already processed.
        # Must run after _write_snapshot_fresh so the row already exists.
        from knowledge_base.orchestrator.snapshot_helpers import _write_processed_docs_bulk
        _sop_doc_hashes = state.get("sop_doc_hashes") or {}
        if _sop_doc_hashes and company_code and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _snap_db:
                await _write_processed_docs_bulk(
                    company_code, state["connection_id"], _sop_doc_hashes, _snap_db
                )
            logger.info("kb_persist_final [fresh]: stored hashes for %d file(s): %s",
                        len(_sop_doc_hashes), list(_sop_doc_hashes.keys()))

        # Build and persist doc_record_map from stored pairs (tagged with _source_doc_hash)
        if _fresh_stored_pairs and company_code and state.get("connection_id"):
            import hashlib as _hashlib
            _drm: Dict[str, Any] = {}
            _fname_by_hash = {v: k for k, v in _sop_doc_hashes.items()}
            _tagged_count = sum(1 for _r, _ in _fresh_stored_pairs if _r.get("_source_doc_hash"))
            kb_log.info(
                "[KB_PERSIST_FINAL] [fresh] building doc_record_map — "
                "total_stored_pairs=%d  tagged_with_doc_hash=%d  untagged=%d",
                len(_fresh_stored_pairs), _tagged_count, len(_fresh_stored_pairs) - _tagged_count,
            )
            for _rec, _pid in _fresh_stored_pairs:
                _dh = _rec.get("_source_doc_hash")
                if not _dh:
                    continue
                if _dh not in _drm:
                    _drm[_dh] = {
                        "document_name": _fname_by_hash.get(_dh, ""),
                        "agent3":  [], "agent4":  [], "agent5":  [],
                        "agent6":  [], "agent7":  [], "agent8":  [],
                        "agent9":  [], "agent10": [],
                    }
                if _rec.get("type") == "join":
                    _sd = _rec.get("structureddata") or {}
                    _lt = _sd.get("left_table",  "")
                    _lc = _sd.get("left_column", "")
                    _rt = _sd.get("right_table",  "")
                    _rc = _sd.get("right_column", "")
                    _jid = _hashlib.md5(f"{_lt}:{_lc}:{_rt}:{_rc}".encode()).hexdigest()
                    _drm[_dh]["agent3"].append({
                        "point_id": _pid, "join_id": _jid,
                        "left_table": _lt, "left_column": _lc,
                        "right_table": _rt, "right_column": _rc,
                    })
                else:
                    _ak = _rec.get("sourceagent", "")
                    if _ak in _drm[_dh]:
                        _drm[_dh][_ak].append(_pid)
            # Second pass — attribute doc-sourced joins (origin="document") when there is exactly
            # one document in the run. Agent3 runs on the full state (not per-doc) so it cannot
            # stamp _source_doc_hash itself; recover attribution here via the origin field.
            if len(_sop_doc_hashes) == 1:
                _solo_hash = next(iter(_sop_doc_hashes.values()))
                _solo_name = next(iter(_sop_doc_hashes.keys()))
                _solo_join_count = 0
                for _rec, _pid in _fresh_stored_pairs:
                    if _rec.get("_source_doc_hash") or _rec.get("type") != "join":
                        continue
                    if (_rec.get("structureddata") or {}).get("origin") != "document":
                        continue
                    if _solo_hash not in _drm:
                        _drm[_solo_hash] = {
                            "document_name": _solo_name,
                            "agent3":  [], "agent4":  [], "agent5":  [],
                            "agent6":  [], "agent7":  [], "agent8":  [],
                            "agent9":  [], "agent10": [],
                        }
                    _sd2 = _rec.get("structureddata") or {}
                    _lt2 = _sd2.get("left_table",  "")
                    _lc2 = _sd2.get("left_column", "")
                    _rt2 = _sd2.get("right_table",  "")
                    _rc2 = _sd2.get("right_column", "")
                    _jid2 = _hashlib.md5(f"{_lt2}:{_lc2}:{_rt2}:{_rc2}".encode()).hexdigest()
                    _drm[_solo_hash]["agent3"].append({
                        "point_id": _pid, "join_id": _jid2,
                        "left_table": _lt2, "left_column": _lc2,
                        "right_table": _rt2, "right_column": _rc2,
                    })
                    _solo_join_count += 1
                if _solo_join_count:
                    kb_log.info(
                        "[KB_PERSIST_FINAL] [fresh] attributed %d untagged doc-origin join(s) "
                        "to doc='%s'  hash=%s",
                        _solo_join_count, _solo_name, _solo_hash,
                    )
            if _drm:
                for _dh_key, _dh_entry in _drm.items():
                    _doc_name = _dh_entry.get("document_name", "?")
                    _rec_counts = {k: len(v) for k, v in _dh_entry.items() if k != "document_name" and isinstance(v, list)}
                    _dh_entry["total_records"] = sum(_rec_counts.values())
                    kb_log.info(
                        "[KB_PERSIST_FINAL] [fresh] doc_record_map entry: doc='%s'  hash=%s  total_records=%d  records_per_agent=%s",
                        _doc_name, _dh_key, _dh_entry["total_records"], _rec_counts,
                    )
                from knowledge_base.orchestrator.snapshot_helpers import _write_doc_record_map
                async with _db_manager.SessionLocal() as _drm_db:
                    await _write_doc_record_map(
                        company_code, state["connection_id"], _drm, _drm_db
                    )
                kb_log.info(
                    "[KB_PERSIST_FINAL] [fresh] doc_record_map written — %d doc(s) tracked",
                    len(_drm),
                )

    elif mode == "ddl_update":
        kb_log.info("[KB_PERSIST_FINAL] ddl_update STEP 1 — deleting Qdrant records for deleted tables")
        # STEP 1 — Delete records for deleted tables (cascade all record types)
        by_table = state.get("records_to_delete_by_table", [])
        kb_log.info(
            "[KB_PERSIST_FINAL] STEP 1 — records_to_delete_by_table=%s (%d)",
            by_table, len(by_table),
        )
        if by_table:
            kb_log.info("[KB_PERSIST_FINAL] STEP 1 — calling delete_records_by_table_filter for %s", by_table)
            await delete_records_by_table_filter(company_code, connection_id, by_table)
            logger.info("kb_persist_final [ddl_update]: deleted records for tables %s", by_table)
            kb_log.info("[KB_PERSIST_FINAL] STEP 1 — delete_records_by_table_filter COMPLETE for %s", by_table)
        else:
            kb_log.info("[KB_PERSIST_FINAL] STEP 1 — SKIPPED (no tables to delete)")

        kb_log.info("[KB_PERSIST_FINAL] ddl_update STEP 2 — deleting Qdrant records for deleted columns")
        # STEP 2 — Delete records for deleted columns
        by_col = state.get("records_to_delete_by_column", [])
        kb_log.info(
            "[KB_PERSIST_FINAL] STEP 2 — records_to_delete_by_column=%s (%d)",
            by_col, len(by_col),
        )
        if by_col:
            kb_log.info("[KB_PERSIST_FINAL] STEP 2 — calling delete_records_by_column_filter for %s", by_col)
            await delete_records_by_column_filter(company_code, connection_id, by_col)
            logger.info("kb_persist_final [ddl_update]: deleted records for columns %s", by_col)
            kb_log.info("[KB_PERSIST_FINAL] STEP 2 — delete_records_by_column_filter COMPLETE for %s", by_col)
        else:
            kb_log.info("[KB_PERSIST_FINAL] STEP 2 — SKIPPED (no columns to delete)")

        # STEP 2a — Patch the columns list in existing Qdrant table records so they
        #            reflect the current schema (remove deleted cols, add new ones).
        #            Runs for both deleted AND new columns to keep table records fresh.
        del_cols_dict = state.get("deleted_columns", {})  # {TableName: [col, ...]}
        new_cols_for_tables: Dict[str, List[str]] = {}
        for rec in state.get("column_annotations", []):
            sd = rec.get("structureddata", {})
            tbl = sd.get("table", "")
            col = sd.get("column", "")
            if tbl and col:
                new_cols_for_tables.setdefault(tbl, []).append(col)
        if del_cols_dict or new_cols_for_tables:
            kb_log.info(
                "[KB_PERSIST_FINAL] STEP 2a — patching table record columns in Qdrant: "
                "del_cols=%s  new_cols=%s",
                list(del_cols_dict.keys()), list(new_cols_for_tables.keys()),
            )
            await patch_table_record_columns(
                company_code=company_code,
                connection_id=connection_id,
                deleted_columns=del_cols_dict,
                new_columns=new_cols_for_tables,
            )
            kb_log.info("[KB_PERSIST_FINAL] STEP 2a — patch_table_record_columns COMPLETE")
        else:
            kb_log.info("[KB_PERSIST_FINAL] STEP 2a — SKIPPED (no column additions or deletions)")

        # STEP 2b — Hard-delete removed tables from connection_table_preferences
        #           and scrub dead join references from all partner tables
        kb_log.info("[KB_PERSIST_FINAL] ddl_update STEP 2b — cleaning connection_table_preferences")
        if by_table and state.get("connection_id"):
            from models import ConnectionTablePreference
            from sqlalchemy import delete as _sa_delete
            kb_log.info("[KB_PERSIST_FINAL] STEP 2b — opening DB session")
            async with _db_manager.SessionLocal() as _db2b:
                kb_log.info(
                    "[KB_PERSIST_FINAL] STEP 2b — deleting %d rows from connection_table_preferences for tables=%s",
                    len(by_table), by_table,
                )
                await _db2b.execute(
                    _sa_delete(ConnectionTablePreference)
                    .where(
                        ConnectionTablePreference.connection_id == state["connection_id"],
                        ConnectionTablePreference.table_name.in_(by_table),
                    )
                )
                await _db2b.commit()
                logger.info(
                    "kb_persist_final [ddl_update]: deleted %d table rows from connection_table_preferences",
                    len(by_table),
                )
                kb_log.info(
                    "[KB_PERSIST_FINAL] STEP 2b — deleted %d connection_table_preferences rows. "
                    "Now patching joins_json to remove dead references...",
                    len(by_table),
                )
                await _patch_joins_json_remove_deleted_tables(
                    connection_id=state["connection_id"],
                    deleted_table_names=by_table,
                    db=_db2b,
                )
                kb_log.info(
                    "[KB_PERSIST_FINAL] STEP 2b — _patch_joins_json_remove_deleted_tables COMPLETE for tables=%s",
                    by_table,
                )
        else:
            kb_log.info(
                "[KB_PERSIST_FINAL] STEP 2b — SKIPPED (by_table=%s  connection_id=%s)",
                by_table, state.get("connection_id"),
            )

        # STEP 3 — Collect all new records, dedup by inputhash, insert
        new_records = (
            state.get("table_annotations",        []) +
            state.get("column_annotations",       []) +
            state.get("relationship_annotations", []) +
            state.get("constraints",    []) +
            state.get("metrics",        []) +
            state.get("derivedlogic",   []) +
            state.get("businessrules",  []) +
            state.get("rolemappings",   []) +
            state.get("flows",          []) +
            state.get("kpis",           [])
        )
        kb_log.info("[KB_PERSIST_FINAL] ddl_update STEP 3 — total new_records=%d (before dedup)", len(new_records))
        existing_hashes = await fetch_all_inputhashes(company_code, connection_id)
        kb_log.info("[KB_PERSIST_FINAL] existing Qdrant inputhashes count=%d", len(existing_hashes))
        to_insert = [r for r in new_records if r.get("inputhash") not in existing_hashes]
        kb_log.info("[KB_PERSIST_FINAL] to_insert=%d  duplicates_skipped=%d", len(to_insert), len(new_records) - len(to_insert))
        if to_insert:
            _check_point_id_collisions(to_insert, company_code, connection_id, kb_log)
            await store_kb_records(
                records=to_insert,
                company_code=company_code,
                connection_id=connection_id,
                progress_callback=state.get("_progress_callback"),
                kb_run_logger=kb_log,
            )
            kb_log.info("[KB_PERSIST_FINAL] Stored %d records to Qdrant", len(to_insert))
            logger.info(
                "kb_persist_final [ddl_update]: inserted %d records (%d duplicates skipped)",
                len(to_insert), len(new_records) - len(to_insert),
            )
        else:
            kb_log.info("[KB_PERSIST_FINAL] Nothing to insert — all %d records were duplicates or new_records=0", len(new_records))
            logger.info("kb_persist_final [ddl_update]: all %d records were duplicates", len(new_records))

        # STEP 3b — Rebuild artifact blob: existing − deleted + new
        # Ensures kb_pipeline_artifacts.kb_records stays in sync with Qdrant.
        # Always opens its own session — the production job passes db=None so we
        # cannot rely on state["db"] (same pattern as STEP 4 / STEP 5 below).
        if company_code and state.get("connection_id"):
            from knowledge_base.storage.artifact_store import load_kb_records_db
            async with _db_manager.SessionLocal() as _art_db:
                _existing_artifact = await load_kb_records_db(
                    _art_db, company_code, state.get("connection_id", 0)
                )
            _updated = _artifact_remove_deleted(
                _existing_artifact,
                deleted_table_names=by_table,
                deleted_columns=state.get("deleted_columns", {}),
            )
            _updated = _artifact_merge_new(_updated, to_insert)
            state["knowledgebase"] = _updated
            logger.info(
                "kb_persist_final [ddl_update]: artifact blob rebuilt — %d total records "
                "(%d removed, %d added)",
                len(_updated),
                len(_existing_artifact) - (len(_updated) - len(to_insert)),
                len(to_insert),
            )
            # Verify the graph (written by graph_persist_final before this step) no longer
            # contains the deleted tables. If it does, build_final_graph failed to filter them.
            _graph_tables = sorted((state.get("graph") or {}).get("tables", {}).keys())
            _still_present = [t for t in by_table if t in _graph_tables or t.lower() in [x.lower() for x in _graph_tables]]
            if _still_present:
                kb_log.error(
                    "[KB_PERSIST_FINAL] GRAPH STALE — deleted tables still in state['graph']: %s  "
                    "graph_tables=%s",
                    _still_present, _graph_tables,
                )
            else:
                kb_log.info(
                    "[KB_PERSIST_FINAL] GRAPH OK — deleted tables absent from state['graph']  "
                    "graph_tables=%s",
                    _graph_tables,
                )

        # STEP 4 — Update schema snapshot
        # Use state["parsed_tables"] (full DDL parse, set in run_smart_pipeline initial_state)
        # NOT state["tables"] — the incremental pipeline only runs agent1 on new/affected tables,
        # so state["tables"] is never populated with the full list in ddl_update mode.
        from knowledge_base.orchestrator.snapshot_helpers import _update_snapshot_ddl
        if company_code and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _snap_db:
                await _update_snapshot_ddl(
                    company_code=company_code,
                    connection_id=state["connection_id"],
                    snapshot=state.get("snapshot", {}),
                    new_table_names=state.get("new_table_names", []),
                    deleted_table_names=state.get("deleted_table_names", []),
                    new_columns=state.get("new_columns", {}),
                    deleted_columns=state.get("deleted_columns", {}),
                    parsed_tables=state.get("parsed_tables", []),
                    db=_snap_db,
                )

        # STEP 5 — Store hashes for new/changed SOP files
        from knowledge_base.orchestrator.snapshot_helpers import _write_processed_docs_bulk
        _new_sop_hashes = state.get("new_sop_hashes") or {}
        if _new_sop_hashes and company_code and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _snap_db:
                await _write_processed_docs_bulk(
                    company_code, state["connection_id"], _new_sop_hashes, _snap_db
                )

        # STEP 6 — Patch joins_json in connection_table_preferences for tables with new joins
        new_rel = state.get("relationship_annotations", [])
        if new_rel and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _joins_db:
                await _patch_joins_json_for_new_relationships(
                    connection_id=state["connection_id"],
                    relationship_annotations=new_rel,
                    db=_joins_db,
                )

        # STEP 7 — Sync columns_json for existing tables that gained or lost columns,
        #           and remove any joins that reference a dropped column
        col_anns = state.get("column_annotations", [])
        del_cols = state.get("deleted_columns", {})
        kb_log.info(
            "[KB_PERSIST_FINAL] STEP 7 — patching connection_table_preferences columns_json "
            "and joins_json for column changes: col_anns=%d  del_cols=%s",
            len(col_anns), list(del_cols.keys()) if del_cols else [],
        )
        if (col_anns or del_cols) and state.get("connection_id"):
            kb_log.info("[KB_PERSIST_FINAL] STEP 7 — opening DB session")
            async with _db_manager.SessionLocal() as _db7:
                kb_log.info(
                    "[KB_PERSIST_FINAL] STEP 7 — calling _patch_columns_json_for_changed_tables "
                    "(new_col_anns=%d  deleted_columns=%s)",
                    len(col_anns), del_cols,
                )
                await _patch_columns_json_for_changed_tables(
                    connection_id=state["connection_id"],
                    column_annotations=col_anns,
                    deleted_columns=del_cols,
                    db=_db7,
                )
                kb_log.info("[KB_PERSIST_FINAL] STEP 7 — _patch_columns_json_for_changed_tables COMPLETE")
                if del_cols:
                    kb_log.info(
                        "[KB_PERSIST_FINAL] STEP 7 — calling _patch_joins_json_remove_deleted_columns "
                        "for deleted_columns=%s",
                        del_cols,
                    )
                    await _patch_joins_json_remove_deleted_columns(
                        connection_id=state["connection_id"],
                        deleted_columns=del_cols,
                        db=_db7,
                    )
                    kb_log.info(
                        "[KB_PERSIST_FINAL] STEP 7 — _patch_joins_json_remove_deleted_columns COMPLETE "
                        "for deleted_columns=%s",
                        list(del_cols.keys()),
                    )
        else:
            kb_log.info(
                "[KB_PERSIST_FINAL] STEP 7 — SKIPPED "
                "(col_anns=%d  del_cols=%s  connection_id=%s)",
                len(col_anns), list(del_cols.keys()) if del_cols else [],
                state.get("connection_id"),
            )

    elif mode == "doc_update":
        # STEP 1 — Collect new records: new joins (agent3a/3d) + semantic agents 4-10
        new_records = (
            state.get("relationship_annotations", []) +
            state.get("constraints",    []) +
            state.get("metrics",        []) +
            state.get("derivedlogic",   []) +
            state.get("businessrules",  []) +
            state.get("rolemappings",   []) +
            state.get("flows",          []) +
            state.get("kpis",           [])
        )

        # STEP 2 — Dedup by inputhash (no deletes — schema unchanged)
        _doc_to_insert: list = []
        _doc_update_stored_pairs: list = []
        if new_records:
            existing_hashes = await fetch_all_inputhashes(company_code, connection_id)
            _doc_to_insert = [r for r in new_records if r.get("inputhash") not in existing_hashes]
            if _doc_to_insert:
                _check_point_id_collisions(_doc_to_insert, company_code, connection_id, kb_log)
                _doc_store_result = await store_kb_records(
                    records=_doc_to_insert,
                    company_code=company_code,
                    connection_id=connection_id,
                    progress_callback=state.get("_progress_callback"),
                    kb_run_logger=kb_log,
                )
                _doc_update_stored_pairs = _doc_store_result.get("stored_pairs", [])
                logger.info(
                    "kb_persist_final [doc_update]: inserted %d records (%d duplicates skipped)",
                    len(_doc_to_insert), len(new_records) - len(_doc_to_insert),
                )
            else:
                logger.info("kb_persist_final [doc_update]: all %d records already exist", len(new_records))
        else:
            logger.info("kb_persist_final [doc_update]: no new records produced")

        # STEP 2a — Rebuild artifact blob: existing + new (no deletions in doc_update)
        # Always opens its own session — same reason as ddl_update STEP 3b.
        if company_code and state.get("connection_id"):
            from knowledge_base.storage.artifact_store import load_kb_records_db
            async with _db_manager.SessionLocal() as _art_db:
                _existing_artifact = await load_kb_records_db(
                    _art_db, company_code, state.get("connection_id", 0)
                )
            state["knowledgebase"] = _artifact_merge_new(_existing_artifact, _doc_to_insert)
            logger.info(
                "kb_persist_final [doc_update]: artifact blob rebuilt — %d total records (%d added)",
                len(state["knowledgebase"]), len(_doc_to_insert),
            )

        # STEP 2b — Patch joins_json for tables that gained new FK relationships from the document
        new_rel = state.get("relationship_annotations", [])
        if new_rel and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _joins_db:
                await _patch_joins_json_for_new_relationships(
                    connection_id=state["connection_id"],
                    relationship_annotations=new_rel,
                    db=_joins_db,
                )

        # STEP 3 — Store hashes for new/changed SOP files (prevents infinite re-run)
        from knowledge_base.orchestrator.snapshot_helpers import _write_processed_docs_bulk
        _new_sop_hashes = state.get("new_sop_hashes") or {}
        if _new_sop_hashes and company_code and state.get("connection_id"):
            async with _db_manager.SessionLocal() as _snap_db:
                await _write_processed_docs_bulk(
                    company_code, state["connection_id"], _new_sop_hashes, _snap_db
                )
            logger.info(
                "kb_persist_final [doc_update]: stored hashes for %d file(s): %s",
                len(_new_sop_hashes), list(_new_sop_hashes.keys()),
            )

        # STEP 4 — Merge stored pairs into doc_record_map (incremental update)
        if _doc_update_stored_pairs and company_code and state.get("connection_id"):
            import hashlib as _hashlib
            _drm_delta: Dict[str, Any] = {}
            _fname_by_hash_du = {v: k for k, v in _new_sop_hashes.items()}
            _du_tagged = sum(1 for _r, _ in _doc_update_stored_pairs if _r.get("_source_doc_hash"))
            kb_log.info(
                "[KB_PERSIST_FINAL] [doc_update] building doc_record_map delta — "
                "total_stored_pairs=%d  tagged_with_doc_hash=%d  untagged=%d",
                len(_doc_update_stored_pairs), _du_tagged, len(_doc_update_stored_pairs) - _du_tagged,
            )
            for _rec, _pid in _doc_update_stored_pairs:
                _dh = _rec.get("_source_doc_hash")
                if not _dh:
                    continue
                if _dh not in _drm_delta:
                    _drm_delta[_dh] = {
                        "document_name": _fname_by_hash_du.get(_dh, ""),
                        "agent3":  [], "agent4":  [], "agent5":  [],
                        "agent6":  [], "agent7":  [], "agent8":  [],
                        "agent9":  [], "agent10": [],
                    }
                if _rec.get("type") == "join":
                    _sd = _rec.get("structureddata") or {}
                    _lt = _sd.get("left_table",  "")
                    _lc = _sd.get("left_column", "")
                    _rt = _sd.get("right_table",  "")
                    _rc = _sd.get("right_column", "")
                    _jid = _hashlib.md5(f"{_lt}:{_lc}:{_rt}:{_rc}".encode()).hexdigest()
                    _drm_delta[_dh]["agent3"].append({
                        "point_id": _pid, "join_id": _jid,
                        "left_table": _lt, "left_column": _lc,
                        "right_table": _rt, "right_column": _rc,
                    })
                else:
                    _ak = _rec.get("sourceagent", "")
                    if _ak in _drm_delta[_dh]:
                        _drm_delta[_dh][_ak].append(_pid)
            # Safety check — doc_relationships_node now processes each doc separately and
            # stamps _source_doc_hash on every join. If any joins are still untagged here
            # it means doc_relationships_node did not stamp them correctly.
            _untagged_joins = [
                (_rec, _pid) for _rec, _pid in _doc_update_stored_pairs
                if not _rec.get("_source_doc_hash") and _rec.get("type") == "join"
            ]
            if _untagged_joins:
                kb_log.warning(
                    "[KB_PERSIST_FINAL] [doc_update] %d join(s) have no _source_doc_hash — "
                    "they will NOT be attributed to any doc in doc_record_map. "
                    "Check doc_relationships_node._source_doc_hash stamping.",
                    len(_untagged_joins),
                )
            if _drm_delta:
                for _dh_key2, _dh_entry2 in _drm_delta.items():
                    _doc_name2 = _dh_entry2.get("document_name", "?")
                    _rec_counts2 = {k: len(v) for k, v in _dh_entry2.items() if k != "document_name" and isinstance(v, list)}
                    _dh_entry2["total_records"] = sum(_rec_counts2.values())
                    kb_log.info(
                        "[KB_PERSIST_FINAL] [doc_update] doc_record_map delta entry: doc='%s'  hash=%s  total_records=%d  records_per_agent=%s",
                        _doc_name2, _dh_key2, _dh_entry2["total_records"], _rec_counts2,
                    )
                from knowledge_base.orchestrator.snapshot_helpers import _write_doc_record_map
                async with _db_manager.SessionLocal() as _drm_db:
                    await _write_doc_record_map(
                        company_code, state["connection_id"], _drm_delta, _drm_db,
                        merge=True,
                    )
                kb_log.info(
                    "[KB_PERSIST_FINAL] [doc_update] doc_record_map merged — %d doc(s) added",
                    len(_drm_delta),
                )

        # NOTE: No snapshot update — DDL did not change.
        # NOTE: No delete calls — nothing was removed from schema.

    # ── FINAL STEP: Update record_counts ─────────────────────────────────────────────
    # fresh      → overwrite: rebuilds all records from scratch, old counts are stale.
    # ddl_update → additive:  only new tables/columns/joins were added this run.
    # doc_update → additive:  only new joins/semantic records were added this run.
    if company_code and state.get("connection_id"):
        from knowledge_base.orchestrator.snapshot_helpers import _update_record_counts

        run_counts = {
            "agent1":  len(state.get("table_annotations", [])),
            "agent2":  len(state.get("column_annotations", [])),
            "agent3":  len(state.get("relationship_annotations", [])),
            "agent4":  len(state.get("constraints", [])),
            "agent5":  len(state.get("metrics", [])),
            "agent6":  len(state.get("derivedlogic", [])),
            "agent7":  len(state.get("businessrules", [])),
            "agent8":  len(state.get("rolemappings", [])),
            "agent9":  len(state.get("flows", [])),
            "agent10": len(state.get("kpis", [])),
        }

        if mode == "fresh":
            # Overwrite: fresh run regenerates every record, so stored counts are replaced
            # entirely with what this run produced (all 10 keys, including zeros).
            kb_log.info(
                "[KB_PERSIST_FINAL] RECORD_COUNTS (fresh) — overwriting with: %s",
                run_counts,
            )
            async with _db_manager.SessionLocal() as _cnt_db:
                await _update_record_counts(
                    company_code=company_code,
                    connection_id=state["connection_id"],
                    delta_counts=run_counts,
                    db=_cnt_db,
                    kb_log=kb_log,
                    overwrite=True,
                )
        else:
            # Additive: only pass non-zero deltas — agents that produced nothing this
            # run must not touch their previously accumulated stored values.
            non_zero_delta = {k: v for k, v in run_counts.items() if v > 0}
            kb_log.info(
                "[KB_PERSIST_FINAL] RECORD_COUNTS (%s) — delta from this run: %s",
                mode, non_zero_delta or "(none)",
            )
            if non_zero_delta:
                async with _db_manager.SessionLocal() as _cnt_db:
                    await _update_record_counts(
                        company_code=company_code,
                        connection_id=state["connection_id"],
                        delta_counts=non_zero_delta,
                        db=_cnt_db,
                        kb_log=kb_log,
                        overwrite=False,
                    )
            else:
                kb_log.info("[KB_PERSIST_FINAL] RECORD_COUNTS — no new records this run, skipping DB update")

    return state


def build_segment_a_pipeline() -> Any:
    """
    Build and compile Segment A of the LangGraph pipeline:
    Agent 0 -> Agent 1 -> Agent 2 (including categorical profiling) -> Agent 3 -> END.
    Exits at Gate 1 (Join Clarification).
    """
    sg = StateGraph(PipelineState)

    sg.add_node("agent0",               _timed_node(_wrap_sequential_agent(agent0_capability_detector, "Agent0"), "agent0"))
    sg.add_node("agent1",               _timed_node(_wrap_sequential_agent(agent1_tables,              "Agent1"), "agent1"))
    sg.add_node("agent2_structural",    _timed_node(_wrap_sequential_agent(agent2_structural,          "Agent2Structural"), "agent2_structural"))
    sg.add_node("categorical_profiler", _timed_node(_wrap_sequential_agent(categorical_profiler_node, "CategoricalProfiler"), "categorical_profiler"))
    sg.add_node("agent2_enricher",      _timed_node(_wrap_sequential_agent(agent2_enricher,            "Agent2Enricher"), "agent2_enricher"))
    sg.add_node("agent3",               _timed_node(_wrap_sequential_agent(agent3_relationships,       "Agent3"), "agent3"))
    sg.add_node("value_sampling",       _timed_node(_wrap_sequential_agent(_value_sampling_node,       "ValueSampling"), "value_sampling"))

    sg.set_entry_point("agent0")

    sg.add_conditional_edges("agent0", _route_after_agent0, {"halt": END, "continue": "agent1"})

    sg.add_edge("agent1", "agent2_structural")
    sg.add_edge("agent2_structural", "categorical_profiler")
    sg.add_edge("categorical_profiler", "agent2_enricher")
    sg.add_edge("agent2_enricher", "agent3")
    sg.add_edge("agent3", "value_sampling")
    sg.add_edge("value_sampling", END)

    return sg.compile()


def build_segment_b1_pipeline() -> Any:
    """
    Build and compile Segment B1 of the LangGraph pipeline:
    Table Recommendations -> Parallel Semantic Agents (4-9) -> Agent 10 (KPIs) -> Agent 12 (Validation) -> END.
    Evaluates semantic document claims, metrics, KPIs, rules, roles, and flows.
    """
    sg = StateGraph(PipelineState)

    # SOP-conditional parallel agents (4-7): trigger-checked, with retry
    agent4_w = _wrap_triggered_agent(agent4_constraints,    "constraints",    "constraints",   "Agent4")
    agent5_w = _wrap_triggered_agent(agent5_metrics,        "metrics",        "metrics",       "Agent5")
    agent6_w = _wrap_triggered_agent(agent6_derived_logic,  "derived_logic",  "derivedlogic",  "Agent6")
    agent7_w = _wrap_triggered_agent(agent7_business_rules, "business_rules", "businessrules", "Agent7")

    # Always-run parallel agents (8-9): no trigger check, no retry, dual-mode (SOP or DDL-only)
    agent8_w = _wrap_always_agent(agent8_role_mapping, "rolemappings", "Agent8")
    agent9_w = _wrap_always_agent(agent9_flows,        "flows",        "Agent9")

    # Sequential starting node
    sg.add_node("table_recommendations", _timed_node(_wrap_sequential_agent(_table_recommendations_node, "TableRecommendations"), "table_recommendations"))

    # Parallel nodes (4-9): return only output key + _agent_timings (via _timed_node)
    sg.add_node("agent4", _timed_node(agent4_w, "agent4"))
    sg.add_node("agent5", _timed_node(agent5_w, "agent5"))
    sg.add_node("agent6", _timed_node(agent6_w, "agent6"))
    sg.add_node("agent7", _timed_node(agent7_w, "agent7"))
    sg.add_node("agent8", _timed_node(agent8_w, "agent8"))
    sg.add_node("agent9", _timed_node(agent9_w, "agent9"))

    # Sequential synthesis + validation
    sg.add_node("agent10", _timed_node(_wrap_sequential_agent(agent10_kpis, "Agent10", own_accumulator_keys=("kpis",)), "agent10"))
    sg.add_node("agent12", _timed_node(_wrap_sequential_agent(agent12_validation, "Agent12"), "agent12"))

    # Entry point
    sg.set_entry_point("table_recommendations")

    # Fan-out: table_recommendations -> agents 4-9 in parallel
    sg.add_conditional_edges(
        "table_recommendations",
        _dispatch_semantic_agents,
    )

    # Fan-in: all 6 parallel agents -> agent10
    sg.add_edge("agent4", "agent10")
    sg.add_edge("agent5", "agent10")
    sg.add_edge("agent6", "agent10")
    sg.add_edge("agent7", "agent10")
    sg.add_edge("agent8", "agent10")
    sg.add_edge("agent9", "agent10")

    # Sequential synthesis -> validation -> END
    sg.add_edge("agent10", "agent12")
    sg.add_edge("agent12", END)

    return sg.compile()



def build_pipeline() -> Any:
    """
    Build and compile the async KB Creator LangGraph pipeline.

    Agents 4-9 run in TRUE parallel via Send API fan-out.
    All nodes are async. Call with:
        result = await pipeline.ainvoke({"ddl": "...", "sop": "..."})
    """
    sg = StateGraph(PipelineState)

    # SOP-conditional parallel agents (4-7): trigger-checked, with retry
    agent4_w = _wrap_triggered_agent(agent4_constraints,    "constraints",    "constraints",   "Agent4")
    agent5_w = _wrap_triggered_agent(agent5_metrics,        "metrics",        "metrics",       "Agent5")
    agent6_w = _wrap_triggered_agent(agent6_derived_logic,  "derived_logic",  "derivedlogic",  "Agent6")
    agent7_w = _wrap_triggered_agent(agent7_business_rules, "business_rules", "businessrules", "Agent7")

    # Always-run parallel agents (8-9): no trigger check, no retry, dual-mode (SOP or DDL-only)
    agent8_w = _wrap_always_agent(agent8_role_mapping, "rolemappings", "Agent8")
    agent9_w = _wrap_always_agent(agent9_flows,        "flows",        "Agent9")

    # Sequential nodes (0-3, 10-12): return full state
    sg.add_node("agent0",             _timed_node(_wrap_sequential_agent(agent0_capability_detector, "Agent0"), "agent0"))
    sg.add_node("agent1",             _timed_node(_wrap_sequential_agent(agent1_tables,              "Agent1"), "agent1"))
    sg.add_node("agent2_structural",  _timed_node(_wrap_sequential_agent(agent2_structural,          "Agent2Structural"), "agent2_structural"))
    sg.add_node("categorical_profiler", _timed_node(_wrap_sequential_agent(categorical_profiler_node, "CategoricalProfiler"), "categorical_profiler"))
    sg.add_node("agent2_enricher",    _timed_node(_wrap_sequential_agent(agent2_enricher,            "Agent2Enricher"), "agent2_enricher"))
    sg.add_node("agent3",             _timed_node(_wrap_sequential_agent(agent3_relationships,       "Agent3"), "agent3"))
    sg.add_node("graph_builder_temp", _timed_node(_wrap_sequential_agent(build_temp_graph,           "GraphTemp"), "graph_builder_temp"))
    sg.add_node("table_recommendations", _timed_node(_wrap_sequential_agent(_table_recommendations_node, "TableRecommendations"), "table_recommendations"))

    # Parallel nodes (4-9): return only output key + _agent_timings (via _timed_node)
    sg.add_node("agent4", _timed_node(agent4_w, "agent4"))
    sg.add_node("agent5", _timed_node(agent5_w, "agent5"))
    sg.add_node("agent6", _timed_node(agent6_w, "agent6"))
    sg.add_node("agent7", _timed_node(agent7_w, "agent7"))
    sg.add_node("agent8", _timed_node(agent8_w, "agent8"))
    sg.add_node("agent9", _timed_node(agent9_w, "agent9"))

    # Sequential synthesis + validation
    sg.add_node("agent10",             _timed_node(_wrap_sequential_agent(agent10_kpis, "Agent10", own_accumulator_keys=("kpis",)), "agent10"))
    sg.add_node("agent12",             _timed_node(_wrap_sequential_agent(agent12_validation,     "Agent12"), "agent12"))
    sg.add_node("graph_persist_final", _timed_node(_wrap_sequential_agent(_graph_persist_final,   "GraphFinal"), "graph_persist_final"))
    sg.add_node("kb_persist_final",    _timed_node(_wrap_sequential_agent(_kb_persist_final,      "KBFinal"), "kb_persist_final"))
    sg.add_node("value_sampling",      _timed_node(_wrap_sequential_agent(_value_sampling_node,    "ValueSampling"), "value_sampling"))

    # Entry point
    sg.set_entry_point("agent0")

    # Agent 0 → halt or continue
    sg.add_conditional_edges("agent0", _route_after_agent0, {"halt": END, "continue": "agent1"})

    # Sequential structural layer: 1 → 2 → profiler → 3 → temp graph
    sg.add_edge("agent1", "agent2_structural")
    sg.add_edge("agent2_structural", "categorical_profiler")
    sg.add_edge("categorical_profiler", "agent2_enricher")
    sg.add_edge("agent2_enricher", "agent3")
    sg.add_edge("agent3", "graph_builder_temp")

    # Table recommendations node: temp graph → table_recommendations
    sg.add_edge("graph_builder_temp", "table_recommendations")

    # Fan-out: table_recommendations → agents 4-9 in parallel.
    # Do NOT pass a path_map list here — Send objects are self-describing.
    # Providing path_map with Send returns causes LangGraph 1.0.x to apply two
    # routing passes (one via Send, one via the list), which doubles operator.add
    # accumulation for every non-empty parallel result.
    sg.add_conditional_edges(
        "table_recommendations",
        _dispatch_semantic_agents,
    )

    # Fan-in: all 6 parallel agents → agent10
    sg.add_edge("agent4", "agent10")
    sg.add_edge("agent5", "agent10")
    sg.add_edge("agent6", "agent10")
    sg.add_edge("agent7", "agent10")
    sg.add_edge("agent8", "agent10")
    sg.add_edge("agent9", "agent10")

    # Sequential synthesis
    sg.add_edge("agent10", "agent12")
    sg.add_edge("agent12", "graph_persist_final")
    sg.add_edge("graph_persist_final", "kb_persist_final")
    sg.add_edge("kb_persist_final", "value_sampling")
    sg.add_edge("value_sampling", END)

    return sg.compile()


# ---------------------------------------------------------------------------
# Convenience runner
# ---------------------------------------------------------------------------

async def run_pipeline(
    ddl: str,
    sop: str = "",
    doc_context=None,
    user: Optional[Any] = None,
    connection: Optional[Any] = None,
    connection_id: Optional[int] = None,
    company_code: Optional[str] = None,
    db: Optional[Any] = None,
    sop_doc_hashes: Optional[Dict[str, str]] = None,
    graph_output_path: Optional[str] = None,
    kb_output_path: Optional[str] = None,
    issues_output_path: Optional[str] = None,
    progress_callback: Optional[Any] = None,
    record_counts: Optional[Dict[str, int]] = None,
) -> PipelineState:
    """
    Run the full async KB Creator pipeline and return the final state.
    
    Args:
        ddl: Database DDL/schema
        sop: Standard Operating Procedures documentation
        user: Optional User object for table recommendations
        connection: Optional Connection object for table recommendations
        connection_id: Optional connection ID for tracking and fetching recommendations
        company_code: Optional company code for table recommendations
        db: Optional AsyncSession for database operations (required if user/connection provided)
        graph_output_path: Optional path to save graph output
        kb_output_path: Optional path to save KB output
        issues_output_path: Optional path to save issues log
        progress_callback: Optional async callback for progress updates
        record_counts: Optional dict of agent record counts {agent1: 10, agent2: 50, ...}
    
    Must be awaited: result = await run_pipeline(ddl=..., sop=...)
    """
    pipeline = build_pipeline()

    # Build per-document SOP entries so wrappers can process each document
    # in isolation and stamp records with _source_doc_hash for deletion tracking.
    _sop_docs = _parse_sop_docs(sop, sop_doc_hashes or {})

    initial_state: Dict[str, Any] = {
        "ddl": ddl,
        "sop": sop,
        "doc_context": doc_context,
        "user": user,
        "connection": connection,
        "connection_id": connection_id,
        "company_code": company_code,
        "db": db,
        "sop_doc_hashes": sop_doc_hashes or {},
        "sop_docs": _sop_docs,
        "record_counts": record_counts or {},
        "constraints":    [],
        "metrics":        [],
        "derivedlogic":   [],
        "businessrules":  [],
        "rolemappings":   [],
        "flows":          [],
        "table_recommendations": [],
        "table_recommendations_debug": [],
        "_agent_timings": {},
        "_progress_callback": progress_callback,
    }
    if graph_output_path:
        initial_state["_graph_output_path"] = graph_output_path
    if kb_output_path:
        initial_state["_kb_output_path"] = kb_output_path
    if issues_output_path:
        initial_state["_issues_output_path"] = issues_output_path

    logger.info("KB Creator pipeline starting (DDL: %d chars, SOP: %d chars, connection_id: %s)", len(ddl), len(sop), connection_id)
    result = await pipeline.ainvoke(initial_state)

    gbs     = result.get("graph_build_summary") or {}
    timings = result.get("_agent_timings") or {}
    recommendations = result.get("table_recommendations") or []

    logger.info(
        "KB Creator pipeline complete — accepted=%d review=%d rejected=%d | "
        "graph: tables=%s joins=%s components=%s status=%s | recommendations=%d | connection_id=%s",
        len(result.get("knowledgebase") or []),
        len(result.get("review_records") or []),
        len(result.get("issueslog") or []),
        gbs.get("tables", "?"),
        gbs.get("joins", "?"),
        gbs.get("connected_components", "?"),
        gbs.get("status", "?"),
        len(recommendations),
        connection_id,
    )

    print("\n" + "=" * 60)
    print("  PIPELINE COMPLETE")
    print("=" * 60)
    print(f"  Connection ID       : {connection_id}")
    print(f"  KB records accepted : {len(result.get('knowledgebase') or [])}")
    print(f"  KB records rejected : {len(result.get('issueslog') or [])}")
    if recommendations:
        print(f"  Recommendations     : {len(recommendations)} tables recommended")
    if gbs:
        print(f"  Graph status        : {gbs.get('status', '?').upper()}")
        print(f"  Tables              : {gbs.get('tables', '?')}")
        print(f"  Joins               : {gbs.get('joins', '?')}  ({gbs.get('unique_pairs', '?')} unique pairs)")
        print(f"  Components          : {gbs.get('connected_components', '?')}  (largest: {gbs.get('largest_component', '?')} tables)")
        print(f"  Isolated tables     : {gbs.get('isolated_tables', '?')}")
        print(f"  Avg confidence      : {gbs.get('avg_confidence', '?')}")
        if gbs.get("kb_output_path"):
            print(f"  KB written to       : {gbs['kb_output_path']}")
    if timings:
        print(f"  Agent timings       : { {k: f'{v:.2f}s' for k, v in sorted(timings.items())} }")
    print("=" * 60 + "\n")

    return result
