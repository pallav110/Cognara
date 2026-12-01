"""Unit tests for hub inbound search token extraction."""

from __future__ import annotations

from pathlib import Path

import pytest

from simple_nlsql.schema_explorer.inbound_tokens import inbound_search_tokens
from simple_nlsql.schema_explorer.merge import merge_tool_result, new_merge_state, render_scratchpad_for_model
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema

FIXTURES_DIR = Path(__file__).parent / "fixtures"
MERGE_SCHEMA_PATH = FIXTURES_DIR / "merge_schema.sql"


def test_inbound_tokens_from_pk_stem_oim_jobs():
    tokens = inbound_search_tokens("oim_jobs", ["job_id"])
    assert "job_fk" in tokens
    assert "job_id" in tokens
    assert "id" not in tokens


def test_inbound_tokens_from_pk_stem_patients():
    tokens = inbound_search_tokens("patients", ["patient_id"])
    assert "patient_fk" in tokens
    assert "id" not in tokens


def test_inbound_tokens_skips_bare_id_pk():
    tokens = inbound_search_tokens("events", ["id"])
    assert "id" not in tokens
    assert tokens  # table-segment tokens still useful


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


def test_scratchpad_shows_inbound_tokens_for_read_hub(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("oim_jobs", merge_context),
        table_index=merge_context.table_index,
    )

    scratchpad = render_scratchpad_for_model(state)
    assert "inbound search tokens" in scratchpad
    assert "job_fk" in scratchpad
