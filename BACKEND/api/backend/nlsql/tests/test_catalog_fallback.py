from types import SimpleNamespace
from unittest.mock import patch

import pytest

from knowledge_base.governance.schema_catalog import SchemaCatalog
from nlsql.commitment.catalog_fallback import (
    catalog_to_live_slice,
    load_published_catalog_fallback,
    merge_catalog_slices,
)


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _Session:
    def __init__(self, run):
        self.run = run

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _statement):
        return _Result(self.run)


def test_published_catalog_preserves_comments_keys_and_foreign_keys():
    catalog = SchemaCatalog.from_snapshot({
        "tables": {
            "sales.orders": {
                "table_comment": "Authoritative source comment",
                "columns": [
                    {
                        "name": "order_id",
                        "type": "bigint",
                        "nullable": False,
                        "is_primary_key": True,
                    },
                    {
                        "name": "customer_id",
                        "type": "bigint",
                        "column_comment": "Owning customer",
                    },
                ],
            },
            "customers": {
                "columns": [{
                    "name": "customer_id",
                    "type": "bigint",
                    "is_primary_key": True,
                }]
            },
        },
        "foreign_keys": [{
            "left_table": "sales.orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
        }],
    })

    slice_ = catalog_to_live_slice(catalog, ['"sales"."orders"', "customers"])
    assert slice_["pks"]["sales.orders"] == ["order_id"]
    assert slice_["columns"]["sales.orders"][0]["table_comment"] == (
        "Authoritative source comment"
    )
    assert slice_["columns"]["sales.orders"][1]["comment"] == "Owning customer"
    assert len(slice_["fks"]) == 1


def test_live_catalog_remains_authoritative_when_fallback_is_merged():
    live = {
        "columns": {"orders": [{"name": "live_id", "type": "bigint"}]},
        "pks": {"orders": ["live_id"]},
        "unique": {},
        "fks": [],
    }
    fallback = {
        "columns": {
            "orders": [{"name": "stale_id", "type": "int"}],
            "customers": [{"name": "customer_id", "type": "bigint"}],
        },
        "pks": {"orders": ["stale_id"], "customers": ["customer_id"]},
        "unique": {},
        "fks": [],
    }
    merged = merge_catalog_slices(live, fallback)
    assert merged["columns"]["orders"] == live["columns"]["orders"]
    assert merged["pks"]["orders"] == ["live_id"]
    assert merged["pks"]["customers"] == ["customer_id"]


@pytest.mark.asyncio
async def test_published_fallback_rejects_known_schema_fingerprint_mismatch():
    run = SimpleNamespace(
        run_id="run-old",
        schema_fingerprint="old-fingerprint",
        graph_version="g-old",
        schema_snapshot_json={"tables": {}},
    )
    with patch(
        "nlsql.commitment.catalog_fallback.db_manager.SessionLocal",
        return_value=_Session(run),
    ):
        result = await load_published_catalog_fallback(
            company_code="tenant-a",
            connection_id=7,
            tables=["orders"],
            available_tables=["orders"],
            expected_schema_fingerprint="current-fingerprint",
        )

    assert result.usable is False
    assert result.reason == "published_snapshot_fingerprint_mismatch"


@pytest.mark.asyncio
async def test_published_fallback_is_scoped_and_usable_when_version_matches():
    snapshot = {
        "tables": {
            "orders": {
                "columns": [{
                    "name": "order_id",
                    "type": "bigint",
                    "is_primary_key": True,
                }]
            }
        }
    }
    run = SimpleNamespace(
        run_id="run-current",
        schema_fingerprint="current-fingerprint",
        graph_version="g-current",
        schema_snapshot_json=snapshot,
    )
    with patch(
        "nlsql.commitment.catalog_fallback.db_manager.SessionLocal",
        return_value=_Session(run),
    ):
        result = await load_published_catalog_fallback(
            company_code="tenant-a",
            connection_id=7,
            tables=["orders"],
            available_tables=["orders"],
            expected_schema_fingerprint="current-fingerprint",
        )

    assert result.usable is True
    assert result.source == "published_snapshot"
    assert result.run_id == "run-current"
    assert result.live_slice["pks"]["orders"] == ["order_id"]
