"""phase3_assembler.py — Assembles the full SQL generation context as a priority-ordered JSON.

Priority structure (p1 overrides p4):
  p1_feedback  — feedback rules + approved SQL (HIGHEST — overrides everything)
  p2_grounded  — grounded tables, schema, columns, join paths (from grounding_node + graph)
  p3_planner   — KB data from planner_node only: metrics, kpis, business_rules,
                  constraints, mandatory_filters, derived_logic, role_mappings, flows
  p4_intent    — query intent / breakdown (metric, dimensions, filters, complexity)

Sources per priority:
  p1  ← state["feedback_rules"] + state["feedback_examples"] + planner_context["filter_hints"]
        + state["glossary_hits"] (onboard_company glossary definitions, from grounding_node)
  p2  ← state["grounded_tables"] + state["schema_agent_result"] + graph-planned join paths
  p3  ← state["planner_context"]["kb_results"]  (planner-targeted, no kb_agent_result merge)
  p4  ← state["structured_intent"]
"""
import asyncio
import json
import logging
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.step_narration import narrate_step
from nlsql.state import NLSQLState
from nlsql.agent_core.graph_join_planner import (
    collect_grounded_join_paths,
    get_governed_graph,
    merge_join_results,
    plan_governed_join_paths,
)
from nlsql.agent_core.tools import fetch_live_schema_for_tables, get_langchain_db
from nlsql.commitment.project import build_p2_grounded, project_grounded_tables
from nlsql.commitment.identity import catalog_ident
from nlsql.commitment.join_catalog import build_join_catalog, keep_connected_subject
from nlsql.commitment.types import (
    JoinProofSet,
    QuerySchemaCatalog,
    SchemaCandidate,
    SchemaCommitment,
)
from nlsql.semantic_layer_consumption import apply_semantic_layer_to_p2_grounded

_log = logging.getLogger("nlsql.supervisor.phase3_assembler")


def _try_query_schema_catalog(raw: Any) -> QuerySchemaCatalog | None:
    if not raw:
        return None
    try:
        catalog = QuerySchemaCatalog.model_validate(raw)
    except Exception:
        return None
    if not getattr(catalog, "identity", None):
        return None
    return catalog


def _is_dual_home_table(name: str) -> bool:
    """True for a Spice dual-home table name (``c{connection_id}_{table}``).

    Only these may be re-attached to the p2 build. A plain table name that
    is in ``grounded_tables`` but not in the commitments is a *stale
    projection* from an earlier turn -- re-attaching it would widen the
    query scope to a table that was never committed.
    """
    text = str(name or "").strip()
    if not text.startswith("c"):
        return False
    head, sep, tail = text.partition("_")
    if not sep or not tail:
        return False
    return head[1:].isdigit()


def _merge_federated_extras_into_p2(
    p2_grounded: dict[str, Any],
    *,
    grounded_tables: list[str],
    column_context: dict[str, Any],
    join_conditions: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], list[str]]:
    """Re-attach Spice dual-home tables dropped by commitment-only p2 build.

    Grounding may add ``c{id}_{table}`` after solve; commitments/catalog stay
    MySQL-only. Phase3 must not overwrite those extras away before SQL gen.

    Only dual-home tables are re-attached. A plain table name that is in
    ``grounded_tables`` but absent from the commitments is a stale
    projection, and re-attaching it would put an uncommitted table into the
    query scope.
    """
    tables = list(p2_grounded.get("tables") or [])
    keys = {catalog_ident(t) for t in tables}
    columns = dict(p2_grounded.get("columns") or {})
    join_paths = list(p2_grounded.get("join_paths") or [])

    for table in grounded_tables or []:
        name = str(table or "").strip()
        if not name or catalog_ident(name) in keys:
            continue
        if not _is_dual_home_table(name):
            continue
        tables.append(name)
        keys.add(catalog_ident(name))
        raw_cols = column_context.get(name) or []
        projected: list[dict[str, Any]] = []
        for col in raw_cols:
            if isinstance(col, dict):
                col_name = str(col.get("name") or col.get("field") or "").strip()
                if col_name:
                    projected.append({"name": col_name, **{
                        k: v for k, v in col.items() if k not in {"name", "field"}
                    }})
            else:
                col_name = str(col or "").strip()
                if col_name:
                    projected.append({"name": col_name})
        if projected:
            columns[name] = projected

    existing_edges = {
        (
            catalog_ident(j.get("from_table")),
            catalog_ident(j.get("to_table")),
        )
        for j in join_paths
    }
    for jc in join_conditions or []:
        if not isinstance(jc, dict):
            continue
        ft = str(jc.get("from_table") or "").strip()
        tt = str(jc.get("to_table") or "").strip()
        fc = str(jc.get("from_col") or jc.get("from_field") or "").strip()
        tc = str(jc.get("to_col") or jc.get("to_field") or "").strip()
        if not (ft and tt and fc and tc):
            continue
        if catalog_ident(ft) not in keys or catalog_ident(tt) not in keys:
            continue
        edge = (catalog_ident(ft), catalog_ident(tt))
        redge = (edge[1], edge[0])
        if edge in existing_edges or redge in existing_edges:
            continue
        join_paths.append(
            {
                "join_type": "LEFT JOIN",
                "from_table": ft,
                "to_table": tt,
                "condition": f"{ft}.{fc} = {tt}.{tc}",
                "authority": "spice_dual_home",
            }
        )
        existing_edges.add(edge)

    merged = dict(p2_grounded)
    merged["tables"] = tables
    merged["columns"] = columns
    merged["join_paths"] = join_paths
    return merged, tables


def _try_join_proof_set(raw: Any) -> JoinProofSet | None:
    if not raw:
        return None
    try:
        return JoinProofSet.model_validate(raw)
    except Exception:
        return None


def _try_commitments(raw: Any) -> list[SchemaCommitment]:
    commitments: list[SchemaCommitment] = []
    for item in raw or []:
        try:
            commitments.append(SchemaCommitment.model_validate(item))
        except Exception:
            continue
    return commitments


def _drop_unproved_join_extras(
    grounded_tables: list[str],
    commitments: list[SchemaCommitment],
    proof_set: JoinProofSet | None,
    catalog: QuerySchemaCatalog | None,
    *,
    keep_federated_unproved: bool = False,
) -> tuple[list[str], list[SchemaCommitment], JoinProofSet | None]:
    """Unproved multi-table → keep the subject table, proceed.

    Joins rank paths; they do not END the graph. Drop disconnected extras
    instead of asking SQL gen to invent a join that the validator then blocks.
    Spice polyglot federation keeps the full multi-table hard set.
    """
    if len(grounded_tables) < 2:
        return grounded_tables, commitments, proof_set
    unproved = proof_set is None or proof_set.status == "unproved_join"
    if not unproved:
        return grounded_tables, commitments, proof_set
    if keep_federated_unproved:
        return grounded_tables, commitments, JoinProofSet(status="not_needed")
    if catalog is not None:
        join_cat = build_join_catalog(catalog, commitments=commitments)
        keep = keep_connected_subject(grounded_tables, join_cat)
        proof_set = join_cat.prove(keep, commitments=commitments)
    else:
        keep = list(dict.fromkeys(table for table in grounded_tables if table))[:1]
        proof_set = JoinProofSet(status="not_needed")
    keep_keys = {catalog_ident(table) for table in keep}
    commitments = [
        item for item in commitments if catalog_ident(item.table) in keep_keys
    ]
    return keep, commitments, proof_set


def _unbound_requirement_slots(raw_slots: Any) -> list[dict[str, Any]]:
    """Project unbound slots as SQL-generation hints, never as coverage gates.

    ``RequirementSlot`` is grounding's best reading of the request, but an
    absent ``covered_column`` means the live schema must make the final choice.
    Keep only the fields useful for that choice so the assembled context does
    not make a slot look like a mandate to retrieve another table.
    """
    hints: list[dict[str, Any]] = []
    for raw_slot in raw_slots or []:
        if not isinstance(raw_slot, dict) or raw_slot.get("covered_column"):
            continue
        value = str(raw_slot.get("value") or "").strip()
        slot_type = str(raw_slot.get("slot_type") or "").strip()
        if not value or not slot_type:
            continue
        hint = {
            "slot_id": raw_slot.get("slot_id"),
            "slot_type": slot_type,
            "value": value,
            "normalized": raw_slot.get("normalized") or value,
        }
        for key in ("table_hint", "column_hint", "aggregation_hint", "sql_fragment"):
            if raw_slot.get(key):
                hint[key] = raw_slot[key]
        hints.append(hint)
    return hints


def _extract_joins_from_sql(sql: str) -> list[tuple[str, str, str, str]]:
    """Extract JOIN conditions from approved SQL.

    Returns list of (left_table, left_col, right_table, right_col) tuples.
    Generic SQL JOIN parsing — works for any database.
    """
    import re
    joins = []
    # Match: ON table1.col1 = table2.col2 (case-insensitive, supports spaces)
    pattern = r'ON\s+(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)'
    for match in re.finditer(pattern, sql, re.IGNORECASE):
        left_t, left_c, right_t, right_c = match.groups()
        joins.append((left_t, left_c, right_t, right_c))
    return joins


def _prioritize_joins_from_feedback(planned_joins: list, feedback_examples: list) -> list:
    """Prioritize join_paths from approved SQL in feedback_examples.

    When approved SQL has explicit JOINs for the same tables, use those instead
    of grounding/graph-planned joins. This ensures KB-approved joins take priority.
    """
    if not feedback_examples:
        return planned_joins

    # Extract joins from approved SQL
    approved_joins = []
    for ex in feedback_examples:
        sql = ex.get("sql", "")
        if sql:
            approved_joins.extend(_extract_joins_from_sql(sql))

    if not approved_joins:
        return planned_joins

    # Build set of (table_pair) from approved joins for fast lookup
    approved_pairs = set()
    for lt, _, rt, _ in approved_joins:
        pair = tuple(sorted([lt.lower(), rt.lower()]))
        approved_pairs.add(pair)

    # Reorder: prioritize planned_joins that match approved pairs
    matched = []
    unmatched = []
    for j in planned_joins:
        left_t = (j.get("left_table") or j.get("from_table") or "").lower()
        right_t = (j.get("right_table") or j.get("to_table") or "").lower()
        pair = tuple(sorted([left_t, right_t]))
        if pair in approved_pairs:
            matched.append(j)
        else:
            unmatched.append(j)

    if matched:
        _log.info(
            "[phase3] prioritized %d joins from feedback_examples (total=%d)",
            len(matched), len(planned_joins)
        )

    return matched + unmatched


def _extract_schema(schema_result: dict) -> dict:
    """Extract DDL string per table from schema_agent_result.

    Returns {table_name: ddl_string}.
    Falls back to a placeholder comment when DDL is absent.
    """
    out: dict = {}
    combined_ddl = ""
    for table_name, data in schema_result.items():
        ddl = (data.get("ddl") or "").strip()
        if ddl and not combined_ddl:
            combined_ddl = ddl  # DDL block covers all tables combined
        out[table_name] = ddl or f"-- {table_name} (no DDL available)"
    if combined_ddl:
        _log.debug("[phase3/_extract_schema] combined DDL present (%d chars)", len(combined_ddl))
    return out


def _extract_columns(schema_result: dict) -> dict:
    """Extract column metadata per table from schema_agent_result.

    Returns {table_name: [{name, type, role, aggregation, description}]}.
    """
    out: dict = {}
    for table_name, data in schema_result.items():
        cols = data.get("columns") or []
        if not cols:
            _log.debug("[phase3/_extract_columns] no columns for table=%s", table_name)
            continue
        # Prefer columns tagged for this table; fall back to all columns in the record
        table_cols = [c for c in cols if c.get("table", "").lower() == table_name.lower()]
        if not table_cols:
            table_cols = cols

        parsed = []
        for col in table_cols:
            name  = (
                col.get("column") or col.get("column_name")
                or col.get("name") or col.get("field_name") or ""
            )
            dtype = (
                col.get("datatype") or col.get("data_type")
                or col.get("type") or col.get("field_type") or ""
            )
            role  = col.get("role") or ""
            agg   = col.get("aggregation") or ""
            desc  = (
                col.get("description") or col.get("meaning")
                or col.get("semantic_label") or ""
            )
            if not name:
                continue
            parsed.append({
                "name":        name,
                "type":        dtype,
                "role":        role if role and role != "regular" else None,
                "aggregation": agg  if agg  and agg  != "NONE"    else None,
                "description": desc or None,
            })
        if parsed:
            out[table_name] = parsed
            _log.debug("[phase3/_extract_columns] table=%s cols=%d", table_name, len(parsed))
    return out


def _extract_join_paths(planned_joins: list) -> list:
    """Normalise join records to a consistent dict shape for JSON output."""
    out = []
    for j in planned_joins:
        from_t = j.get("from_table") or j.get("left_table")  or ""
        to_t   = j.get("to_table")   or j.get("right_table") or ""
        condition = (
            j.get("join_sql")
            or j.get("join_condition")
            or j.get("condition")
            or j.get("on_clause")
            or ""
        )
        jtype = j.get("join_type") or "INNER JOIN"
        if from_t or to_t or condition:
            out.append({
                "join_type": jtype,
                "from_table": from_t,
                "to_table":   to_t,
                "condition":  condition,
            })
    return out


# ── Main node ─────────────────────────────────────────────────────────────────

async def phase3_assembler_node(state: NLSQLState) -> dict:
    await adispatch_custom_event("phase3_start", {"message": "Assembling context..."})
    _log.info("[phase3] ══ START ══════════════════════════════════════════════")

    # ── Read all inputs from state ────────────────────────────────────────────
    schema           = state.get("schema_agent_result") or {}
    feedback_rules   = state.get("feedback_rules") or []
    feedback_examples = state.get("feedback_examples") or []
    feedback_connection_summary = (state.get("feedback_connection_summary") or "").strip()
    intent            = state.get("structured_intent") or {}
    grounded_tables   = list(state.get("grounded_tables") or [])
    grounding_tables  = list(grounded_tables)  # preserve Spice dual-home extras
    column_context    = state.get("column_context") or {}
    state_join_conditions = list(state.get("join_conditions") or [])
    company_code      = state.get("company_code", "")
    connection_id     = state.get("connection_id", "")

    planner_ctx  = state.get("planner_context") or {}
    planner_kb   = planner_ctx.get("kb_results") or {}
    filter_hints = planner_ctx.get("filter_hints") or []
    glossary_hits = state.get("glossary_hits") or []
    resolved_values = state.get("resolved_values") or []

    _log.info(
        "[phase3] state inputs: "
        "grounded_tables=%s | feedback_rules=%d | feedback_examples=%d | "
        "filter_hints=%d | schema_tables=%s | planner_kb_keys=%s",
        grounded_tables,
        len(feedback_rules),
        len(feedback_examples),
        len(filter_hints),
        list(schema.keys()),
        list(planner_kb.keys()),
    )

    # ── Join transfer ────────────────────────────────────────────────────────
    # Proof handoff is only authoritative when a live catalog is available and
    # the join is proved. Coverage tables still flow when the join is unknown.
    raw_join_proofs = state.get("join_proofs")
    proof_handoff_present = raw_join_proofs is not None
    commitments = _try_commitments(state.get("schema_commitments"))
    commitment_catalog = _try_query_schema_catalog(state.get("schema_catalog"))
    proof_set = _try_join_proof_set(raw_join_proofs)
    if commitments:
        grounded_tables = project_grounded_tables(commitments)

    raw_joins = (state.get("kb_agent_result") or {}).get("joins") or []
    planned_joins: list = []
    intermediate_tables: list[str] = []
    join_planning_failed = False
    planning_graph = None
    proof_handoff_ok = (
        proof_handoff_present
        and commitment_catalog is not None
        and proof_set is not None
        and proof_set.status in {"success", "not_needed"}
    )

    if proof_handoff_ok:
        intermediate_tables = [
            commitment.table
            for commitment in commitments
            if commitment.commit_reason == "grow"
        ]
        join_planning_failed = False
        _log.info(
            "[phase3] using commitment proof handoff: tables=%s proofs=%d "
            "status=%s grow_tables=%s",
            grounded_tables,
            len(proof_set.proofs),
            proof_set.status,
            intermediate_tables,
        )
    elif proof_handoff_present:
        spice_federation = False
        if state.get("group_id"):
            try:
                from nlsql.group_grounding import _spice_group_federation_enabled

                spice_federation = bool(_spice_group_federation_enabled())
            except Exception:
                spice_federation = False
        grounded_tables, commitments, proof_set = _drop_unproved_join_extras(
            grounded_tables,
            commitments,
            proof_set,
            commitment_catalog,
            keep_federated_unproved=spice_federation,
        )
        join_planning_failed = False
        _log.info(
            "[phase3] coverage handoff without proved join: tables=%s "
            "catalog=%s proofs=%s spice_federation=%s",
            grounded_tables,
            commitment_catalog is not None,
            None if proof_set is None else proof_set.status,
            spice_federation,
        )
    else:
        _log.info(
            "[phase3] legacy graph planning: grounded_tables=%s raw_joins=%d "
            "company_code=%s connection_id=%s",
            grounded_tables, len(raw_joins), company_code, connection_id,
        )

        try:
            conn_id_int = int(connection_id) if str(connection_id).isdigit() else 0
            governed_graph = None

            if len(grounded_tables) < 2:
                _log.info("[phase3] single-table query — join planning skipped")
            elif company_code and conn_id_int:
                governed_graph = await get_governed_graph(company_code, conn_id_int)
                if governed_graph is not None:
                    _log.info(
                        "[phase3] graph loaded from MySQL cache: nodes=%d edges=%d",
                        governed_graph.graph.number_of_nodes(),
                        governed_graph.graph.number_of_edges(),
                    )
                else:
                    _log.warning(
                        "[phase3] governed graph unavailable "
                        "company=%s conn=%d — join planning will fail closed",
                        company_code, conn_id_int,
                    )
            else:
                _log.warning(
                    "[phase3] missing company_code or connection_id "
                    "— join planning will fail closed (company=%r conn=%r)",
                    company_code, connection_id,
                )

            planning_graph = governed_graph.graph if governed_graph is not None else None

            if len(grounded_tables) >= 2:
                _log.info(
                    "[phase3] running governed join planning for %d tables: %s",
                    len(grounded_tables), grounded_tables,
                )
                plan_result = plan_governed_join_paths(governed_graph, grounded_tables)
                planned_joins = plan_result.planned_joins
                intermediate_tables = plan_result.intermediate_tables
                join_planning_failed = plan_result.planning_failed
                if planned_joins:
                    _log.info(
                        "[phase3] governed planning success: planned_joins=%d intermediate_tables=%s",
                        len(planned_joins), intermediate_tables,
                    )
                else:
                    _log.warning(
                        "[phase3] governed planning returned no approved path status=%s",
                        plan_result.status,
                    )
                if join_planning_failed:
                    _log.warning(
                        "[phase3] join_planning_failed=True for tables=%s — "
                        "validator will receive conflict signal",
                        grounded_tables,
                    )

        except Exception as exc:
            join_planning_failed = len(grounded_tables) >= 2
            planned_joins = []
            intermediate_tables = []
            planning_graph = None
            _log.warning(
                "[phase3] governed graph planning raised exception — failing closed: %s",
                exc, exc_info=True,
            )

    # ── p1_feedback — HIGHEST PRIORITY ───────────────────────────────────────
    glossary_definitions = [
        {"term": hit.get("term"), "definition": hit.get("definition")}
        for hit in glossary_hits
        if hit.get("definition")
    ]
    _log.info(
        "[phase3] building p1_feedback: rules=%d approved_sql_examples=%d filter_hints=%d glossary=%d summary=%s",
        len(feedback_rules), len(feedback_examples), len(filter_hints), len(glossary_definitions),
        bool(feedback_connection_summary),
    )
    if feedback_connection_summary:
        _log.info(
            "[FEEDBACK SUMMARY] phase3 inject connection_summary company=%s connection_id=%s "
            "summary_chars=%d top_k_rules=%d top_k_examples=%d preview=%r",
            company_code,
            connection_id,
            len(feedback_connection_summary),
            len(feedback_rules),
            len(feedback_examples),
            feedback_connection_summary[:200].replace("\n", " "),
        )
    else:
        _log.info(
            "[FEEDBACK SUMMARY] phase3 no connection_summary company=%s connection_id=%s "
            "top_k_rules=%d top_k_examples=%d",
            company_code, connection_id, len(feedback_rules), len(feedback_examples),
        )
    p1_feedback: dict = {
        "rules":        feedback_rules,
        "approved_sql": feedback_examples or None,
        "filter_hints": filter_hints,
        "glossary":     glossary_definitions or None,
        # Long-tail policy for this connection. Prefer top-k rules/examples when
        # they disagree with the summary on the current question.
        "connection_summary": feedback_connection_summary or None,
        "connection_summary_note": (
            "Closest matches for this question are in rules/approved_sql (top-k). "
            "connection_summary covers the rest of this connection's approved feedback. "
            "If they disagree for this question, prefer top-k."
            if feedback_connection_summary else None
        ),
    }
    _log.info(
        "[phase3] p1_feedback complete: rules=%d | approved_sql_examples=%d | filter_hints=%s | summary=%s",
        len(feedback_rules), len(feedback_examples), filter_hints, bool(feedback_connection_summary),
    )

    # ── p2_grounded — tables + schema + columns + join paths ─────────────────
    if proof_handoff_ok:
        assert commitment_catalog is not None
        assert proof_set is not None
        p2_grounded = build_p2_grounded(
            commitments,
            commitment_catalog,
            proof_set,
        )
        schema_extracted = p2_grounded["schema"]
        columns_extracted = p2_grounded["columns"]
        join_paths = p2_grounded["join_paths"]
        schema_tables = list(p2_grounded["tables"])
        grounded_tables = list(p2_grounded["tables"])
    elif proof_handoff_present and commitment_catalog is not None and commitments:
        p2_grounded = build_p2_grounded(
            commitments,
            commitment_catalog,
            proof_set or JoinProofSet(status="unproved_join"),
        )
        schema_extracted = p2_grounded["schema"]
        columns_extracted = p2_grounded["columns"]
        join_paths = p2_grounded["join_paths"]
        schema_tables = list(p2_grounded["tables"])
        grounded_tables = list(p2_grounded["tables"])
        join_planning_failed = False
    elif proof_handoff_present:
        schema_extracted = ""
        columns_extracted = {
            table: [{"name": col} for col in cols]
            for table, cols in (column_context or {}).items()
            if cols and (
                not grounded_tables
                or catalog_ident(table) in {catalog_ident(t) for t in grounded_tables}
            )
        }
        join_paths = []
        schema_tables = list(columns_extracted.keys())
        p2_grounded = {
            "tables": grounded_tables,
            "schema": schema_extracted,
            "columns": columns_extracted,
            "join_paths": join_paths,
            "join_proofs": (
                proof_set.model_dump() if proof_set is not None else raw_join_proofs
            ),
        }
        join_planning_failed = False
    else:
        schema_extracted = _extract_schema(schema)
        # Legacy checkpoints prefer schema-agent metadata, then name-only context.
        columns_extracted = _extract_columns(schema)
        if not columns_extracted and column_context:
            columns_extracted = {
                table: [{"name": col} for col in cols]
                for table, cols in column_context.items()
                if cols
            }
            _log.info(
                "[phase3] columns from column_context fallback: tables=%s",
                list(columns_extracted.keys()),
            )

        # Legacy fallback only. Proof-backed checkpoints use the catalog slice and
        # must not fetch a second schema view that can disagree with grounding.
        if grounded_tables and (not schema_extracted or not columns_extracted):
            conn_id_int = int(connection_id) if str(connection_id).isdigit() else 0
            langchain_db = get_langchain_db(conn_id_int)
            tables_needing_schema = [
                t for t in grounded_tables
                if t not in columns_extracted or not schema_extracted.get(t)
            ]
            if tables_needing_schema and langchain_db is not None:
                try:
                    ddl, ddl_cols = await fetch_live_schema_for_tables(
                        connection_id,
                        tables_needing_schema,
                        langchain_db,
                        state.get("user_id"),
                    )
                    if ddl:
                        for tbl in tables_needing_schema:
                            schema_extracted.setdefault(tbl, ddl)
                    for tbl, cols in ddl_cols.items():
                        if cols and tbl not in columns_extracted:
                            columns_extracted[tbl] = [{"name": col} for col in cols]
                    if ddl_cols:
                        _log.info(
                            "[phase3] schema/columns from live DDL fallback: tables=%s",
                            {t: len(cols) for t, cols in ddl_cols.items()},
                        )
                except Exception as exc:
                    _log.warning("[phase3] live DDL fallback failed: %s", exc)

        allowlist_joins = list(planned_joins)
        if (
            planning_graph is not None
            and not join_planning_failed
            and len(grounded_tables) >= 2
        ):
            expanded = collect_grounded_join_paths(planning_graph, grounded_tables)
            if expanded:
                before = len(allowlist_joins)
                allowlist_joins = merge_join_results(allowlist_joins, expanded)
                _log.info(
                    "[phase3] expanded join allowlist from graph paths: "
                    "planned=%d expanded=%d total=%d",
                    before, len(expanded), len(allowlist_joins),
                )

        join_paths = _extract_join_paths(allowlist_joins)
        join_paths = _prioritize_joins_from_feedback(join_paths, feedback_examples)
        schema_tables = list(schema_extracted.keys())
        p2_grounded = {
            "tables": grounded_tables,
            "schema": schema_extracted,
            "columns": columns_extracted,
            "join_paths": join_paths,
        }

    _log.info(
        "[phase3] building p2_grounded: "
        "tables=%s | schema_tables=%s | column_tables=%s | join_paths=%d",
        grounded_tables,
        schema_tables,
        list(columns_extracted.keys()),
        len(join_paths),
    )

    # Spice dual-home tables (c{id}_*) live in grounding state but not in
    # schema_commitments / live MySQL catalog. Merge them back so SQL gen sees
    # loyalty_tier etc.
    pre_merge_tables = list(p2_grounded.get("tables") or [])
    p2_grounded, grounded_tables = _merge_federated_extras_into_p2(
        p2_grounded,
        grounded_tables=grounding_tables,
        column_context=column_context,
        join_conditions=state_join_conditions,
    )
    columns_extracted = p2_grounded.get("columns") or columns_extracted
    join_paths = p2_grounded.get("join_paths") or join_paths
    schema_tables = list(dict.fromkeys([*schema_tables, *grounded_tables]))
    if len(grounded_tables) > len(pre_merge_tables):
        _log.info(
            "[phase3] merged federated extras into p2: before=%s after=%s join_paths=%d",
            pre_merge_tables,
            grounded_tables,
            len(join_paths),
        )

    if intermediate_tables:
        p2_grounded["intermediate_tables"] = intermediate_tables
        _log.info(
            "[phase3] p2_grounded: intermediate_tables added=%s", intermediate_tables,
        )
    if resolved_values:
        # Authoritative literal substitutions from kb_values entity/value grounding —
        # the question's literal differs from the stored DB value (e.g. "Bengaluru" →
        # "Bangalore"). phase5_sql_gen must use db_value, not question_value, in the SQL.
        p2_grounded["resolved_values"] = resolved_values
        _log.info("[phase3] p2_grounded: resolved_values added=%s", resolved_values)
    if join_planning_failed:
        p2_grounded["join_planning_warning"] = (
            f"No approved join path found for tables: {grounded_tables}. "
            "Relationship is unproved. Join only these grounded tables and known "
            "columns. Prefer identifier, code, or key columns. Do not add tables "
            "or invent free-text predicates."
        )
        _log.warning("[phase3] p2_grounded: join_planning_warning injected")

    _log.info(
        "[phase3] p2_grounded complete: tables=%s join_paths=%d "
        "intermediate=%s join_warning=%s",
        grounded_tables, len(join_paths),
        intermediate_tables, join_planning_failed,
    )

    semantic_layer_consumption: dict[str, Any] = {}
    candidates: list[SchemaCandidate] = []
    for raw in state.get("grounding_candidates") or []:
        try:
            candidates.append(SchemaCandidate.model_validate(raw))
        except Exception:
            continue

    cruft_excluded = list(state.get("cruft_excluded_tables") or [])
    kb_columns: list[Any] = []
    kb_joins: list[Any] = []
    if company_code and grounded_tables and connection_id:
        try:
            from nlsql.agent_core.kb_adapter import KBAdapter

            conn_id = int(connection_id) if str(connection_id).isdigit() else connection_id
            adapter = KBAdapter(connection_id=conn_id)
            kb_columns, kb_joins = await asyncio.gather(
                adapter.get_columns(grounded_tables, company_code, conn_id),
                adapter.get_joins(grounded_tables, company_code, conn_id),
            )
        except Exception as exc:
            _log.warning("[phase3] semantic layer KB fetch failed: %s", exc)

    try:
        p2_grounded, semantic_layer_consumption = apply_semantic_layer_to_p2_grounded(
            p2_grounded,
            candidates=candidates,
            kb_columns=kb_columns,
            kb_joins=kb_joins,
            cruft_excluded=cruft_excluded,
        )
        _log.info("[phase3] semantic layer consumption: %s", semantic_layer_consumption)
    except Exception as exc:
        _log.warning("[phase3] semantic layer enrichment failed: %s", exc)

    # ── p3_planner — KB data from planner_node only ───────────────────────────
    metrics           = planner_kb.get("metrics")           or []
    kpis              = planner_kb.get("kpis")              or []
    business_rules    = planner_kb.get("business_rules")    or []
    constraints       = planner_kb.get("constraints")       or []
    mandatory_filters = planner_kb.get("mandatory_filters") or []
    derived_logic     = planner_kb.get("derived_logic")     or []
    role_mappings     = planner_kb.get("role_mappings")     or []
    flows             = planner_kb.get("flows")             or []

    runtime_metric_binding = dict(state.get("runtime_metric_binding") or {})
    if runtime_metric_binding.get("bound"):
        runtime_metric = {
            "metric_name": runtime_metric_binding.get("metric_name", ""),
            "table": runtime_metric_binding.get("table", ""),
            "column": runtime_metric_binding.get("column", ""),
            "aggregation": runtime_metric_binding.get("aggregation", ""),
            "formula": runtime_metric_binding.get("formula", ""),
            "null_handling": runtime_metric_binding.get("null_handling", "IGNORE"),
            "bound": True,
            "business_context": (
                "The user explicitly selected this metric meaning during clarification. "
                "Apply it for this request."
            ),
        }
        metrics = [
            runtime_metric,
            *[
                metric for metric in metrics
                if not isinstance(metric, dict)
                or str(metric.get("metric_name") or "").lower()
                != str(runtime_metric["metric_name"]).lower()
            ],
        ]

    _log.info(
        "[phase3] building p3_planner: "
        "metrics=%d | kpis=%d | business_rules=%d | constraints=%d | "
        "mandatory_filters=%d | derived_logic=%d | role_mappings=%d | flows=%d",
        len(metrics), len(kpis), len(business_rules), len(constraints),
        len(mandatory_filters), len(derived_logic), len(role_mappings), len(flows),
    )

    p3_planner: dict = {
        "constraints":       constraints,
        "mandatory_filters": mandatory_filters,
        "metrics":           metrics,
        "business_rules":    business_rules,
        "derived_logic":     derived_logic,
        "role_mappings":     role_mappings,
        "flows":             flows,
        "kpis":              kpis,
    }
    _log.info(
        "[phase3] p3_planner complete: "
        "metrics=%s | kpis=%s | business_rules=%s | mandatory_filters=%s",
        [m.get("metric_name") for m in metrics],
        [k.get("kpi_name") for k in kpis],
        [r.get("description", "")[:60] for r in business_rules],
        [f.get("sql_fragment") for f in mandatory_filters],
    )

    # ── p4_intent — query breakdown ──────────────────────────────────────────
    clarification = (intent.get("clarification") or "").strip()

    # Merge planner Q&A notes into clarification so phase4 and phase5 both see them.
    planner_notes = list(state.get("planner_clarification_notes") or [])
    if planner_notes:
        notes_block = "; ".join(planner_notes)
        clarification = f"{clarification}; {notes_block}".lstrip("; ")
    _log.info(
        "[phase3] building p4_intent: metric=%r dimensions=%s filters=%s "
        "complexity=%s time_range=%r clarification=%s",
        intent.get("metric"),
        intent.get("dimensions"),
        intent.get("filters"),
        intent.get("complexity"),
        intent.get("time_range"),
        bool(clarification),
    )

    p4_intent: dict = {
        "metric":       intent.get("metric", ""),
        "dimensions":   intent.get("dimensions") or [],
        "filters":      intent.get("filters")    or [],
        "time_range":   intent.get("time_range", ""),
        "key_entities": intent.get("key_entities") or [],
        "complexity":   intent.get("complexity", "simple"),
        "clarification": clarification or None,
        "dimension_bindings": state.get("runtime_dimension_bindings") or [],
    }
    unbound_slots = _unbound_requirement_slots(state.get("requirement_slots"))
    if unbound_slots:
        p4_intent["unbound_requirement_slots"] = unbound_slots
        _log.info(
            "[phase3] forwarding %d unbound requirement slot(s) as SQL hints",
            len(unbound_slots),
        )
    if clarification:
        p4_intent["clarification_override"] = (
            f"CLARIFICATION OVERRIDE: User clarified: \"{clarification}\". "
            "This OVERRIDES Metric and Filters if they conflict. "
            "Generate SQL based on this clarification."
        )
        _log.info("[phase3] clarification override injected: %r", clarification)

    _log.info("[phase3] p4_intent complete: %s", json.dumps(p4_intent, default=str))

    # ── Final assembled JSON ──────────────────────────────────────────────────
    assembled_context = {
        "priority_order": [
            "feedback_rules",
            "approved_sql",
            "glossary",
            "query_intent",
            "unbound_requirement_slots",
            "grounded_tables",
            "schema",
            "columns",
            "join_paths",
            "constraints",
            "mandatory_filters",
            "metrics",
            "business_rules",
            "derived_logic",
            "role_mappings",
            "flows",
            "kpis",
        ],
        "note": (
            "Items listed top-to-bottom in priority_order — feedback_rules + approved_sql "
            "have HIGHEST override priority. Use ONLY tables/columns/schema from grounded sections. "
            "Apply ALL mandatory_filters and constraints. "
            "If p2_grounded.resolved_values is present, use each entry's db_value (not "
            "question_value) as the literal in WHERE clauses for that table.column — it is the "
            "actual stored value, corrected from the question's wording."
        ),
        "p1_feedback": p1_feedback,
        "p4_intent":   p4_intent,
        "p2_grounded": p2_grounded,
        "p3_planner":  p3_planner,
        "semantic_layer_consumption": semantic_layer_consumption,
    }

    _log.info(
        "[phase3] ══ COMPLETE ══ assembled_context summary: "
        "p1(rules=%d approved_sql=%s filter_hints=%d) | "
        "p2(tables=%s schema=%d col_tables=%d join_paths=%d intermediate=%s) | "
        "p3(metrics=%d kpis=%d biz_rules=%d constraints=%d mand_filters=%d derived=%d role=%d flows=%d) | "
        "p4(metric=%r complexity=%s clarification=%s)",
        len(feedback_rules), len(feedback_examples), len(filter_hints),
        grounded_tables, len(schema_tables), len(columns_extracted),
        len(join_paths), intermediate_tables,
        len(metrics), len(kpis), len(business_rules), len(constraints),
        len(mandatory_filters), len(derived_logic), len(role_mappings), len(flows),
        intent.get("metric"), intent.get("complexity"), bool(clarification),
    )

    _tables_label = ", ".join(str(t) for t in (grounded_tables or [])[:4])
    _phase3_msg = (
        f"Gathered schema, {len(metrics)} metrics, {len(business_rules)} business rules, "
        f"and {len(mandatory_filters)} mandatory filters for {_tables_label or 'your tables'}."
    )
    await narrate_step("phase3", _phase3_msg)
    await adispatch_custom_event("phase3_complete", {
        "p1_rules_count":       len(feedback_rules),
        "p1_approved_sql_count": len(feedback_examples),
        "p1_filter_hints":      len(filter_hints),
        "p2_tables":            grounded_tables,
        "p2_join_paths":        len(join_paths),
        "p2_intermediate":      intermediate_tables,
        "p3_metrics":           len(metrics),
        "p3_mandatory_filters": len(mandatory_filters),
        "p3_business_rules":    len(business_rules),
        "p4_complexity":        intent.get("complexity", "simple"),
        "join_planning_failed": join_planning_failed,
        "message":              _phase3_msg,
        "checklist_coverage":   "1/1",
    })

    payload = {
        "assembled_context":    assembled_context,
        "semantic_layer_consumption": semantic_layer_consumption,
        "intermediate_tables":  intermediate_tables,
        "join_planning_failed": join_planning_failed,
        "grounded_tables":      grounded_tables,
        # This is a fresh assembly from the current grounding/planner cycle;
        # Phase 4 must validate it rather than inherit prior-cycle gap text.
        "context_gaps":         [],
        "context_conflicts":    [],
        "gap_fill_instructions": "",
    }
    if proof_handoff_present:
        if proof_set is not None:
            payload["join_proofs"] = proof_set.model_dump()
        if commitments:
            payload["schema_commitments"] = [
                item.model_dump() for item in commitments
            ]
        payload["commitment_status"] = (
            "unproved_join"
            if proof_set is not None and proof_set.status == "unproved_join"
            else "success"
        )
    return payload
