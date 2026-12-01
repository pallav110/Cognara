"""Tests for Agent 12 — Deterministic Validation Authority"""
import asyncio
import pytest

from knowledge_base.agents.agent12_validation import agent12_validation


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _base_tables():
    return [
        {"table_name": "orders", "schema": "", "full_name": "orders",
         "columns": [], "primary_key": ["id"], "foreign_keys": [],
         "has_timestamp": True, "has_status_column": False, "table_type": "transactional"},
        {"table_name": "customers", "schema": "", "full_name": "customers",
         "columns": [], "primary_key": ["id"], "foreign_keys": [],
         "has_timestamp": False, "has_status_column": False, "table_type": "dimensional"},
    ]


def _base_columns():
    return [
        {"column_id": "orders.id", "type": "column", "table": "orders", "column": "id",
         "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False,
         "is_identifier": True, "is_metric": False, "is_temporal": False,
         "aggregation": "NONE", "null_handling": "STRICT", "source_agent": "agent2",
         "embedding_text": "column: orders.id", "flagged_for_review": False, "confidence": 0.95},
        {"column_id": "orders.customer_id", "type": "column", "table": "orders", "column": "customer_id",
         "datatype": "int", "nullable": True, "is_primary": False, "is_foreign": True,
         "is_identifier": True, "is_metric": False, "is_temporal": False,
         "aggregation": "NONE", "null_handling": "COALESCE", "source_agent": "agent2",
         "embedding_text": "column: orders.customer_id", "flagged_for_review": False, "confidence": 0.90},
        {"column_id": "customers.id", "type": "column", "table": "customers", "column": "id",
         "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False,
         "is_identifier": True, "is_metric": False, "is_temporal": False,
         "aggregation": "NONE", "null_handling": "STRICT", "source_agent": "agent2",
         "embedding_text": "column: customers.id", "flagged_for_review": False, "confidence": 0.95},
    ]


def _make_join(left_table, left_column, right_table, right_column,
               origin="ddl", confidence=0.95, flagged=False, embedding_suffix=""):
    """Helper: build a join record using Agent 3's field naming convention."""
    return {
        "type": "join",
        "source_agent": "agent3",
        "left_table": left_table,
        "left_column": left_column,
        "right_table": right_table,
        "right_column": right_column,
        "join_type": "INNER",
        "join_sql": f"{left_table}.{left_column} = {right_table}.{right_column}",
        "origin": origin,
        "edge_type": "FK" if origin == "ddl" else "INFERRED",
        "weight": 1 if origin == "ddl" else 2,
        "confidence": confidence,
        "column_pair_id": f"{left_table}.{left_column}={right_table}.{right_column}",
        "embedding_text": f"{left_table} joins {right_table}{embedding_suffix}",
        "flagged_for_review": flagged,
        "validated": True,
    }


def _make_state(**kwargs):
    base = {
        "tables": _base_tables(),
        "columns": _base_columns(),
        # Agent 12 reads relationships_all (Agent 3D output), falls back to relationships
        "relationships_all": [],
        "constraints": [],
        "metrics": [],
        "derivedlogic": [],
        "businessrules": [],
        "rolemappings": [],
        "flows": [],
        "kpis": [],
        "querypatterns": [],
    }
    base.update(kwargs)
    return base


# ---------------------------------------------------------------------------
# Tests — basic flow
# ---------------------------------------------------------------------------

def test_empty_state_produces_empty_kb():
    state = _make_state(tables=[], columns=[])
    result = asyncio.run(agent12_validation(state))
    assert result["knowledgebase"] == []
    assert result["issueslog"] == []


def test_valid_columns_accepted():
    state = _make_state()
    result = asyncio.run(agent12_validation(state))
    kb = result["knowledgebase"]
    col_records = [r for r in kb if r.get("type") == "column"]
    assert len(col_records) == 3


def test_table_records_included():
    state = _make_state()
    result = asyncio.run(agent12_validation(state))
    table_records = [r for r in result["knowledgebase"] if r.get("type") == "table"]
    assert len(table_records) == 2


def test_relationships_validated_written():
    """Agent 12 must write relationships_validated for build_final_graph."""
    join = _make_join("orders", "customer_id", "customers", "id")
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    assert "relationships_validated" in result
    assert all(r["type"] == "join" for r in result["relationships_validated"])


# ---------------------------------------------------------------------------
# Tests — schema validation (using correct Agent 3 field names)
# ---------------------------------------------------------------------------

def test_join_with_missing_table_rejected():
    join = _make_join("orders", "customer_id", "nonexistent_table", "id")
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    rejected = result["issueslog"]
    join_rejected = [r for r in rejected if r.get("type") == "join"]
    assert len(join_rejected) == 1
    assert "not found in schema" in join_rejected[0]["_validation_error"]


def test_valid_join_accepted():
    join = _make_join("orders", "customer_id", "customers", "id")
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    kb_joins = [r for r in result["knowledgebase"] if r.get("type") == "join"]
    assert len(kb_joins) == 1


def test_valid_join_in_relationships_validated():
    """Accepted joins must appear in relationships_validated for graph builder."""
    join = _make_join("orders", "customer_id", "customers", "id")
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    assert len(result["relationships_validated"]) == 1
    assert result["relationships_validated"][0]["left_table"] == "orders"


def test_self_join_goes_to_review():
    # Self-join: same table on both sides — should still validate as a schema pass
    # (self-joins are not categorically rejected; the schema check passes for same-table refs)
    join = _make_join("orders", "id", "orders", "id",
                      origin="ddl", confidence=0.90)
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    kb_joins = [r for r in result["knowledgebase"] if r.get("type") == "join"]
    assert len(kb_joins) == 1


def test_join_with_missing_column_rejected():
    """Column exists in table list but not in column catalog — should be rejected."""
    join = _make_join("orders", "nonexistent_col", "customers", "id")
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    rejected = [r for r in result["issueslog"] if r.get("type") == "join"]
    assert len(rejected) == 1
    assert "not found in schema" in rejected[0]["_validation_error"]


# ---------------------------------------------------------------------------
# Tests — confidence threshold
# ---------------------------------------------------------------------------

def test_low_confidence_metric_accepted_by_schema_validation():
    # Confidence thresholds are enforced at the extraction agent level (agent5),
    # not by Agent 12 — Agent 12 only does schema validation. An unbound metric
    # with a confidence below 0.65 still passes schema validation here.
    state = _make_state(metrics=[{
        "type": "metric",
        "source_agent": "agent5",
        "metric_name": "total_revenue",
        "description": "sum of revenue",
        "table": "orders",
        "column": "amount",
        "column_id": None,   # unbound — no column_id set, so schema check passes
        "aggregation": "SUM",
        "formula": None,
        "null_handling": "COALESCE",
        "bound": False,
        "unbound": True,
        "conflict_flag": False,
        "confidence": 0.40,  # below agent5 threshold of 0.65 — flagged there, not here
        "embedding_text": "metric: total_revenue",
        "flagged_for_review": True,
    }])
    result = asyncio.run(agent12_validation(state))
    accepted = [r for r in result["knowledgebase"] if r.get("type") == "metric"]
    assert len(accepted) == 1


def test_low_confidence_join_accepted_by_schema_validation():
    """Join below agent3 threshold (0.80) — flagged for review at extraction, but
    Agent 12 schema validation passes because all refs exist."""
    join = _make_join("orders", "customer_id", "customers", "id",
                      origin="llmparser", confidence=0.50)
    state = _make_state(relationships_all=[join])
    result = asyncio.run(agent12_validation(state))
    accepted = [r for r in result["knowledgebase"] if r.get("type") == "join"]
    assert len(accepted) == 1


# ---------------------------------------------------------------------------
# Tests — deduplication
# ---------------------------------------------------------------------------

def test_duplicate_records_deduplicated():
    # Agent 12 dedups by record id/inputhash (LangGraph double-routing guard).
    # Records without an id are kept unconditionally.
    col = dict(_base_columns()[0])
    col["id"] = "a2-001"  # give the record a stable id so dedup can key on it
    state = _make_state(columns=[col, col, col])  # same record 3 times
    result = asyncio.run(agent12_validation(state))
    col_records = [r for r in result["knowledgebase"] if r.get("type") == "column"
                   and r.get("column_id") == "orders.id"]
    assert len(col_records) == 1


# ---------------------------------------------------------------------------
# Tests — relationship conflict resolution
# ---------------------------------------------------------------------------

def test_ddl_edge_and_inferred_edge_both_validated():
    """Both DDL and inferred edges for the same column pair pass schema validation
    when all references exist. Edge conflict resolution (DDL-wins) is now handled
    downstream in the staging service, not in Agent 12."""
    ddl_join = _make_join("orders", "customer_id", "customers", "id",
                          origin="ddl", confidence=0.95,
                          embedding_suffix=" DDL")
    inferred_join = _make_join("orders", "customer_id", "customers", "id",
                               origin="llmparser", confidence=0.75,
                               embedding_suffix=" INFERRED")
    state = _make_state(relationships_all=[ddl_join, inferred_join])
    result = asyncio.run(agent12_validation(state))
    kb_joins = [r for r in result["knowledgebase"] if r.get("type") == "join"]
    assert len(kb_joins) == 2
    assert all(r["type"] == "join" for r in result["relationships_validated"])


def test_heuristic_edge_and_semantic_edge_both_validated():
    """Heuristic and semantic edges for the same column pair both pass Agent 12
    schema validation; conflict resolution by priority is a staging-time concern."""
    heuristic_join = _make_join("orders", "customer_id", "customers", "id",
                                origin="heuristic", confidence=0.85,
                                embedding_suffix=" heuristic")
    semantic_join = _make_join("orders", "customer_id", "customers", "id",
                               origin="agent", confidence=0.90,
                               embedding_suffix=" semantic")
    state = _make_state(relationships_all=[heuristic_join, semantic_join])
    result = asyncio.run(agent12_validation(state))
    kb_joins = [r for r in result["knowledgebase"] if r.get("type") == "join"]
    assert len(kb_joins) == 2


# ---------------------------------------------------------------------------
# Tests — validation summary
# ---------------------------------------------------------------------------

def test_validation_summary_counts_correct():
    # Agent 12 splits records into knowledgebase (accepted) vs issueslog (schema-rejected).
    # State has 2 tables + 3 columns + 2 joins = 7 records; 1 join is rejected.
    join = _make_join("orders", "customer_id", "customers", "id")
    bad_join = _make_join("orders", "customer_id", "nonexistent_table", "id")
    state = _make_state(relationships_all=[join, bad_join])
    result = asyncio.run(agent12_validation(state))
    accepted = len(result["knowledgebase"])
    rejected = len(result["issueslog"])
    total = accepted + rejected
    assert total == 7
    assert rejected == 1
