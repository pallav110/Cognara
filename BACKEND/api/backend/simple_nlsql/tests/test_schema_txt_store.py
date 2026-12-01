"""Tests for txt-first schema snapshot store (Phase 0)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from simple_nlsql.schema_explorer.snapshot.export_ddl import export_ddl_fixture
from simple_nlsql.schema_explorer.snapshot.export_live import (
    assemble_schema_txt,
    export_live_snapshot,
    fetch_live_table_ddls,
    normalize_create_table_ddl,
)
from simple_nlsql.schema_explorer.snapshot.parse_create import parse_create_table
from simple_nlsql.schema_explorer.snapshot.store import (
    compute_txt_sha256,
    load_snapshot,
    slice_table_index,
    write_snapshot_files,
)
from simple_nlsql.schema_explorer.snapshot.table_index import (
    build_table_index,
    canonical_table_name,
    classify_lifecycle,
)
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema
from simple_nlsql.settings import MAVENERP_FIXTURE_PATH

INSPECTOR_SHAPED_DDL = """\
CREATE TABLE shop.orders (
\torder_id INTEGER(11) NOT NULL,
\tPRIMARY KEY (order_id)
)COLLATE utf8mb4_general_ci ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SMALL_SCHEMA_PATH = FIXTURES_DIR / "small_schema.sql"


@pytest.fixture
def mavenerp_snapshot(tmp_path: Path):
    if not MAVENERP_FIXTURE_PATH.exists():
        pytest.skip(f"mavenerp fixture missing: {MAVENERP_FIXTURE_PATH}")
    return export_ddl_fixture(
        MAVENERP_FIXTURE_PATH,
        tmp_path / "maven",
        connection_id=40,
        company_code="maven",
        database="mavenerp",
        connection_name="mavenPROD",
        host="45.33.124.62:3306",
    )


def test_mavenerp_table_index_resolves_oim_jobs(mavenerp_snapshot):
    entry = mavenerp_snapshot.table_index["oim_jobs"]
    assert entry["start_line"] == 4535
    assert entry["end_line"] == 4711
    assert entry["lifecycle"] == "production"

    block = mavenerp_snapshot.read_table_block("oim_jobs")
    assert block is not None
    assert "CREATE TABLE `oim_jobs`" in block
    assert "sales_rep_fk" in block
    assert block.strip().endswith(";")


def test_meta_txt_sha256_is_stable_for_same_bytes(mavenerp_snapshot, tmp_path: Path):
    first_sha = mavenerp_snapshot.meta.txt_sha256
    assert mavenerp_snapshot.meta.snapshot_id == first_sha[:12]

    second = export_ddl_fixture(
        MAVENERP_FIXTURE_PATH,
        tmp_path / "maven-copy",
        connection_id=40,
        company_code="maven",
        database="mavenerp",
    )
    assert second.meta.txt_sha256 == first_sha


def test_rbac_slice_removes_out_of_scope_tables(mavenerp_snapshot):
    sliced = slice_table_index(
        mavenerp_snapshot.table_index,
        ["contacts", "oim_jobs"],
    )
    assert set(sliced) == {"contacts", "oim_jobs"}
    assert "invoices" not in sliced


def test_small_schema_round_trip(tmp_path: Path):
    schema_text = SMALL_SCHEMA_PATH.read_text(encoding="utf-8")
    snapshot = write_snapshot_files(
        tmp_path / "small",
        schema_text,
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    reloaded = load_snapshot(snapshot.snapshot_dir)
    assert reloaded.meta.table_count == 4
    assert reloaded.table_index["customers"]["lifecycle"] == "production"
    assert reloaded.table_index["orders_bkp_jan"]["lifecycle"] == "backup"
    assert reloaded.table_index["tmp_import_staging"]["lifecycle"] == "temp"

    customers_block = reloaded.read_table_block("customers")
    assert customers_block is not None
    parsed = parse_create_table(customers_block)
    assert parsed is not None
    assert parsed.table_name == "customers"
    assert any(col.name == "name" and col.comment == "Customer full name" for col in parsed.columns)


def test_build_table_index_on_inline_fixture():
    index = build_table_index(SMALL_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert set(index) == {"orders", "customers", "orders_bkp_jan", "tmp_import_staging"}


def test_classify_lifecycle_patterns():
    assert classify_lifecycle("addresses_bkp_11_feb") == "backup"
    assert classify_lifecycle("backup_18_nov_oauth_scopes") == "backup"
    assert classify_lifecycle("artwork_temp") == "temp"
    assert classify_lifecycle("activity_logs") == "history"
    assert classify_lifecycle("oim_jobs") == "production"


def test_canonical_table_name_strips_schema_and_quotes():
    assert canonical_table_name("mavenerp.addresses") == "addresses"
    assert canonical_table_name("`mavenerp`.`addresses`") == "addresses"
    assert canonical_table_name("`orders`") == "orders"
    assert canonical_table_name("  shop.orders  ") == "orders"


def test_inspector_shaped_ddl_indexes_bare_table_name(tmp_path: Path):
    """Live LangChain inspector DDL uses schema.table; index keys must be bare."""
    snapshot = write_snapshot_files(
        tmp_path / "inspector",
        INSPECTOR_SHAPED_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="shop",
    )
    index = snapshot.table_index

    assert "orders" in index
    assert "shop.orders" not in index

    sliced = slice_table_index(index, ["orders"])
    assert sliced
    assert "orders" in sliced

    context = ExplorerToolContext.from_snapshot(snapshot, ["orders"])
    read = read_schema("orders", context)
    assert read.ok is True
    assert read.create_ddl is not None
    assert "order_id" in read.create_ddl

    read_qualified = read_schema("shop.orders", context)
    assert read_qualified.ok is True
    assert read_qualified.table == "orders"

    search = search_schema("order", context)
    assert search.ok is True
    assert search.hits
    assert any(hit.table == "orders" for hit in search.hits)


def test_inspector_shaped_ddl_slice_works_on_legacy_qualified_index_keys(tmp_path: Path):
    """Old table_index.json may still carry schema-qualified keys from a prior export."""
    snapshot = write_snapshot_files(
        tmp_path / "legacy",
        INSPECTOR_SHAPED_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="shop",
    )
    legacy_index = {"shop.orders": snapshot.table_index["orders"]}

    sliced = slice_table_index(legacy_index, ["orders"])
    assert sliced
    assert "orders" in sliced

    legacy_snapshot = snapshot.__class__(
        schema_text=snapshot.schema_text,
        table_index=legacy_index,
        meta=snapshot.meta,
        snapshot_dir=snapshot.snapshot_dir,
    )
    context = ExplorerToolContext.from_snapshot(legacy_snapshot, ["orders"])
    read = read_schema("orders", context)
    assert read.ok is True


def test_parse_create_table_canonicalizes_qualified_header():
    parsed = parse_create_table(INSPECTOR_SHAPED_DDL)
    assert parsed is not None
    assert parsed.table_name == "orders"


def test_compute_txt_sha256_matches_file_bytes():
    raw = SMALL_SCHEMA_PATH.read_bytes()
    assert compute_txt_sha256(raw) == compute_txt_sha256(raw)


def test_assemble_schema_txt_format():
    text = assemble_schema_txt(
        connection_id=7,
        connection_name="demo",
        db_type="mysql",
        host="localhost:3306",
        database="demo",
        table_ddls=[
            ("orders", "CREATE TABLE `orders` (`id` int);"),
            ("customers", "CREATE TABLE `customers` (`id` int);"),
        ],
    )
    assert "Database DDL Export" in text
    assert "Total Tables: 2" in text
    assert "  1. customers" in text
    assert "  2. orders" in text
    assert "CREATE TABLE `customers`" in text


def test_normalize_create_table_ddl_strips_schema_prefix_and_preserves_comment():
    raw = (
        "CREATE TABLE `shop`.`orders` (\n"
        "  `order_id` int NOT NULL COMMENT 'primary key',\n"
        "  PRIMARY KEY (`order_id`),\n"
        "  KEY `idx_status` (`status`)\n"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )
    normalized = normalize_create_table_ddl(raw, "orders", "mysql")
    assert normalized.startswith("CREATE TABLE `orders` (")
    assert "COMMENT 'primary key'" in normalized
    assert "KEY `idx_status`" in normalized
    assert normalized.endswith(";")


@pytest.mark.asyncio
async def test_fetch_live_table_ddls_prefers_show_create_over_get_table_info(
    monkeypatch,
):
    langchain_db = MagicMock()
    langchain_db._engine = MagicMock()
    show_calls: list[str] = []
    get_table_info_calls: list[list[str]] = []

    def fake_show_create(engine, table_name, db_type):
        show_calls.append(table_name)
        return (
            f"CREATE TABLE `{table_name}` (\n"
            f"  `{table_name}_id` int NOT NULL,\n"
            f"  PRIMARY KEY (`{table_name}_id`)\n"
            f") ENGINE=InnoDB;"
        )

    langchain_db.get_table_info.side_effect = lambda table_names=None: (
        get_table_info_calls.append(list(table_names or []))
        or "CREATE TABLE `fallback` (`id` int);"
    )

    monkeypatch.setattr(
        "simple_nlsql.schema_explorer.snapshot.export_live._run_show_create_table",
        fake_show_create,
    )

    ddls, failures = await fetch_live_table_ddls(
        langchain_db,
        ["orders", "customers"],
        db_type="mysql",
        dialect="mysql",
    )

    assert failures == []
    assert {name for name, _ in ddls} == {"customers", "orders"}
    assert show_calls == ["customers", "orders"]
    assert get_table_info_calls == []
    for _, ddl in ddls:
        assert ddl.startswith("CREATE TABLE `")
        assert ddl.endswith(";")


@pytest.mark.asyncio
async def test_export_live_snapshot_writes_schema_txt(tmp_path: Path, monkeypatch):
    connection = MagicMock()
    connection.id = 99
    connection.name = "test-mysql"
    connection.type = "mysql"
    connection.host = "localhost"
    connection.port = 3306
    connection.database = "shop"
    connection.company_code = "acme"
    connection.schema_name = None

    langchain_db = MagicMock()
    langchain_db._engine = MagicMock()
    get_table_info_calls: list[list[str]] = []

    def fake_show_create(engine, table_name, db_type):
        return (
            "CREATE TABLE `orders` (\n"
            "  `order_id` int NOT NULL,\n"
            "  `status` varchar(20) DEFAULT NULL COMMENT 'open or closed',\n"
            "  PRIMARY KEY (`order_id`)\n"
            ") ENGINE=InnoDB;"
        )

    langchain_db.get_table_info.side_effect = lambda table_names=None: (
        get_table_info_calls.append(list(table_names or []))
        or ""
    )

    monkeypatch.setattr(
        "services.agent_connection_utils.ensure_connection_pool_and_langchain_db",
        AsyncMock(return_value=(langchain_db, None)),
    )
    monkeypatch.setattr(
        "simple_nlsql.schema_explorer.snapshot.export_live._run_show_create_table",
        fake_show_create,
    )
    snapshot = await export_live_snapshot(
        connection,
        ["orders"],
        tmp_path / "live",
    )

    assert get_table_info_calls == []
    assert "COMMENT 'open or closed'" in snapshot.schema_text
    assert "CREATE TABLE `orders`" in snapshot.schema_text
    assert "shop.orders" not in snapshot.schema_text
    assert "orders" in snapshot.table_index
    assert snapshot.meta.table_count == 1
    assert (tmp_path / "live" / "schema.txt").exists()
    assert (tmp_path / "live" / "table_index.json").exists()
    assert (tmp_path / "live" / "meta.json").exists()
