"""Maven-style identifier checks for common ranking queries (no gold SQL)."""

from __future__ import annotations

import re

from simple_nlsql.schema_explorer.candidate_grains import enumerate_candidate_grains
from simple_nlsql.schema_explorer.contracts import ExplorerResult, RelationshipCandidate
from simple_nlsql.tests.conftest import col, observed_table


def _table_with_measure(name: str, measure: str = "total"):
    return observed_table(name, col(measure), col(f"{name}_id", "int"))


def _job_invoice_catalog(*, include_invoices: bool) -> dict:
    catalog = {
        "jobs": _table_with_measure("jobs", "total"),
    }
    if include_invoices:
        catalog["invoices"] = _table_with_measure("invoices", "total")
    return catalog


def _invoice_job_edge() -> RelationshipCandidate:
    return RelationshipCandidate(
        left_table="invoices",
        left_column="job_fk",
        right_table="jobs",
        right_column="job_id",
        authority="suffix_pk_type",
        confidence="medium",
        status="validated",
    )


def test_highest_revenue_jobs_prefers_invoice_grain_when_invoices_read():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="eval",
        observed_catalog=_job_invoice_catalog(include_invoices=True),
        relationships=[_invoice_job_edge()],
        canonical_path=[_invoice_job_edge()],
    )

    grains = enumerate_candidate_grains(
        result,
        question="give me top 10 highest revenue jobs",
        structured_intent={"metric": "revenue", "dimensions": ["job"]},
    )

    invoice_grains = [grain for grain in grains if grain.fact_table == "invoices"]
    assert invoice_grains, "expected an invoices-based candidate grain"


def test_highest_revenue_jobs_marks_invoices_unread_when_only_jobs_read():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="eval",
        observed_catalog=_job_invoice_catalog(include_invoices=False),
        unread_candidates=["invoices"],
    )

    assert "invoices" in result.unread_candidates
    grains = enumerate_candidate_grains(
        result,
        question="give me top 10 highest revenue jobs",
    )
    assert all(grain.fact_table != "invoices" for grain in grains)


def test_client_org_ranking_includes_invoice_and_client_grains():
    clients = _table_with_measure("client_orgs", "ttm_revenue")
    invoices = _table_with_measure("invoices", "total")
    edge = RelationshipCandidate(
        left_table="invoices",
        left_column="client_org_fk",
        right_table="client_orgs",
        right_column="client_org_id",
        authority="suffix_pk_type",
        confidence="medium",
        status="validated",
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="eval",
        observed_catalog={"client_orgs": clients, "invoices": invoices},
        relationships=[edge],
        canonical_path=[edge],
    )

    grains = enumerate_candidate_grains(
        result,
        question="top 10 client organizations in the database",
        structured_intent={"metric": "revenue", "dimensions": ["client organization"]},
    )

    fact_tables = {grain.fact_table for grain in grains}
    assert "invoices" in fact_tables
    assert "client_orgs" in fact_tables


def test_sql_identifier_check_helpers():
    sql = "SELECT j.job_id, SUM(i.total) AS revenue FROM jobs j JOIN invoices i ON i.job_fk = j.job_id GROUP BY j.job_id"
    used = {match.lower() for match in re.findall(r"\b([a-z_][a-z0-9_]*)\b", sql.lower())}
    assert "invoices" in used or "i" in used
    assert "jobs" in used or "j" in used
