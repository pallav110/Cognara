"""Tests for query-time SchemaCatalog slice construction.

Fake langchain_db / cursor only — no live database, no schema_cache, no
CREATE TABLE parsing.
"""
from types import SimpleNamespace

import pytest

from nlsql.commitment.catalog import _columns_sql, build_query_schema_catalog, introspect_slice
from nlsql.commitment.types import CatalogIdentity, QuerySchemaCatalog


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class FakeConnection:
    def __init__(self, db: "FakeLangChainDB"):
        self.db = db

    def execute(self, query, params=None):
        sql = str(query)
        bound = dict(params or {})
        self.db.executed.append((sql, bound))
        return FakeResult(self.db.rows_for(sql, bound))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeLangChainDB:
    """Minimal langchain SQLDatabase stand-in with a fake engine cursor."""

    def __init__(self, *, dialect="mysql", schema="shop", column_rows=None,
                 key_rows=None, fk_rows=None):
        self._schema = schema
        self.executed: list[tuple[str, dict]] = []
        self.column_rows = column_rows or []
        self.key_rows = key_rows or []
        self.fk_rows = fk_rows or []
        self._engine = SimpleNamespace(
            dialect=SimpleNamespace(name=dialect),
            url=SimpleNamespace(database=schema),
            connect=lambda: FakeConnection(self),
        )
        self.get_table_info_calls = []

    def get_table_info(self, table_names=None):
        self.get_table_info_calls.append(list(table_names or []))
        raise AssertionError("catalog path must not parse CREATE TABLE / get_table_info")

    def rows_for(self, sql: str, params: dict) -> list[dict]:
        wanted = {str(t).lower() for t in params.get("tables") or []}
        upper = sql.upper()
        if "REFERENCED_TABLE_NAME" in upper or "CONSTRAINT_COLUMN_USAGE" in upper:
            source = self.fk_rows
            touching = (
                "REFERENCED_TABLE_NAME IN" in upper
                or "CCU.TABLE_NAME IN" in upper
            )
            if not wanted:
                return list(source)
            matched = []
            for row in source:
                table = str(row.get("table_name") or "").lower()
                referenced = str(row.get("referenced_table_name") or "").lower()
                if table in wanted or (touching and referenced in wanted):
                    matched.append(row)
            return matched
        elif "TABLE_CONSTRAINTS" in upper:
            source = self.key_rows
        elif "COLUMNS" in upper:
            source = self.column_rows
        else:
            raise AssertionError(f"unexpected catalog SQL: {sql}")
        if not wanted:
            return list(source)
        return [
            row for row in source
            if str(row.get("table_name") or "").lower() in wanted
        ]


def test_postgresql_catalog_query_loads_source_comments():
    sql = str(_columns_sql("postgresql"))
    assert "col_description" in sql
    assert "obj_description" in sql
    assert "pg_catalog.pg_attribute" in sql


def _orders_items_db(**overrides) -> FakeLangChainDB:
    column_rows = [
        {
            "table_name": "orders",
            "column_name": "order_id",
            "data_type": "int",
            "is_nullable": "NO",
            "column_key": "PRI",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": "Sales orders",
            "ordinal_position": 1,
        },
        {
            "table_name": "orders",
            "column_name": "order_date",
            "data_type": "datetime",
            "is_nullable": "YES",
            "column_key": "",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": "Sales orders",
            "ordinal_position": 2,
        },
        {
            "table_name": "order_items",
            "column_name": "order_item_id",
            "data_type": "int",
            "is_nullable": "NO",
            "column_key": "PRI",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": None,
            "ordinal_position": 1,
        },
        {
            "table_name": "order_items",
            "column_name": "order_id",
            "data_type": "int",
            "is_nullable": "NO",
            "column_key": "MUL",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": None,
            "ordinal_position": 2,
        },
        {
            "table_name": "order_items",
            "column_name": "product_id",
            "data_type": "int",
            "is_nullable": "NO",
            "column_key": "MUL",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": None,
            "ordinal_position": 3,
        },
        {
            "table_name": "order_items",
            "column_name": "line_no",
            "data_type": "int",
            "is_nullable": "NO",
            "column_key": "",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": None,
            "ordinal_position": 4,
        },
        {
            "table_name": "order_items",
            "column_name": "quantity",
            "data_type": "int",
            "is_nullable": "YES",
            "column_key": "",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": None,
            "ordinal_position": 5,
        },
        {
            "table_name": "products",
            "column_name": "product_id",
            "data_type": "int",
            "is_nullable": "NO",
            "column_key": "PRI",
            "column_comment": None,
            "object_type": "BASE TABLE",
            "table_comment": None,
            "ordinal_position": 1,
        },
    ]
    key_rows = [
        {
            "table_name": "orders",
            "column_name": "order_id",
            "constraint_name": "PRIMARY",
            "constraint_type": "PRIMARY KEY",
            "ordinal_position": 1,
        },
        {
            "table_name": "order_items",
            "column_name": "order_item_id",
            "constraint_name": "PRIMARY",
            "constraint_type": "PRIMARY KEY",
            "ordinal_position": 1,
        },
        {
            "table_name": "order_items",
            "column_name": "order_id",
            "constraint_name": "uq_order_items_line",
            "constraint_type": "UNIQUE",
            "ordinal_position": 1,
        },
        {
            "table_name": "order_items",
            "column_name": "line_no",
            "constraint_name": "uq_order_items_line",
            "constraint_type": "UNIQUE",
            "ordinal_position": 2,
        },
        {
            "table_name": "products",
            "column_name": "product_id",
            "constraint_name": "PRIMARY",
            "constraint_type": "PRIMARY KEY",
            "ordinal_position": 1,
        },
    ]
    fk_rows = [
        {
            "table_name": "order_items",
            "column_name": "order_id",
            "referenced_table_name": "orders",
            "referenced_column_name": "order_id",
            "constraint_name": "fk_order_items_order",
            "ordinal_position": 1,
        },
        {
            "table_name": "order_items",
            "column_name": "product_id",
            "referenced_table_name": "products",
            "referenced_column_name": "product_id",
            "constraint_name": "fk_order_items_product",
            "ordinal_position": 1,
        },
    ]
    return FakeLangChainDB(
        column_rows=column_rows,
        key_rows=key_rows,
        fk_rows=fk_rows,
        **overrides,
    )


def _sql_blob(db: FakeLangChainDB) -> str:
    return "\n".join(sql for sql, _ in db.executed)


# ── introspect_slice ──────────────────────────────────────────────────────────


class TestIntrospectSlice:
    def test_empty_tables_does_not_hit_db(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, [])
        assert slice_ == {"columns": {}, "pks": {}, "unique": {}, "fks": []}
        assert db.executed == []

    def test_named_tables_only_and_information_schema(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, ["orders", "order_items"])
        blob = _sql_blob(db)
        assert "information_schema.COLUMNS" in blob
        assert "KEY_COLUMN_USAGE" in blob
        assert "TABLE_NAME IN" in blob
        assert db.get_table_info_calls == []
        for _sql, params in db.executed:
            assert params["schema"] == "shop"
            assert params["tables"] == ["orders", "order_items"]
        assert "products" not in slice_["columns"]
        assert set(slice_["columns"]) == {"orders", "order_items"}

    def test_pks_unique_and_in_slice_fks(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, ["order_items", "orders"])
        assert slice_["pks"]["orders"] == ["order_id"]
        assert slice_["pks"]["order_items"] == ["order_item_id"]
        assert slice_["unique"]["order_items"] == [["order_id", "line_no"]]
        assert slice_["fks"] == [{
            "constraint_name": "fk_order_items_order",
            "left_table": "order_items",
            "left_columns": ["order_id"],
            "right_table": "orders",
            "right_columns": ["order_id"],
        }]

    def test_out_of_slice_fk_dropped(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, ["order_items", "orders"])
        names = {fk["constraint_name"] for fk in slice_["fks"]}
        assert "fk_order_items_product" not in names

    def test_column_shape_matches_snapshot(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, ["orders"])
        order_id = slice_["columns"]["orders"][0]
        assert order_id["name"] == "order_id"
        assert order_id["type"] == "int"
        assert order_id["nullable"] is False
        assert order_id["is_primary_key"] is True
        assert order_id["is_unique"] is True

    def test_requires_langchain_db_when_tables_present(self):
        with pytest.raises(ValueError, match="langchain_db"):
            introspect_slice(None, ["orders"])

    def test_schema_only_adapter_supports_quoted_qualified_names(self):
        db = SimpleNamespace(
            _tables_by_name={
                "sales.orders": {
                    "table_comment": "Orders from a file or proxy adapter",
                    "schema_info": {
                        "columns": {
                            "order_id": {
                                "type": "bigint",
                                "nullable": False,
                                "primary_key": True,
                            },
                            "ordered_at": {"type": "timestamp"},
                        }
                    },
                },
                "archive.orders": {
                    "schema_info": {
                        "columns": {"legacy_id": {"type": "bigint"}}
                    }
                },
            }
        )
        slice_ = introspect_slice(db, ['"sales"."orders"'])
        assert set(slice_["columns"]) == {"sales.orders"}
        assert slice_["pks"]["sales.orders"] == ["order_id"]
        assert slice_["columns"]["sales.orders"][0]["table_comment"] == (
            "Orders from a file or proxy adapter"
        )
        assert "archive.orders" not in slice_["columns"]


# ── build_query_schema_catalog ────────────────────────────────────────────────


def _kb_columns():
    return [
        {
            "table": "orders",
            "column": "order_date",
            "role": "temporal",
            "aggregation": "NONE",
            "semantic_label": "order placed at",
            "currency_like": False,
            "datatype": "ignored-by-live",
        },
        {
            "table": "order_items",
            "column": "quantity",
            "role": "metric",
            "aggregation": "SUM",
            "semantic_label": "units sold",
            "currency_like": False,
        },
        {
            "table": "products",
            "column": "product_id",
            "role": "identifier",
        },
        {
            "table": "order_items",
            "column": "ghost_col",
            "role": "metric",
        },
    ]


class TestBuildQuerySchemaCatalog:
    def test_live_plus_kb_overlay(self):
        db = _orders_items_db()
        catalog = build_query_schema_catalog(
            ["order_items", "orders"],
            langchain_db=db,
            kb_columns=_kb_columns(),
            schema_fp="fp-live",
            graph_version="g-9",
            company_code="acme",
            connection_id=42,
            user_id=7,
            dialect="mysql",
            rbac_scope_hash="rbac-1",
        )
        assert isinstance(catalog, QuerySchemaCatalog)
        assert catalog.committed_tables == ["order_items", "orders"]
        assert catalog.identity.schema_version == "fp-live"
        assert catalog.identity.graph_version == "g-9"
        assert catalog.identity.company_code == "acme"

        date_col = catalog.require_column("orders", "order_date")
        assert date_col.role == "temporal"
        assert date_col.aggregation == "NONE"
        assert date_col.semantic_label == "order placed at"
        assert date_col.currency_like is False
        assert date_col.data_type == "datetime"
        assert date_col.type_family == "datetime"
        assert date_col.nullable is True

        qty = catalog.require_column("ORDER_ITEMS", "QUANTITY")
        assert qty.role == "metric"
        assert qty.aggregation == "SUM"

        assert catalog.get_column("order_items", "ghost_col") is None
        assert catalog.has_table("products") is False

    def test_catalog_methods_on_built_slice(self):
        live = introspect_slice(_orders_items_db(), ["orders", "order_items"])
        catalog = build_query_schema_catalog(
            ["orders", "order_items"],
            live=live,
            identity=CatalogIdentity(
                company_code="co",
                connection_id=1,
                schema_version="old",
                graph_version="old-g",
            ),
            schema_fp="fp-new",
            graph_version="g-new",
        )
        assert catalog.has_table("orders") is True
        assert catalog.has_table("ORDERS") is True
        assert catalog.has_table("shop.orders") is True
        assert catalog.has_table("products") is False
        assert catalog.get_column("orders", "missing") is None
        with pytest.raises(KeyError, match="does not exist in schema catalog"):
            catalog.require_column("products", "id")
        with pytest.raises(KeyError, match="does not exist in catalog table"):
            catalog.require_column("orders", "missing")

        fks = catalog.fks_involving("orders")
        assert len(fks) == 1
        assert fks[0].left_table == "order_items"
        assert fks[0].left_columns == ["order_id"]
        assert fks[0].right_table == "orders"
        assert fks[0].right_columns == ["order_id"]
        assert catalog.fks_involving("products") == []

        items = catalog.get_table("order_items")
        assert items is not None
        assert items.primary_key == ["order_item_id"]
        assert items.unique_keys == [["order_id", "line_no"]]
        assert items.comment is None
        assert catalog.get_table("orders").comment == "Sales orders"

        ddl = catalog.render_ddl(["order_items", "orders"])
        assert "`order_items`" in ddl
        assert "`orders`" in ddl
        assert "`order_id`" in ddl
        assert "PRIMARY KEY" in ddl
        assert "`products`" not in ddl

    def test_prebuilt_live_skips_db(self):
        db = _orders_items_db()
        live = {
            "columns": {
                "orders": [{
                    "name": "order_id",
                    "type": "INT",
                    "nullable": False,
                    "is_primary_key": True,
                    "is_unique": True,
                    "object_type": "BASE TABLE",
                }],
            },
            "pks": {"orders": ["order_id"]},
            "unique": {},
            "fks": [],
        }
        catalog = build_query_schema_catalog(["orders"], live=live, langchain_db=db)
        assert db.executed == []
        assert catalog.require_column("orders", "order_id").is_primary_key is True

    def test_kb_does_not_override_live_structure(self):
        live = {
            "columns": {
                "orders": [{
                    "name": "amount",
                    "type": "decimal(10,2)",
                    "nullable": False,
                    "is_primary_key": False,
                    "is_unique": False,
                    "object_type": "BASE TABLE",
                }],
            },
            "pks": {},
            "unique": {},
            "fks": [],
        }
        catalog = build_query_schema_catalog(
            ["orders"],
            live=live,
            kb_columns=[{
                "table": "orders",
                "column": "amount",
                "datatype": "varchar",
                "role": "metric",
                "aggregation": "SUM",
                "currency_like": True,
                "nullable": True,
                "is_primary": True,
            }],
        )
        col = catalog.require_column("orders", "amount")
        assert col.data_type == "decimal(10,2)"
        assert col.type_family == "decimal"
        assert col.nullable is False
        assert col.is_primary_key is False
        assert col.role == "metric"
        assert col.currency_like is True


class TestInferTypeFamily:
    def test_timestamp_and_datetime_are_datetime_not_integer(self):
        from knowledge_base.governance.schema_catalog import infer_type_family

        assert infer_type_family("TIMESTAMP") == "datetime"
        assert infer_type_family("DATETIME") == "datetime"
        assert infer_type_family("timestamp without time zone") == "datetime"

    def test_date_and_int_families_unchanged(self):
        from knowledge_base.governance.schema_catalog import infer_type_family

        assert infer_type_family("DATE") == "date"
        assert infer_type_family("INT") == "integer"
        assert infer_type_family("BIGINT") == "integer"


class TestDiscoverFkNeighbors:
    def test_inbound_fk_adds_child_table(self):
        from nlsql.commitment.catalog import discover_fk_neighbors

        db = _orders_items_db()
        neighbors = discover_fk_neighbors(db, ["products"])
        assert neighbors == ["order_items"]

    def test_outbound_fk_adds_parent_table(self):
        from nlsql.commitment.catalog import discover_fk_neighbors

        db = _orders_items_db()
        neighbors = discover_fk_neighbors(db, ["order_items"])
        assert set(neighbors) == {"orders", "products"}


class TestIntrospectNameIdentity:
    def test_schema_qualified_request_hits_bare_live_name(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, ["shop.orders", "public.order_items"])
        assert set(slice_["columns"]) == {"orders", "order_items"}
        for _sql, params in db.executed:
            assert params["tables"] == ["orders", "order_items"]

    def test_quoted_and_duplicate_qualified_names_dedupe(self):
        db = _orders_items_db()
        slice_ = introspect_slice(db, ["`orders`", "shop.orders", "ORDERS"])
        assert set(slice_["columns"]) == {"orders"}

    def test_schema_only_adapter_does_not_return_empty_slice(self):
        adapter = SimpleNamespace(
            dialect="duckdb",
            _engine=None,
            _tables_by_name={
                "oim_jobs": {
                    "table_name": "oim_jobs",
                    "schema_info": {
                        "columns": [
                            {"name": "job_id", "type": "INT", "nullable": False, "primary_key": True},
                            {"name": "job_status", "type": "VARCHAR(50)", "nullable": True},
                        ],
                    },
                },
            },
        )
        slice_ = introspect_slice(adapter, ["public.oim_jobs"])
        assert "oim_jobs" in slice_["columns"]
        assert [row["name"] for row in slice_["columns"]["oim_jobs"]] == [
            "job_id",
            "job_status",
        ]
        catalog = build_query_schema_catalog(
            ["mavenerp.oim_jobs"],
            live=slice_,
            identity=CatalogIdentity(company_code="co", connection_id=1),
        )
        assert catalog.has_table("oim_jobs") is True
        assert catalog.has_table("public.oim_jobs") is True
        assert catalog.get_column("oim_jobs", "JobStatus") is not None

    def test_kb_overlay_matches_schema_qualified_and_alnum_columns(self):
        live = {
            "columns": {
                "oim_jobs": [
                    {"name": "JobStatus", "type": "varchar", "nullable": True},
                ],
            },
            "pks": {},
            "unique": {},
            "fks": [],
        }
        catalog = build_query_schema_catalog(
            ["oim_jobs"],
            live=live,
            kb_columns=[{
                "table": "public.oim_jobs",
                "column": "job_status",
                "role": "dimension",
            }],
            identity=CatalogIdentity(company_code="co", connection_id=1),
        )
        col = catalog.get_column("oim_jobs", "job_status")
        assert col is not None
        assert col.role == "dimension"
        assert col.name == "JobStatus"
