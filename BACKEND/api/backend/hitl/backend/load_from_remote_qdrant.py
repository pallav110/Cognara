"""
Load records from Qdrant (10.0.2.172:6333) and save to SQLite
Maps Qdrant structure to 11-agent HITL schema
"""
import sys
import os

if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')

from qdrant_service import get_qdrant_client, BATCH_SIZE
from hitl_database import SessionLocal, Base, engine
from hitl_models import (
    Agent1Table, Agent2Column, Agent3Join, Agent4Constraint,
    Agent5Metric, Agent6DerivedLogic, Agent7BusinessRule,
    Agent8RoleMapping, Agent9Flow, Agent10KPI
)
from datetime import datetime, timezone
import uuid

# Mapping from sourceagent to SQLAlchemy model
AGENT_MODEL_MAP = {
    "agent1": Agent1Table,
    "agent2": Agent2Column,
    "agent3": Agent3Join,
    "agent4": Agent4Constraint,
    "agent5": Agent5Metric,
    "agent6": Agent6DerivedLogic,
    "agent7": Agent7BusinessRule,
    "agent8": Agent8RoleMapping,
    "agent9": Agent9Flow,
    "agent10": Agent10KPI,
}

def extract_embedding_text(payload):
    """
    Build a meaningful embedding text from Qdrant payload fields.
    Used as fallback when the pipeline-generated embeddingtext is absent.
    Generates per-agent-type business prose rather than a raw dict dump.
    """
    sd = payload.get("structureddata", {}) or {}
    agent = payload.get("sourceagent", "")
    record_type = payload.get("type", "")

    # 1. Prefer pipeline-generated prose fields
    for key in ("embeddingtext", "embedding_text", "description", "business_purpose"):
        v = payload.get(key) or (sd.get(key) if isinstance(sd, dict) else None)
        if v and len(str(v)) > 20 and not str(v).startswith("{") and not str(v).startswith("{'"):
            return str(v)

    if not isinstance(sd, dict):
        return str(payload)[:300]

    # 2. Per-agent-type deterministic prose
    # agent1 — tables
    if agent == "agent1" or record_type == "table":
        tname = sd.get("tablename") or sd.get("table_name") or sd.get("table", "unknown")
        ttype = sd.get("tabletype") or sd.get("table_type", "")
        purpose = sd.get("business_purpose", "")
        aliases = sd.get("possible_aliases") or []
        base = f"{tname} table"
        if ttype: base += f" ({ttype})"
        if purpose: base += f". {purpose}"
        if aliases: base += f". Also known as: {', '.join(aliases[:4])}"
        return base

    # agent2 — columns
    if agent == "agent2" or record_type == "column":
        tbl = sd.get("table", "")
        col = sd.get("column", "")
        dtype = sd.get("datatype", "")
        role = sd.get("role", "")
        meaning = sd.get("business_meaning") or sd.get("semantic_label", "")
        base = f"{tbl}.{col}" if tbl and col else (col or tbl or "column")
        if dtype: base += f" ({dtype})"
        if role: base += f" — {role}"
        if meaning: base += f". {meaning}"
        return base

    # agent3 — joins / relationships
    if agent == "agent3" or record_type == "join":
        lt = sd.get("left_table", "")
        lc = sd.get("left_column", "")
        rt = sd.get("right_table", "")
        rc = sd.get("right_column", "")
        jtype = sd.get("jointype") or sd.get("join_type", "INNER")
        etype = sd.get("edgetype") or sd.get("edge_type", "")
        reason = sd.get("reason", "")
        base = f"{lt} {jtype} JOIN {rt} ON {lt}.{lc} = {rt}.{rc}"
        if etype: base += f" ({etype.lower()} relationship)"
        if reason: base += f". {reason}"
        return base

    # agent4 — constraints
    if agent == "agent4" or record_type == "constraint":
        tbl = sd.get("table", "")
        col = sd.get("column", "")
        op = sd.get("operator", "")
        vals = sd.get("values", [])
        desc = sd.get("description", "")
        base = f"{tbl}.{col} {op}" if op else f"{tbl}.{col}"
        if vals: base += f" {vals}"
        if desc: base += f" — {desc}"
        return base

    # agent5 — metrics
    if agent == "agent5" or record_type == "metric":
        name = sd.get("metric_name", "metric")
        agg = sd.get("aggregation", "")
        tbl = sd.get("table", "")
        col = sd.get("column", "")
        desc = sd.get("description", "")
        formula = sd.get("formula", "")
        base = f"{name}"
        if agg and tbl and col: base += f": {agg}({tbl}.{col})"
        if formula: base += f" — formula: {formula[:80]}"
        if desc: base += f". {desc}"
        return base

    # agent6 — derived logic
    if agent == "agent6" or record_type == "derived_logic":
        desc = sd.get("description", "")
        out = sd.get("output_column", "")
        sql = sd.get("sql_case_when") or sd.get("formula", "")
        base = desc or "derived logic"
        if out: base += f" → {out}"
        if sql: base += f". Expression: {sql[:80]}"
        return base

    # agent7 — business rules
    if agent == "agent7" or record_type == "business_rule":
        rid = sd.get("rule_id", "")
        rtype = sd.get("rule_type", "")
        desc = sd.get("description", "")
        tables = sd.get("affected_tables", [])
        base = rid or "business rule"
        if rtype: base += f" ({rtype})"
        if desc: base += f": {desc}"
        if tables: base += f". Affects: {', '.join(tables[:3])}"
        return base

    # agent8 — role mappings
    if agent == "agent8" or record_type == "role_mapping":
        role = sd.get("role_name") or sd.get("role", "role")
        desc = sd.get("description", "")
        resp = sd.get("responsibilities", "")
        base = f"Role: {role}"
        if desc: base += f". {desc}"
        if resp: base += f" Responsibilities: {str(resp)[:80]}"
        return base

    # agent9 — flows
    if agent == "agent9" or record_type == "flow":
        fname = sd.get("flow_name") or sd.get("name", "flow")
        desc = sd.get("description", "")
        stages = sd.get("stages", [])
        ctx = sd.get("business_context", "")
        base = fname
        if desc: base += f": {desc}"
        if stages: base += f". {len(stages)} stages"
        if ctx: base += f". {ctx}"
        return base

    # agent10 — KPIs
    if agent == "agent10" or record_type == "kpi":
        kname = sd.get("kpi_name") or sd.get("metric_name", "KPI")
        desc = sd.get("description", "")
        formula = sd.get("formula", "")
        impact = sd.get("business_impact", "")
        base = f"KPI: {kname}"
        if desc: base += f". {desc}"
        if formula: base += f" — formula: {formula[:80]}"
        if impact: base += f". Impact: {impact[:80]}"
        return base

    # fallback — use any text field found
    for key in ("metric_name", "kpi_name", "flow_name", "rule_id", "role_name",
                "pattern_name", "tablename", "table_name"):
        if sd.get(key):
            return f"{record_type or agent}: {sd[key]}"

    return f"{record_type or agent} record"

def map_to_agent_record(payload, agent_model):
    """Map Qdrant payload to agent-specific SQLite record"""
    record_id = payload.get("id", str(uuid.uuid4()))
    sd = payload.get("structureddata", {}) or {}
    confidence = payload.get("confidence", 0.75)

    # Universal fields present in every Qdrant payload
    base_data = {
        "id": record_id,
        "record_type": payload.get("type"),
        "source_agent": payload.get("sourceagent"),
        "status": payload.get("status", "accepted"),
        "company_code": payload.get("company_code"),
        # Metadata
        "tags": payload.get("tags", []),
        "tables_meta": payload.get("tables", []),
        "columns_meta": payload.get("columns", []),
        # Universal provenance fields
        "embeddingtext": payload.get("embeddingtext", ""),
        "createdat": payload.get("createdat", ""),
        "error": payload.get("error"),
        "inputhash": payload.get("inputhash", ""),
        "fallbackused": payload.get("fallbackused", False),
        "reviewrequired": payload.get("reviewrequired", False),
        "canonicalkey": payload.get("canonicalkey"),
        "validatedby": payload.get("validatedby"),
        "rejectionreason": payload.get("rejectionreason"),
        "reviewreason": payload.get("reviewreason"),
        "origin": payload.get("origin"),
        "evidence": payload.get("evidence", []),
        # Full raw structureddata blob — zero data loss guarantee
        "structureddata": sd,
        # embedding_text: best-effort from structureddata (original embeddingtext above)
        "embedding_text": payload.get("embeddingtext") or extract_embedding_text(payload),
        "confidence": confidence,
        "embed_status": "completed",
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }

    if not isinstance(sd, dict):
        return base_data

    # Agent 1 — Tables
    if agent_model == Agent1Table:
        annotations = sd.get("annotations", {}) or {}
        base_data.update({
            "tablename": sd.get("tablename") or sd.get("table_name") or sd.get("table", "unknown"),
            "schema_name": sd.get("schema"),
            "full_name": sd.get("full_name"),
            "columns_raw": sd.get("columns", []),
            "primarykey": sd.get("primarykey") or sd.get("primary_key", []),
            "foreignkeys": sd.get("foreignkeys") or sd.get("foreign_keys", []),
            "tabletype": sd.get("tabletype") or sd.get("table_type"),
            "hasstatuscolumn": sd.get("has_status_column", False),
            "hastimecolumns": sd.get("has_timestamp", False),
            "business_purpose": sd.get("business_purpose") or annotations.get("businesspurpose"),
            "description": sd.get("description"),
            "annotations": annotations,
            "possible_aliases": annotations.get("possiblealiases", []),
            "domain": annotations.get("domain"),
        })

    # Agent 2 — Columns
    elif agent_model == Agent2Column:
        base_data.update({
            "column_id": sd.get("column_id"),
            "table": sd.get("table", "unknown"),
            "column": sd.get("column", "unknown"),
            "datatype": sd.get("datatype"),
            "role": sd.get("role"),
            "aggregation": sd.get("aggregation", "NONE"),
            "nullable": sd.get("nullable", True),
            "nullhandling": sd.get("null_handling", "STRICT"),
            "is_primary": sd.get("is_primary", False),
            "is_foreign": sd.get("is_foreign", False),
            "is_identifier": sd.get("is_identifier", False),
            "is_metric": sd.get("is_metric", False),
            "is_temporal": sd.get("is_temporal", False),
            "is_soft_delete": sd.get("is_soft_delete", False),
            "is_status_flag": sd.get("is_status_flag", False),
            "semantic_label": sd.get("semantic_label"),
            "business_meaning": sd.get("business_meaning"),
            "possible_roles": sd.get("possible_roles", []),
        })

    # Agent 3 — Joins
    elif agent_model == Agent3Join:
        base_data.update({
            "left_table": sd.get("left_table", "unknown"),
            "left_column": sd.get("left_column", "unknown"),
            "right_table": sd.get("right_table", "unknown"),
            "right_column": sd.get("right_column", "unknown"),
            "jointype": sd.get("jointype") or sd.get("join_type", "INNER"),
            "joinsql": sd.get("joinsql") or sd.get("join_sql"),
            "origin": sd.get("origin"),
            "edgetype": sd.get("edgetype") or sd.get("edge_type"),
            "column_pair_id": sd.get("column_pair_id"),
            "reason": sd.get("reason"),
            "flagged_for_review": sd.get("flagged_for_review", False),
            "confidence": sd.get("confidence", confidence),
        })

    # Agent 4 — Constraints
    elif agent_model == Agent4Constraint:
        base_data.update({
            "table": sd.get("table", "unknown"),
            "column": sd.get("column", "unknown"),
            "column_id": sd.get("column_id"),
            "operator": sd.get("operator"),
            "values": sd.get("values", []),
            "sql_fragment": sd.get("sql_fragment"),
            "description": sd.get("description"),
            "business_impact": sd.get("business_impact"),
            "is_mandatory_filter": sd.get("is_mandatory_filter", False),
            "primary_entity": sd.get("primary_entity"),
            "requires_join_table": sd.get("requires_join_table"),
            "requires_join_condition": sd.get("requires_join_condition"),
        })

    # Agent 5 — Metrics
    elif agent_model == Agent5Metric:
        base_data.update({
            "metric_name": sd.get("metric_name", "unknown"),
            "description": sd.get("description"),
            "table": sd.get("table", "unknown"),
            "column": sd.get("column", "unknown"),
            "column_id": sd.get("column_id"),
            "aggregation": sd.get("aggregation", "SUM"),
            "formula": sd.get("formula"),
            "null_handling": sd.get("null_handling", "STRICT"),
            "business_context": sd.get("business_context"),
            "conflict_flag": sd.get("conflict_flag", False),
        })

    # Agent 6 — Derived Logic
    elif agent_model == Agent6DerivedLogic:
        base_data.update({
            "logic_id": sd.get("logic_id") or sd.get("id"),
            "description": sd.get("description"),
            "sql_case_when": sd.get("sql_case_when") or sd.get("formula"),
            "affected_columns": sd.get("affected_columns", []),
            "output_column": sd.get("output_column"),
            "unresolved_references": sd.get("unresolved_references", []),
            "business_rationale": sd.get("business_rationale"),
            "has_unresolved": bool(sd.get("unresolved_references")),
        })

    # Agent 7 — Business Rules
    elif agent_model == Agent7BusinessRule:
        base_data.update({
            "rule_id": sd.get("rule_id") or sd.get("id"),
            "rule_type": sd.get("rule_type", "VALIDATION"),
            "description": sd.get("description"),
            "sql_hint": sd.get("sql_hint") or sd.get("condition"),
            "affected_tables": sd.get("affected_tables", []),
            "affected_columns": sd.get("affected_columns", []),
            "enforcement_mechanism": sd.get("enforcement_mechanism"),
            "business_impact": sd.get("business_impact"),
            "organizational_context": sd.get("organizational_context"),
            "unknown_tables": sd.get("unknown_tables", []),
            "unknown_columns": sd.get("unknown_columns", []),
            "has_schema_binding": sd.get("has_schema_binding", False),
        })

    # Agent 8 — Role Mappings
    elif agent_model == Agent8RoleMapping:
        base_data.update({
            "role_name": sd.get("role_name") or sd.get("role", "unknown"),
            "description": sd.get("description"),
            "table": sd.get("table"),
            "column": sd.get("column"),
            "column_id": sd.get("column_id"),
            "match_type": sd.get("match_type"),
            "organizational_context": sd.get("organizational_context"),
            "responsibilities": sd.get("responsibilities"),
        })

    # Agent 9 — Flows
    elif agent_model == Agent9Flow:
        stages = sd.get("stages", [])
        base_data.update({
            "flow_name": sd.get("flow_name") or sd.get("name", "unknown"),
            "description": sd.get("description"),
            "stages": stages,
            "stage_count": len(stages),
            "terminal_states": sd.get("terminal_states", []),
            "primary_table": sd.get("primary_table"),
            "status_column": sd.get("status_column"),
            "business_context": sd.get("business_context"),
            "has_schema_binding": sd.get("has_schema_binding", False),
        })

    # Agent 10 — KPIs
    elif agent_model == Agent10KPI:
        kpi_name = (
            sd.get("kpi_name") or sd.get("metric_name") or
            sd.get("name") or f"KPI-{record_id}"
        )
        base_data.update({
            "kpi_name": kpi_name,
            "description": sd.get("description"),
            "formula": sd.get("formula"),
            "table_context": sd.get("table_context"),
            "dependencies": sd.get("dependencies", []),
            "unresolved_dependencies": sd.get("unresolved_dependencies", []),
            "unresolved_columns": sd.get("unresolved_columns", []),
            "business_impact": sd.get("business_impact"),
            "has_unresolved": sd.get("has_unresolved", False),
        })

    return base_data

def load_from_qdrant(company_code: str = ""):
    """Load all records from Qdrant and save to SQLite"""
    print("\n" + "=" * 70)
    print("LOADING FROM QDRANT (10.0.2.172:6333) TO SQLITE")
    print("=" * 70)

    if not company_code:
        raise ValueError("company_code is required to determine the KB collection")

    # Connect to Qdrant
    client, mode = get_qdrant_client()
    print(f"\n[Connected] Mode: {mode}")

    # Create SQLite session
    db = SessionLocal()

    try:
        # Clear existing data
        print("\n[Clearing existing SQLite data]")
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        print("  Tables recreated")

        # Get collections
        collections = client.get_collections()

        total_inserted = 0
        total_skipped = 0
        id_counter = {}  # Track ID occurrences to make duplicates unique

        # Focus on main knowledge base (per-company collection)
        main_collection = f"knowledge_base_{company_code}"

        if main_collection not in [c.name for c in collections.collections]:
            print(f"\n[Error] Collection '{main_collection}' not found")
            return

        print(f"\n[Processing] {main_collection}")

        # Scroll through all records
        next_offset = None
        batch_num = 0

        while True:
            batch_num += 1
            print(f"\n  [Batch {batch_num}] Fetching...")

            points, next_offset = client.scroll(
                collection_name=main_collection,
                limit=BATCH_SIZE,
                with_payload=True,
                with_vectors=False,
                offset=next_offset
            )

            if not points:
                break

            print(f"    Got {len(points)} records")

            # Group by sourceagent - NO DUPLICATE SKIPPING, fetch as-is
            agent_groups = {}
            for point in points:
                source_agent = point.payload.get("sourceagent", "agent10")

                if source_agent not in agent_groups:
                    agent_groups[source_agent] = []
                agent_groups[source_agent].append(point.payload)

            # Process each agent group
            for agent_name, payloads in agent_groups.items():
                model = AGENT_MODEL_MAP.get(agent_name)

                if not model:
                    print(f"    [Skip] Unknown agent: {agent_name}")
                    total_skipped += len(payloads)
                    continue

                for payload in payloads:
                    try:
                        record_data = map_to_agent_record(payload, model)
                        original_id = record_data["id"]

                        # Make ID unique if duplicate exists (fetch as-is, but make unique for SQLite)
                        if original_id in id_counter:
                            id_counter[original_id] += 1
                            record_data["id"] = f"{original_id}_dup{id_counter[original_id]}"
                        else:
                            id_counter[original_id] = 0

                        record = model(**record_data)
                        db.add(record)
                        total_inserted += 1
                    except Exception as e:
                        print(f"    [Error] {payload.get('id')}: {e}")
                        total_skipped += 1

            db.commit()
            print(f"    [Progress] Inserted: {total_inserted}, Skipped: {total_skipped}")

            if not next_offset:
                break

        print(f"\n{'=' * 70}")
        print(f"[COMPLETED]")
        print(f"  Total inserted: {total_inserted}")
        print(f"  Total skipped: {total_skipped}")
        print(f"{'=' * 70}")

    except Exception as e:
        print(f"\n[FAILED] Error: {e}")
        import traceback
        traceback.print_exc()
    finally:
        db.close()

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python load_from_remote_qdrant.py <company_code>")
        sys.exit(1)
    load_from_qdrant(company_code=sys.argv[1])
