"""Tests for search_schema and read_schema (Phase 1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from simple_nlsql.schema_explorer.contracts import MAX_SEARCH_HITS
from simple_nlsql.schema_explorer.snapshot.export_ddl import export_ddl_fixture
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema
from simple_nlsql.settings import MAVENERP_FIXTURE_PATH

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SMALL_SCHEMA_PATH = FIXTURES_DIR / "small_schema.sql"

_RANKING_DDL = """
CREATE TABLE `proposals` (
  `proposal_id` int NOT NULL,
  `status` enum('open','dead','won') NOT NULL,
  PRIMARY KEY (`proposal_id`)
);
CREATE TABLE `proposal_images` (
  `image_id` int NOT NULL,
  `proposal_fk` int DEFAULT NULL,
  PRIMARY KEY (`image_id`)
);
CREATE TABLE `proposal_items` (
  `item_id` int NOT NULL,
  `proposal_fk` int DEFAULT NULL,
  PRIMARY KEY (`item_id`)
);
CREATE TABLE `invoices` (
  `invoice_id` int NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`invoice_id`)
);
CREATE TABLE `invoice_items` (
  `invoice_item_id` int NOT NULL,
  `invoice_fk` int NOT NULL,
  PRIMARY KEY (`invoice_item_id`)
);
"""


_HOMONYM_DDL = """
CREATE TABLE `jobs` (
  `job_id` int NOT NULL,
  `invoice_queue` varchar(64) DEFAULT NULL,
  PRIMARY KEY (`job_id`)
);
CREATE TABLE `invoice_queues` (
  `id` int NOT NULL,
  `name` varchar(64) DEFAULT NULL,
  PRIMARY KEY (`id`)
);
"""


_PROFIT_RANKING_DDL = """
CREATE TABLE `orders` (
  `order_id` int NOT NULL,
  `actual_gp` decimal(15,2) NOT NULL,
  PRIMARY KEY (`order_id`)
);
CREATE TABLE `budget_details` (
  `detail_id` int NOT NULL,
  `gross_profit` decimal(15,2) NOT NULL,
  PRIMARY KEY (`detail_id`)
);
CREATE TABLE `order_items` (
  `item_id` int NOT NULL,
  `qty` int NOT NULL,
  `profit` decimal(15,2) NOT NULL,
  PRIMARY KEY (`item_id`)
);
"""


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


@pytest.fixture
def maven_context(tmp_path: Path) -> ExplorerToolContext:
    if not MAVENERP_FIXTURE_PATH.exists():
        pytest.skip(f"mavenerp fixture missing: {MAVENERP_FIXTURE_PATH}")
    snapshot = export_ddl_fixture(
        MAVENERP_FIXTURE_PATH,
        tmp_path / "maven",
        connection_id=40,
        company_code="maven",
        database="mavenerp",
    )
    return ExplorerToolContext.from_snapshot(
        snapshot,
        list(snapshot.table_index.keys()),
    )


def test_search_sales_ranks_oim_jobs_sales_rep_fk(maven_context: ExplorerToolContext):
    response = search_schema("sales", maven_context)
    assert response.ok is True
    assert response.hits

    sales_hits = [
        hit for hit in response.hits if hit.table == "oim_jobs" and hit.column == "sales_rep_fk"
    ]
    assert sales_hits
    assert sales_hits[0].score >= 3
    assert "column_name_match" in sales_hits[0].reasons
    assert "fk_suffix" in sales_hits[0].reasons


def test_backup_tables_penalized_in_ranking(small_context: ExplorerToolContext):
    response = search_schema("order", small_context)
    assert response.ok is True

    orders_hit = next(hit for hit in response.hits if hit.table == "orders")
    backup_hit = next(hit for hit in response.hits if hit.table == "orders_bkp_jan")
    assert orders_hit.score > backup_hit.score
    assert "backup_penalty" in backup_hit.reasons


def test_search_hit_cap_enforced(small_context: ExplorerToolContext):
    schema_text = SMALL_SCHEMA_PATH.read_text(encoding="utf-8")
    repeated = "\n".join(
        f"CREATE TABLE `wide_{idx}` (`col_{idx}` varchar(50) DEFAULT 'order');"
        for idx in range(30)
    )
    snapshot = write_snapshot_files(
        small_context.snapshot.snapshot_dir.parent / "wide",
        schema_text + "\n" + repeated,
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    tables = list(snapshot.table_index.keys())
    context = ExplorerToolContext.from_snapshot(snapshot, tables)

    response = search_schema("order", context, limit=50)
    assert response.ok is True
    assert len(response.hits) <= MAX_SEARCH_HITS


def test_search_collapses_to_one_hit_per_table(tmp_path: Path):
    ddl = """
CREATE TABLE `sales_wide` (
  `sales_col_a` varchar(50) DEFAULT 'sales',
  `sales_col_b` varchar(50) DEFAULT 'sales',
  `sales_col_c` varchar(50) DEFAULT 'sales',
  `sales_col_d` varchar(50) DEFAULT 'sales',
  `sales_col_e` varchar(50) DEFAULT 'sales',
  `sales_col_f` varchar(50) DEFAULT 'sales',
  `sales_col_g` varchar(50) DEFAULT 'sales',
  `sales_col_h` varchar(50) DEFAULT 'sales',
  `sales_col_i` varchar(50) DEFAULT 'sales',
  `sales_col_j` varchar(50) DEFAULT 'sales',
  `sales_col_k` varchar(50) DEFAULT 'sales',
  `sales_col_l` varchar(50) DEFAULT 'sales',
  PRIMARY KEY (`sales_col_a`)
);
CREATE TABLE `sales_other` (
  `sales_note` varchar(50) DEFAULT 'sales',
  PRIMARY KEY (`sales_note`)
);
"""
    snapshot = write_snapshot_files(
        tmp_path / "sales_wide",
        ddl,
        connection_id=9,
        company_code="test",
        database="testdb",
    )
    tables = list(snapshot.table_index.keys())
    context = ExplorerToolContext.from_snapshot(snapshot, tables)

    response = search_schema("sales", context)
    assert response.ok is True

    wide_hits = [hit for hit in response.hits if hit.table == "sales_wide"]
    assert len(wide_hits) == 1
    assert len({hit.table for hit in response.hits}) == len(response.hits)


def test_duplicate_search_pattern_denied(small_context: ExplorerToolContext):
    first = search_schema("customer", small_context)
    second = search_schema("customer", small_context)

    assert first.ok is True
    assert second.ok is False
    assert second.error_code == "duplicate_search"
    assert "already searched" in (second.message or "").lower()


def test_duplicate_search_normalizes_pattern(small_context: ExplorerToolContext):
    first = search_schema("  CUSTOMER  ", small_context)
    second = search_schema("customer", small_context)

    assert first.ok is True
    assert second.ok is False
    assert second.error_code == "duplicate_search"


def test_read_schema_returns_full_create_block(maven_context: ExplorerToolContext):
    response = read_schema("oim_jobs", maven_context)
    assert response.ok is True
    assert "CREATE TABLE `oim_jobs`" in response.create_ddl
    assert "sales_rep_fk" in response.create_ddl
    assert "PRIMARY KEY" in response.create_ddl
    assert response.primary_key == ["job_id"]
    assert any(col.name == "event_date" and col.comment for col in response.columns)


def test_read_unknown_table_errors(maven_context: ExplorerToolContext):
    response = read_schema("definitely_missing_table", maven_context)
    assert response.ok is False
    assert response.error_code == "not_found"
    assert response.to_tool_content().startswith('{"ok": false')


def test_read_unauthorized_table_errors(maven_context: ExplorerToolContext):
    limited = ExplorerToolContext.from_snapshot(
        maven_context.snapshot,
        ["contacts"],
    )
    response = read_schema("oim_jobs", limited)
    assert response.ok is False
    assert response.error_code == "unauthorized"
    assert "authorized scope" in (response.message or "").lower()
    assert '"error_code": "unauthorized"' in response.to_tool_content()


def test_search_drops_unauthorized_tables(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "small",
        SMALL_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["customers"])
    response = search_schema("order", context)
    assert response.ok is True
    assert all(hit.table == "customers" for hit in response.hits)


def test_read_schema_small_fixture(small_context: ExplorerToolContext):
    response = read_schema("customers", small_context)
    assert response.ok is True
    assert "COMMENT 'Customer full name'" in response.create_ddl


@pytest.fixture
def ranking_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "ranking",
        _RANKING_DDL,
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    tables = list(snapshot.table_index.keys())
    return ExplorerToolContext.from_snapshot(snapshot, tables)


def _top_table_hit(response, pattern_tables: set[str] | None = None):
    hits = list(response.hits)
    if pattern_tables is not None:
        hits = [hit for hit in hits if hit.table in pattern_tables]
    assert hits, "expected at least one hit"
    return hits[0]


@pytest.fixture
def homonym_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "homonym",
        _HOMONYM_DDL,
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    tables = list(snapshot.table_index.keys())
    return ExplorerToolContext.from_snapshot(snapshot, tables)


def test_homonym_table_penalty_ranks_entity_column_above_homonym_table(homonym_context: ExplorerToolContext):
    response = search_schema(
        "invoice_queue",
        homonym_context,
        question="jobs waiting in invoice queue",
    )
    assert response.ok is True

    jobs_hits = [hit for hit in response.hits if hit.table == "jobs"]
    queue_table_hits = [
        hit for hit in response.hits if hit.table == "invoice_queues" and hit.field == "table"
    ]
    assert jobs_hits
    assert queue_table_hits
    assert queue_table_hits[0].score < jobs_hits[0].score
    assert "homonym_table_penalty" in queue_table_hits[0].reasons
    assert response.hits[0].table == "jobs"


def test_homonym_table_not_penalized_when_question_is_about_that_table(homonym_context: ExplorerToolContext):
    response = search_schema(
        "invoice_queue",
        homonym_context,
        question="list invoice queues",
    )
    assert response.ok is True

    queue_table_hits = [
        hit for hit in response.hits if hit.table == "invoice_queues" and hit.field == "table"
    ]
    assert queue_table_hits
    assert "homonym_table_penalty" not in queue_table_hits[0].reasons


def test_proposal_ranks_entity_above_images(ranking_context: ExplorerToolContext):
    response = search_schema("proposal", ranking_context)
    assert response.ok is True

    proposals = next(hit for hit in response.hits if hit.table == "proposals")
    images = next(hit for hit in response.hits if hit.table == "proposal_images")
    assert proposals.score > images.score
    assert _top_table_hit(response).table == "proposals"


def test_proposal_ranks_entity_above_items(ranking_context: ExplorerToolContext):
    response = search_schema("proposal", ranking_context)
    assert response.ok is True

    proposals = next(hit for hit in response.hits if hit.table == "proposals")
    items = next(hit for hit in response.hits if hit.table == "proposal_items")
    assert proposals.score > items.score


def test_invoice_ranks_header_above_items(ranking_context: ExplorerToolContext):
    response = search_schema("invoice", ranking_context)
    assert response.ok is True

    invoices = next(hit for hit in response.hits if hit.table == "invoices")
    items = next(hit for hit in response.hits if hit.table == "invoice_items")
    assert invoices.score > items.score
    assert _top_table_hit(response).table == "invoices"


@pytest.fixture
def profit_ranking_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "profit_rank",
        _PROFIT_RANKING_DDL,
        connection_id=3,
        company_code="test",
        database="testdb",
    )
    tables = list(snapshot.table_index.keys())
    return ExplorerToolContext.from_snapshot(snapshot, tables)


def test_profit_grep_ranks_header_actual_gp_above_budget_details(profit_ranking_context: ExplorerToolContext):
    response = search_schema(
        "profit",
        profit_ranking_context,
        question="total gross profit",
    )
    assert response.ok is True

    header_hit = next(
        hit for hit in response.hits if hit.table == "orders" and hit.column == "actual_gp"
    )
    satellite_hit = next(
        hit for hit in response.hits if hit.table == "budget_details" and hit.column == "gross_profit"
    )
    assert header_hit.score > satellite_hit.score
    assert "abbreviation_column_match" in header_hit.reasons
    assert "satellite_column_penalty" in satellite_hit.reasons


def test_satellite_column_penalty_not_applied_for_line_level_question(profit_ranking_context: ExplorerToolContext):
    response = search_schema(
        "profit",
        profit_ranking_context,
        question="top sold products",
    )
    assert response.ok is True

    line_hit = next(
        hit for hit in response.hits if hit.table == "order_items" and hit.column == "profit"
    )
    assert "satellite_column_penalty" not in line_hit.reasons
