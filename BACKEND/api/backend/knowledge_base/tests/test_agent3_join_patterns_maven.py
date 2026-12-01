"""Agent 3 Pattern 1 / 3 extraction — Maven ERP spot checks."""
from __future__ import annotations

import os

import pytest

from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
from knowledge_base.agents.agent2_columns import agent2a_column_profiler
from knowledge_base.agents.agent3_relationships import (
    _make_pair_id,
    agent3b_heuristic_relation_generator,
)

DDL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "inputs",
    "ddl",
    "mavenerp.txt",
)


@pytest.fixture(scope="module")
def maven_schema():
    with open(DDL_PATH, "r", encoding="utf-8") as f:
        ddl = f.read()
    tables = parse_tables_from_ddl(ddl)
    state = agent2a_column_profiler({"tables": tables})
    return state["tables"], state["columns"]


def _run_3b(tables, columns):
    return agent3b_heuristic_relation_generator({
        "tables": tables,
        "columns": columns,
        "relationships": [],
    })


def _has_edge(candidates, lt, lc, rt, rc):
    pid = _make_pair_id(lt, lc, rt, rc)
    return any(c.get("column_pair_id") == pid for c in candidates)


@pytest.mark.parametrize(
    "lt, lc, rt, rc",
    [
        ("oim_jobs", "status_fk", "status", "status_id"),
        ("proposals", "group_fk", "groups", "group_id"),
        ("invoices", "job_fk", "oim_jobs", "job_id"),
        ("oim_jobs", "proposal_fk", "proposals", "proposal_id"),
        ("proposal_items", "product_fk", "products", "product_id"),
    ],
)
def test_maven_pattern1_golden_edges(maven_schema, lt, lc, rt, rc):
    tables, columns = maven_schema
    state = _run_3b(tables, columns)
    cands = state["relationship_candidates"]
    assert _has_edge(cands, lt, lc, rt, rc), f"Missing P1 {lt}.{lc} -> {rt}.{rc}"
    match = next(
        c for c in cands
        if c.get("column_pair_id") == _make_pair_id(lt, lc, rt, rc)
    )
    assert match.get("join_pattern") == "direct_key"


def test_maven_pattern3_proposal_items_sibling(maven_schema):
    tables, columns = maven_schema
    state = _run_3b(tables, columns)
    cands = state["relationship_candidates"]
    assert _has_edge(cands, "oim_jobs", "proposal_fk", "proposal_items", "proposal_fk")
    p3 = next(
        c for c in cands
        if c.get("column_pair_id")
        == _make_pair_id("oim_jobs", "proposal_fk", "proposal_items", "proposal_fk")
    )
    assert p3.get("join_pattern") == "shared_pointer"


def test_maven_pattern3_status_log_sibling(maven_schema):
    tables, columns = maven_schema
    state = _run_3b(tables, columns)
    cands = state["relationship_candidates"]
    assert _has_edge(cands, "module_status_logs", "status_fk", "oim_jobs", "status_fk")


def test_pattern2_columns_not_emitted_as_p1(maven_schema):
    tables, columns = maven_schema
    state = _run_3b(tables, columns)
    cands = state["relationship_candidates"]
    sales_rep_p1 = [
        c for c in cands
        if c.get("left_column", "").lower() == "sales_rep_fk"
        and c.get("join_pattern") == "direct_key"
    ]
    assert sales_rep_p1 == []
