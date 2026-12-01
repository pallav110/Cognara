"""
Agent 12 — Deterministic + LLM Semantic Validation

Two-layer validation:
1. Schema validation: check if table/column references exist in schema (deterministic)
2. LLM semantic validation: single LLM call to check overall correctness of extracted information from agents 4-11 (light check)
"""
from __future__ import annotations
import asyncio

import json
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# Import LLM provider
import re
import json as json_module
try:
    from knowledge_base.utils.llm_provider import get_llm_lite
except ImportError:
    from services.llm_provider import get_llm_lite


def _build_known_tables(tables: List[Dict[str, Any]]) -> Set[str]:
    """Build set of table names (lowercase) from Agent 1 output."""
    return {(t.get("table_name") or "").lower() for t in tables if t.get("table_name")}


def _build_known_tables_from_columns(columns: List[Dict[str, Any]]) -> Set[str]:
    known_tables: Set[str] = set()
    for column in columns:
        table_name = str(column.get("table") or column.get("table_name") or "").strip().lower()
        if not table_name:
            column_id = str(column.get("column_id") or "")
            table_name = column_id.partition(".")[0].strip().lower() if "." in column_id else ""
        if table_name:
            known_tables.add(table_name)
    return known_tables


def _build_column_id_set(columns: List[Dict[str, Any]]) -> Set[str]:
    """Build set of column IDs (lowercase) from Agent 2 output."""
    return {(c.get("column_id") or "").lower() for c in columns}


def _build_metric_name_set(metrics: List[Dict[str, Any]]) -> Set[str]:
    """Build set of metric names (lowercase) from Agent 5 output."""
    names: Set[str] = set()
    for m in metrics:
        sd = m.get("structureddata") or {}
        name = (
            sd.get("metric_name")
            or sd.get("name")
            or m.get("metric_name")
            or m.get("name")
            or ""
        ).strip().lower()
        if name:
            names.add(name)
    return names


def _build_logic_name_set(derivedlogic: List[Dict[str, Any]]) -> Set[str]:
    """Build set of derived logic names (lowercase) from Agent 6 output."""
    names: Set[str] = set()
    for dl in derivedlogic:
        sd = dl.get("structureddata") or {}
        name = (
            sd.get("logic_name")
            or sd.get("name")
            or dl.get("logic_name")
            or dl.get("name")
            or ""
        ).strip().lower()
        if name:
            names.add(name)
    return names


def _validate_record_schema(
    record: Dict[str, Any],
    known_tables: Set[str],
    column_id_set: Set[str],
    metric_name_set: Optional[Set[str]] = None,
    logic_name_set: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """
    Simple validation: check if table/column references exist.
    Returns (is_valid, error_reason).

    Validation rules:
    - Agent 1-2: No validation (deterministic parse)
    - Agent 3 (joins): Check left_table, left_column, right_table, right_column exist
    - Agent 4-11: Check table/column references exist in schema
    - Agent 9 (flow): Validate bound stage column_hints and status_column against schema;
      does NOT check nonexistent schema_columns field.
    - Agent 10 (kpi): Validate dependencies against metric/logic names, NOT column IDs.
    """
    rtype = record.get("type") or ""
    source_agent = record.get("sourceagent") or ""

    # Agents 1-2: No validation needed (deterministic parse)
    if source_agent in ("agent1", "agent2"):
        return True, ""

    # Agent 3: Check join references
    if rtype == "join":
        # KB-format records store join fields in structureddata; raw records store at top level
        sd = record.get("structureddata", {})
        lt = (sd.get("left_table") or record.get("left_table") or "").lower()
        rt = (sd.get("right_table") or record.get("right_table") or "").lower()
        lc = (sd.get("left_column") or record.get("left_column") or "").lower()
        rc = (sd.get("right_column") or record.get("right_column") or "").lower()

        if lt and lt not in known_tables:
            return False, f"left_table '{lt}' not found in schema"
        if rt and rt not in known_tables:
            return False, f"right_table '{rt}' not found in schema"
        if lt and lc and f"{lt}.{lc}" not in column_id_set:
            return False, f"left_column '{lt}.{lc}' not found in schema"
        if rt and rc and f"{rt}.{rc}" not in column_id_set:
            return False, f"right_column '{rt}.{rc}' not found in schema"
        return True, ""

    # Agent 4-11: all business fields live inside structureddata
    sd = record.get("structureddata") or {}

    if rtype in ("metric", "constraint"):
        table = (sd.get("table") or "").lower()
        col_id = (sd.get("column_id") or "").lower()

        if table and table not in known_tables:
            return False, f"table '{table}' not found in schema"
        if col_id and col_id not in column_id_set:
            return False, f"column '{col_id}' not found in schema"

    elif rtype == "role_mapping":
        col_id = (sd.get("column_id") or "").lower()
        if col_id and col_id not in column_id_set:
            return False, f"column '{col_id}' not found in schema"

    elif rtype == "derived_logic":
        affected_cols = sd.get("affected_columns") or []
        for col_ref in affected_cols:
            if col_ref.lower() not in column_id_set:
                return False, f"affected_column '{col_ref}' not found in schema"

    elif rtype == "business_rule":
        affected_cols = sd.get("affected_columns") or []
        for col_ref in affected_cols:
            if col_ref.lower() not in column_id_set:
                return False, f"affected_column '{col_ref}' not found in schema"

    elif rtype == "flow":
        # Agent 9 flow records use structureddata.stages (list of stage dicts) and
        # structureddata.status_column — NOT the nonexistent "schema_columns" field.
        # Validate only bound column hints (those with column_hint_bound=True) to
        # avoid rejecting flows that have no schema binding at all (flagged separately).
        status_col = (sd.get("status_column") or "").lower()
        if status_col and status_col not in column_id_set:
            return False, f"flow status_column '{status_col}' not found in schema"

        for stage in (sd.get("stages") or []):
            if not isinstance(stage, dict):
                continue
            # Only validate stages that were successfully bound to a column
            if stage.get("column_hint_bound") and stage.get("column_hint"):
                col_hint = stage["column_hint"].lower()
                if col_hint not in column_id_set:
                    stage_name = stage.get("name", "?")
                    return False, (
                        f"flow stage '{stage_name}' column_hint '{col_hint}' not found in schema"
                    )

    elif rtype == "kpi":
        # KPI dependencies are metric names or derived-logic names — NOT column IDs.
        # Validate against the metric/logic name sets; skip if those sets are empty
        # (e.g., agents 5/6 didn't run) to avoid false positives.
        resolved_deps: List[str] = sd.get("dependencies") or []
        if (metric_name_set or logic_name_set) and resolved_deps:
            combined_names: Set[str] = (metric_name_set or set()) | (logic_name_set or set())
            for dep in resolved_deps:
                dep_lower = dep.strip().lower()
                if dep_lower and dep_lower not in combined_names:
                    return False, (
                        f"kpi dependency '{dep}' not found in known metrics/derived-logic names"
                    )

    return True, ""


def _build_llm_validation_prompt(
    semantic_records: List[Dict[str, Any]],
    schema_context: str,
) -> str:
    """
    Build a single comprehensive prompt to validate all semantic records (agents 4-11).
    Light check: overall correctness, no deep analysis.
    """
    # Summarize records by type
    records_by_type = {}
    for record in semantic_records:
        rtype = record.get("type", "unknown")
        if rtype not in records_by_type:
            records_by_type[rtype] = []
        records_by_type[rtype].append(record)

    # Build summary of extracted information
    summary = "EXTRACTED INFORMATION SUMMARY:\n\n"
    for rtype, records in records_by_type.items():
        summary += f"{rtype.upper()} ({len(records)} records):\n"
        for i, record in enumerate(records[:3], 1):  # Show first 3 of each type
            summary += f"  {i}. {json.dumps(record, indent=2)[:200]}...\n"
        if len(records) > 3:
            summary += f"  ... and {len(records) - 3} more\n"
        summary += "\n"

    prompt = f"""You are a data validation expert. Review the extracted information below and perform a LIGHT OVERALL CHECK.

SCHEMA CONTEXT:
{schema_context}

{summary}

VALIDATION TASK:
For each record type, check if the extracted information appears CORRECT and REASONABLE:
1. Do the references (tables, columns) make sense in the schema?
2. Are the definitions/descriptions coherent and not contradictory?
3. Do the relationships between records make sense?
4. Are there any obvious errors or hallucinations?

IMPORTANT: This is a LIGHT CHECK, not a deep analysis. Just verify overall correctness.

Respond with:
- OVERALL_STATUS: PASS or FAIL
- ISSUES: List any obvious problems (or "None" if all looks good)
- CONFIDENCE: HIGH, MEDIUM, or LOW

Be concise. Focus on critical issues only."""

    return prompt


async def _validate_semantic_records_with_llm(
    semantic_records: List[Dict[str, Any]],
    schema_context: str,
) -> Tuple[bool, str]:
    """
    Single LLM call to validate all semantic records (agents 4-11).
    Returns (is_valid, validation_summary).
    """
    import asyncio
    from knowledge_base.models.agent_outputs import Agent12ValidationResult

    if not semantic_records:
        return True, "No semantic records to validate"

    max_retries = 3
    for attempt in range(max_retries):
        try:
            structured_llm = get_llm_lite().with_structured_output(
                Agent12ValidationResult,
                method="function_calling",
            )
            prompt = _build_llm_validation_prompt(semantic_records, schema_context)
            result: Agent12ValidationResult = await structured_llm.ainvoke(prompt)
            status = str(result.overall_status or "").upper()
            confidence = str(result.confidence or "").upper()
            issues = list(result.issues or [])
            truncated_context = (
                "N/A" in schema_context
                or "truncated" in " ".join(str(i).lower() for i in issues)
                or any("cannot be fully verified" in str(i).lower() for i in issues)
                or any("limiting validation" in str(i).lower() for i in issues)
            )
            # Soft PASS with truncated/incomplete context is not trustworthy.
            if truncated_context:
                confidence = "LOW"
                if status == "PASS":
                    status = "PASS_WITH_WARNINGS"
                if not any("truncated" in str(i).lower() or "incomplete" in str(i).lower() for i in issues):
                    issues = [*issues, "Validation context was truncated or incomplete; treat as warning only."]
            # Non-empty issues mean the check is not a clean PASS for gating.
            is_valid = status == "PASS" and confidence in {"HIGH", "MEDIUM"} and (
                not issues or issues == ["None"] or all(str(i).strip().lower() in {"none", ""} for i in issues)
            )
            if status == "PASS" and not is_valid:
                status = "PASS_WITH_WARNINGS"
            summary = f"status={status} confidence={confidence} issues={issues}"
            logger.info("Agent 12 LLM validation: %s", summary)
            return is_valid, summary
        except Exception as e:
            if attempt >= max_retries - 1:
                logger.warning("Agent 12 LLM validation failed after %d attempts: %s", max_retries, e)
                return True, f"LLM validation skipped after retries: {e}"
            await asyncio.sleep(2 ** (attempt + 1))


def _build_schema_context(state: dict) -> str:
    """Build schema context string for LLM validation."""
    tables = state.get("tables", [])
    columns = state.get("columns", [])

    context = "TABLES:\n"
    for table in tables[:10]:  # Limit to first 10 tables
        context += f"- {table.get('table_name')}: {table.get('description', 'N/A')}\n"

    context += "\nCOLUMNS (sample):\n"
    for col in columns[:20]:  # Limit to first 20 columns
        context += f"- {col.get('column_id')}: {col.get('description', 'N/A')}\n"

    return context


async def agent12_validation(state: dict) -> dict:
    """
    Two-layer validation:
    1. Schema validation: check if table/column references exist in schema (deterministic)
    2. LLM semantic validation: single LLM call to check overall correctness of agents 4-11 (light check)
    
    Input: All records from Agents 1-11
    Output: 
      - state["knowledgebase"] = valid records
      - state["issueslog"] = invalid records with error reasons
      - state["llm_validation_summary"] = LLM validation result
    """

    # Collect all records from upstream agents
    all_records: List[Dict[str, Any]] = []

    # Structural records from Agents 1-3
    # Use enriched table records (agent1c output: embeddingtext + businesspurpose) when available.
    # Raw state["tables"] has no embeddingtext → qdrant falls back to generic "table record a1-xxx"
    # text → meaningless embeddings → semantic search returns unrelated tables.
    table_source = state.get("table_annotations") or state.get("tables", [])
    for t in table_source:
        all_records.append({**t, "sourceagent": "agent1", "type": "table"})

    # Prefer column_annotations (agent2C output): proper KB records with metadata.tables,
    # structureddata, embeddingtext, and id. Fall back to raw columns only if 2C didn't run.
    # Mirrors the table_annotations pattern at line 253.
    column_source = state.get("column_annotations") or state.get("columns", [])
    for c in column_source:
        all_records.append({**c, "sourceagent": c.get("sourceagent") or "agent2", "type": "column"})

    # Agent 3 relationships — use KB-format records (relationship_annotations) which have
    # structureddata.left_table etc. so build_final_graph can read them via _agent3_dict_from_records.
    # Fall back to relationships_all (raw dicts) only if annotations are missing.
    rel_annotations = state.get("relationship_annotations", [])
    rel_raw = state.get("relationships_all") or state.get("relationships", [])
    rel_source = rel_annotations if rel_annotations else rel_raw
    for r in rel_source:
        if isinstance(r, str):
            r = safe_json_loads(r) or {}
        if isinstance(r, dict):
            all_records.append({**r, "sourceagent": r.get("sourceagent") or "agent3", "type": "join"})

    # Semantic records from Agents 4-11
    semantic_records = []
    
    for r in state.get("constraints", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent4", "type": "constraint"}
        all_records.append(record)
        semantic_records.append(record)

    for r in state.get("metrics", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent5", "type": "metric"}
        all_records.append(record)
        semantic_records.append(record)

    for r in state.get("derivedlogic", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent6", "type": "derived_logic"}
        all_records.append(record)
        semantic_records.append(record)

    for r in state.get("businessrules", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent7", "type": "business_rule"}
        all_records.append(record)
        semantic_records.append(record)

    for r in state.get("rolemappings", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent8", "type": "role_mapping"}
        all_records.append(record)
        semantic_records.append(record)

    for r in state.get("flows", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent9", "type": "flow"}
        all_records.append(record)
        semantic_records.append(record)

    for r in state.get("kpis", []):
        record = {**r, "sourceagent": r.get("sourceagent") or "agent10", "type": "kpi"}
        all_records.append(record)
        semantic_records.append(record)

    import logging as _logging
    company_code = state.get("company_code", "")
    kb_log = _logging.getLogger(f"kb_run.{company_code}")

    def _dual(level: str, msg: str, *args: object) -> None:
        getattr(logger, level)(msg, *args)
        getattr(kb_log, level)(msg, *args)

    # Deduplicate by record id — parallel LangGraph agents can produce duplicate
    # entries via operator.add if path_map routing fires twice (LangGraph 1.0.x bug).
    _seen_record_ids: set = set()
    _deduped: list = []
    for _r in all_records:
        _rid = _r.get("id") or _r.get("inputhash")
        if _rid:
            if _rid not in _seen_record_ids:
                _seen_record_ids.add(_rid)
                _deduped.append(_r)
        else:
            _deduped.append(_r)  # no id — keep unconditionally
    _dropped = len(all_records) - len(_deduped)
    all_records = _deduped

    logger.info("Agent 12: received %d total records for validation", len(all_records))
    kb_log.info("AGENT12 ENTER — total_records=%d  dedup_dropped=%d", len(all_records), _dropped)
    if _dropped:
        kb_log.warning("AGENT12 DEDUP — dropped %d exact-id duplicates (LangGraph double-routing guard)", _dropped)

    # Per-type input breakdown
    _input_by_type: Dict[str, int] = {}
    for _r in all_records:
        _t = _r.get("type", "unknown")
        _input_by_type[_t] = _input_by_type.get(_t, 0) + 1
    kb_log.info("AGENT12 INPUT BREAKDOWN:")
    for _t, _n in sorted(_input_by_type.items()):
        kb_log.info("  %-20s : %d", _t, _n)

    # Build schema reference sets.
    # In ddl_update mode state["tables"] and state["columns"] are never populated
    # (agent1/2 only run on new tables). Fall back to parsed_tables from the full DDL parse.
    _tables_src = state.get("tables") or state.get("parsed_tables") or []
    known_tables = _build_known_tables(_tables_src)

    _cols_src: List[Dict[str, Any]] = list(state.get("columns") or [])
    if not _cols_src:
        for _tbl in (state.get("parsed_tables") or []):
            _tname = _tbl.get("table_name", "")
            for _col in _tbl.get("columns", []):
                _cname = _col.get("name", "") or _col.get("column", "")
                if _tname and _cname:
                    _cols_src.append({"column_id": f"{_tname}.{_cname}"})
    if not known_tables:
        known_tables = _build_known_tables_from_columns(_cols_src)
    column_id_set = _build_column_id_set(_cols_src)

    # Build metric and derived-logic name sets for KPI dependency validation.
    # These are populated after agents 5 and 6 run (Segment A). If empty, KPI
    # dependency validation is skipped to avoid false positives in minimal runs.
    metric_name_set = _build_metric_name_set(list(state.get("metrics") or []))
    logic_name_set = _build_logic_name_set(list(state.get("derivedlogic") or []))

    kb_log.info(
        "AGENT12 SCHEMA SETS — known_tables=%d  column_ids=%d  metric_names=%d  logic_names=%d",
        len(known_tables), len(column_id_set), len(metric_name_set), len(logic_name_set),
    )
    kb_log.info("AGENT12 KNOWN TABLES: %s", sorted(known_tables))

    # Layer 1: Schema validation (deterministic)
    knowledgebase = []
    issueslog = []

    for record in all_records:
        is_valid, error_reason = _validate_record_schema(
            record,
            known_tables,
            column_id_set,
            metric_name_set=metric_name_set,
            logic_name_set=logic_name_set,
        )

        if is_valid:
            knowledgebase.append(record)
        else:
            issueslog.append({
                **record,
                "_validation_error": error_reason,
                "_validation_type": "schema",
            })

    _dual(
        "info",
        "Agent 12 (schema validation): accepted=%d rejected=%d",
        len(knowledgebase), len(issueslog),
    )
    kb_log.info("AGENT12 RESULT — accepted=%d  rejected=%d", len(knowledgebase), len(issueslog))

    # ── Log every rejected record individually ──────────────────────────────────────
    if issueslog:
        _dual(
            "warning",
            "Agent 12: %d records rejected (schema validation failures) — listing below:",
            len(issueslog),
        )
        # Group by (type, error_reason) for the summary
        _rejection_groups: Dict[str, List[str]] = {}
        for idx, rej in enumerate(issueslog, start=1):
            rtype = rej.get("type", "unknown")
            rid = rej.get("id", "?") or rej.get("inputhash", "?")
            src = rej.get("sourceagent", "?")
            err = rej.get("_validation_error", "unknown error")
            _dual(
                "warning",
                "  [REJECTED %03d] type=%-16s  id=%s  sourceagent=%-8s  reason=%s",
                idx, rtype, rid, src, err,
            )
            group_key = f"{rtype} → {err}"
            _rejection_groups.setdefault(group_key, []).append(str(rid))

        _dual("warning", "Agent 12: rejection summary by (type, reason):")
        for group_key, ids in sorted(_rejection_groups.items(), key=lambda x: -len(x[1])):
            sample = ids[:5]
            more = len(ids) - len(sample)
            sample_str = ", ".join(sample) + (f" …+{more} more" if more else "")
            _dual("warning", "  • %-60s  count=%d  ids=[%s]", group_key, len(ids), sample_str)
    else:
        _dual("info", "Agent 12: no rejections — all records passed schema validation.")

    schema_context = _build_schema_context(state)
    _, llm_validation_summary = await _validate_semantic_records_with_llm(
        semantic_records, schema_context
    )

    state["knowledgebase"] = knowledgebase
    state["issueslog"] = issueslog
    state["llm_validation_summary"] = llm_validation_summary

    # Write relationships_validated for graph builder
    state["relationships_validated"] = [r for r in knowledgebase if r.get("type") == "join"]

    # Clear Annotated accumulator fields — their content is now in state["knowledgebase"].
    # Returning the populated lists would cause LangGraph's operator.add reducer to
    # concatenate them onto themselves, doubling every record for downstream nodes.
    for _f in ("metrics", "derivedlogic", "businessrules", "rolemappings", "flows", "constraints", "kpis"):
        state[_f] = []

    return state
