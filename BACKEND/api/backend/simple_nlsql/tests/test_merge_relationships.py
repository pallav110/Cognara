"""Tests for MERGE clerk and relationship validator (Phase 2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from simple_nlsql.schema_explorer.completeness import can_proceed_to_sql, compute_slot_coverage
from simple_nlsql.schema_explorer.contracts import Hypothesis
from simple_nlsql.schema_explorer.merge import merge_tool_result, new_merge_state
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.relationships import validate_merge_state
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema

FIXTURES_DIR = Path(__file__).parent / "fixtures"
MERGE_SCHEMA_PATH = FIXTURES_DIR / "merge_schema.sql"
SMALL_SCHEMA_PATH = FIXTURES_DIR / "small_schema.sql"


@pytest.fixture
def merge_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "merge",
        MERGE_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=10,
        company_code="test",
        database="testdb",
    )
    return ExplorerToolContext.from_snapshot(
        snapshot,
        ["oim_jobs", "invoices", "groups", "orders"],
    )


@pytest.fixture
def small_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "small",
        SMALL_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    return ExplorerToolContext.from_snapshot(
        snapshot,
        ["orders", "customers", "orders_bkp_jan", "tmp_import_staging"],
    )


def test_merge_copies_create_text_into_notebook(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    response = read_schema("invoices", merge_context)

    merge_tool_result(
        state,
        "read_schema",
        response,
        table_index=merge_context.table_index,
    )
    notebook = state.to_notebook()

    assert response.ok is True
    assert "invoices" in notebook.observed_catalog
    assert notebook.observed_catalog["invoices"].create_ddl == response.create_ddl
    assert "job_fk" in notebook.observed_catalog["invoices"].create_ddl
    assert any(obs.kind == "read" and obs.table == "invoices" for obs in notebook.observations)


def test_merge_records_search_observations_separately(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    response = search_schema("job", merge_context)
    merge_tool_result(state, "search_schema", response)

    notebook = state.to_notebook()
    assert response.ok is True
    assert notebook.seen_tables
    assert all(obs.kind == "search" for obs in notebook.observations)
    assert "invoices" not in notebook.observed_catalog


def test_suffix_pk_type_untrusted_for_invoices_to_oim_jobs(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)

    invoices = read_schema("invoices", merge_context)
    jobs = read_schema("oim_jobs", merge_context)
    merge_tool_result(state, "read_schema", invoices, table_index=merge_context.table_index)
    merge_tool_result(state, "read_schema", jobs, table_index=merge_context.table_index)

    notebook = validate_merge_state(
        state,
        effective_tables=merge_context.effective_tables,
        table_index=merge_context.table_index,
    )

    validated = [
        edge
        for edge in notebook.relationships
        if edge.left_table == "invoices"
        and edge.left_column == "job_fk"
        and edge.right_table == "oim_jobs"
        and edge.right_column == "job_id"
    ]
    assert validated
    edge = validated[0]
    assert edge.authority == "suffix_pk_type"
    assert edge.status == "untrusted"
    assert "suffix_pk_type_match" in edge.reasons


def test_wrong_join_hypothesis_rejected_in_trace(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    wrong_join = Hypothesis(
        claim="join invoices.job_fk to groups.group_id",
        kind="join",
        confidence_by_model="high",
        left_table="invoices",
        left_column="job_fk",
        right_table="groups",
        right_column="group_id",
    )

    invoices = read_schema("invoices", merge_context)
    groups = read_schema("groups", merge_context)
    apply_merge_after_tool(
        state,
        "read_schema",
        invoices,
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
        hypotheses=[wrong_join],
    )
    result = apply_merge_after_tool(
        state,
        "read_schema",
        groups,
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )

    hypothesis_edges = [
        edge
        for edge in result.notebook.relationships
        if edge.left_table == "invoices" and edge.right_table == "groups"
    ]
    assert hypothesis_edges
    assert hypothesis_edges[0].status == "rejected"
    assert result.notebook.hypotheses
    assert result.notebook.hypotheses[0].kind == "join"
    assert all(obs.kind != "join" for obs in result.notebook.observations)


def test_single_table_notebook_proceeds_with_zero_joins(small_context: ExplorerToolContext):
    state = new_merge_state(small_context.snapshot.meta.snapshot_id)
    response = read_schema("orders", small_context)
    result = apply_merge_after_tool(
        state,
        "read_schema",
        response,
        table_index=small_context.table_index,
        effective_tables=small_context.effective_tables,
    )

    validated_joins = [edge for edge in result.notebook.relationships if edge.status == "validated"]
    assert can_proceed_to_sql(result.notebook) is True
    assert len(validated_joins) == 0

    coverage = compute_slot_coverage(result.notebook)
    path_entry = next(entry for entry in coverage if entry.slot_type == "path")
    assert path_entry.status == "n/a"


def test_observations_and_hypotheses_stored_separately(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    hypothesis = Hypothesis(
        claim="invoices tie to jobs via job_fk",
        kind="join",
        left_table="invoices",
        left_column="job_fk",
        right_table="oim_jobs",
        right_column="job_id",
    )
    search = search_schema("invoice", merge_context)
    merge_tool_result(state, "search_schema", search)
    read = read_schema("invoices", merge_context)
    merge_tool_result(
        state,
        "read_schema",
        read,
        table_index=merge_context.table_index,
        hypotheses=[hypothesis],
    )

    notebook = state.to_notebook()
    assert notebook.observations
    assert notebook.hypotheses
    assert all(obs.kind in {"search", "read"} for obs in notebook.observations)
    assert notebook.hypotheses[0].claim.startswith("invoices tie")


def test_dangling_keys_extracted_on_read(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    response = read_schema("invoices", merge_context)
    merge_tool_result(state, "read_schema", response, table_index=merge_context.table_index)

    dangling = state.dangling_keys[("invoices", "job_fk")]
    assert dangling.stem == "job"
    assert dangling.data_type.startswith("int")


def test_apply_merge_persists_validated_status(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)

    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("invoices", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("oim_jobs", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )

    edge_key = "invoices.job_fk -> oim_jobs.job_id"
    assert edge_key in state.relationships
    assert state.relationships[edge_key].status == "untrusted"
    assert state.relationships[edge_key].authority == "suffix_pk_type"


def test_apply_merge_persists_rejected_hypothesis(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    wrong_join = Hypothesis(
        claim="join invoices.job_fk to groups.group_id",
        kind="join",
        confidence_by_model="high",
        left_table="invoices",
        left_column="job_fk",
        right_table="groups",
        right_column="group_id",
    )

    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("invoices", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
        hypotheses=[wrong_join],
    )
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("groups", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )

    edge_key = "invoices.job_fk -> groups.group_id"
    assert edge_key in state.relationships
    assert state.relationships[edge_key].status == "rejected"


def test_ambiguous_parent_demoted_in_state(tmp_path: Path):
    ddl = """
CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `job_fk` int(11) NOT NULL,
  PRIMARY KEY (`invoice_id`)
);

CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  PRIMARY KEY (`job_id`)
);

CREATE TABLE `oim_jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  PRIMARY KEY (`job_id`)
);
"""
    snapshot = write_snapshot_files(
        tmp_path / "ambiguous",
        ddl,
        connection_id=11,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["invoices", "jobs", "oim_jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)

    for table in ("invoices", "jobs", "oim_jobs"):
        apply_merge_after_tool(
            state,
            "read_schema",
            read_schema(table, context),
            table_index=context.table_index,
            effective_tables=context.effective_tables,
        )

    assert state.rejected_paths
    job_edges = [
        edge
        for edge in state.relationships.values()
        if edge.left_table == "invoices" and edge.left_column == "job_fk"
    ]
    validated_parents = {edge.right_table for edge in job_edges if edge.status == "validated"}
    untrusted_parents = {edge.right_table for edge in job_edges if edge.status == "untrusted"}
    assert len(validated_parents) <= 1
    assert len(untrusted_parents) <= 1 or state.rejected_paths


def test_declared_fk_extracted_when_present(tmp_path: Path):
    ddl = """
CREATE TABLE `child` (
  `child_id` int(11) NOT NULL AUTO_INCREMENT,
  `parent_fk` int(11) NOT NULL,
  PRIMARY KEY (`child_id`),
  FOREIGN KEY (`parent_fk`) REFERENCES `parent` (`parent_id`)
);
CREATE TABLE `parent` (
  `parent_id` int(11) NOT NULL AUTO_INCREMENT,
  PRIMARY KEY (`parent_id`)
);
"""
    snapshot = write_snapshot_files(
        tmp_path / "fk",
        ddl,
        connection_id=99,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["child", "parent"])
    state = new_merge_state(snapshot.meta.snapshot_id)

    merge_tool_result(
        state,
        "read_schema",
        read_schema("child", context),
        table_index=context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("parent", context),
        table_index=context.table_index,
    )
    notebook = validate_merge_state(
        state,
        effective_tables=context.effective_tables,
        table_index=context.table_index,
    )

    declared = [
        edge
        for edge in notebook.relationships
        if edge.authority == "declared_fk"
        and edge.left_table == "child"
        and edge.right_table == "parent"
    ]
    assert declared
    assert declared[0].status == "validated"
