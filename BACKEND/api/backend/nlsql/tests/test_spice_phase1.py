"""Tests for Spice Phase 1 client, spicepod naming, and group routing."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nlsql.group_grounding import route_group_after_grounding, route_outer_after_supervisor_group
from services.connection_groups.spicepod import (
    annotate_schema_card_with_spice_names,
    build_spicepod_document,
    spice_dataset_name,
    spicepod_to_yaml,
)
from services.spice_client import SpiceClientError, _normalize_rows, execute_spice_sql


class TestSpiceDatasetName:
    def test_stable_prefix(self):
        assert spice_dataset_name(12, "Users") == "c12_users"
        assert spice_dataset_name(12, "order-items") == "c12_order_items"


class TestPickAnchorPrefersSql:
    def test_sql_preferred_over_mongo_primary(self):
        from services.connection_groups.chat_binding import pick_anchor_connection

        mongo = SimpleNamespace(id=345, type="mongodb")
        mysql = SimpleNamespace(id=346, type="mysql")
        group = SimpleNamespace(
            members=[
                SimpleNamespace(role="primary", connection=mongo),
                SimpleNamespace(role="member", connection=mysql),
            ]
        )
        assert pick_anchor_connection(group) is mysql

    def test_primary_sql_kept(self):
        from services.connection_groups.chat_binding import pick_anchor_connection

        mysql = SimpleNamespace(id=1, type="mysql")
        mongo = SimpleNamespace(id=2, type="mongodb")
        group = SimpleNamespace(
            members=[
                SimpleNamespace(role="primary", connection=mysql),
                SimpleNamespace(role="member", connection=mongo),
            ]
        )
        assert pick_anchor_connection(group) is mysql


class TestNormalizeRows:
    def test_v1_json_envelope(self):
        rows = _normalize_rows({"row_count": 2, "data": [{"a": 1}, {"a": 2}]})
        assert rows == [{"a": 1}, {"a": 2}]

    def test_bare_list(self):
        assert _normalize_rows([{"x": 1}]) == [{"x": 1}]

    def test_empty_row_count(self):
        assert _normalize_rows({"row_count": 0}) == []


@pytest.mark.asyncio
async def test_execute_spice_sql_posts_plain_text():
    mock_response = MagicMock()
    mock_response.is_error = False
    mock_response.status_code = 200
    mock_response.json.return_value = {"data": [{"n": 2}], "row_count": 1}
    mock_response.text = ""

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("services.spice_client.httpx.AsyncClient", return_value=mock_client):
        with patch("services.spice_client.settings") as mock_settings:
            mock_settings.SPICE_URL = "http://127.0.0.1:8090"
            mock_settings.SPICE_SQL_PATH = "/v1/sql"
            mock_settings.SPICE_TIMEOUT_SECONDS = 30.0
            rows = await execute_spice_sql("SELECT 1 AS n")

    assert rows == [{"n": 2}]
    kwargs = mock_client.post.await_args
    assert kwargs.args[0] == "http://127.0.0.1:8090/v1/sql"
    assert kwargs.kwargs["headers"]["Accept"] == "application/vnd.spiceai.sql.v1+json"


@pytest.mark.asyncio
async def test_execute_spice_sql_http_error():
    mock_response = MagicMock()
    mock_response.is_error = True
    mock_response.status_code = 500
    mock_response.text = "boom"

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with patch("services.spice_client.httpx.AsyncClient", return_value=mock_client):
        with patch("services.spice_client.settings") as mock_settings:
            mock_settings.SPICE_URL = "http://127.0.0.1:8090"
            mock_settings.SPICE_SQL_PATH = "/v1/sql"
            mock_settings.SPICE_TIMEOUT_SECONDS = 30.0
            with pytest.raises(SpiceClientError):
                await execute_spice_sql("SELECT 1")


class TestSpicepodBuild:
    def test_builds_mysql_and_mongo_datasets(self):
        group = SimpleNamespace(id=7)
        mysql = SimpleNamespace(
            id=1,
            type="mysql",
            host="localhost",
            port=3306,
            database="demo",
            username="root",
            encrypted_password="enc",
            ssl_mode="prefer",
            schema_name=None,
        )
        mongo = SimpleNamespace(
            id=2,
            type="mongodb",
            host="localhost",
            port=27017,
            database="demo",
            username="spice",
            encrypted_password="enc",
            ssl_mode=None,
            schema_name=None,
        )
        schema_card = {
            "members": [
                {"connection_id": 1, "tables": {"users": [{"field": "id"}]}},
                {"connection_id": 2, "tables": {"chats": [{"field": "user_id"}]}},
            ]
        }
        with patch(
            "services.connection_groups.spicepod.decrypt_password",
            return_value="secret",
        ):
            spicepod, env_secrets, catalog = build_spicepod_document(
                group, [mysql, mongo], schema_card=schema_card
            )

        names = {d["name"] for d in spicepod["datasets"]}
        assert names == {"c1_users", "c2_chats"}
        assert env_secrets["SPICE_CONN_1_PASS"] == "secret"
        assert env_secrets["SPICE_CONN_2_PASS"] == "secret"
        yaml_text = spicepod_to_yaml(spicepod)
        assert "mysql:demo.users" in yaml_text
        assert "mongodb:chats" in yaml_text
        assert "${secrets:SPICE_CONN_1_PASS}" in yaml_text

    def test_mongo_uri_host_emits_hostname_only(self):
        group = SimpleNamespace(id=7)
        mongo = SimpleNamespace(
            id=395,
            type="mongodb",
            host="mongodb://whatsyoura-uat:secret@10.0.1.33:27017/whatsyoura-uat",
            port=27017,
            database="whatsyoura-uat",
            username="whatisyoura_uat",
            encrypted_password="enc",
            ssl_mode=None,
            schema_name=None,
        )
        schema_card = {
            "members": [
                {
                    "connection_id": 395,
                    "tables": {"business_employee_archives": [{"field": "_id"}]},
                },
            ]
        }
        with patch(
            "services.connection_groups.spicepod.decrypt_password",
            return_value="secret",
        ):
            spicepod, _env, _catalog = build_spicepod_document(
                group, [mongo], schema_card=schema_card
            )

        params = spicepod["datasets"][0]["params"]
        assert params["mongodb_host"] == "10.0.1.33"
        assert params["mongodb_port"] == "27017"
        assert params["mongodb_db"] == "whatsyoura-uat"
        assert params["mongodb_user"] == "whatisyoura_uat"
        assert params["mongodb_sslmode"] == "disabled"
        assert "mongodb://" not in params["mongodb_host"]

    def test_atlas_srv_host_requires_tls(self):
        group = SimpleNamespace(id=7)
        mongo = SimpleNamespace(
            id=402,
            type="mongodb",
            host="mongodb+srv://polyglottest.1pfykqx.mongodb.net/commere_mongo",
            port=27017,
            database="commere_mongo",
            username="atlas_user",
            encrypted_password="enc",
            ssl_mode="prefer",
            schema_name=None,
        )
        schema_card = {
            "members": [
                {"connection_id": 402, "tables": {"customers": [{"field": "_id"}]}},
            ]
        }
        with patch(
            "services.connection_groups.spicepod.decrypt_password",
            return_value="secret",
        ):
            spicepod, _env, _catalog = build_spicepod_document(
                group, [mongo], schema_card=schema_card
            )

        params = spicepod["datasets"][0]["params"]
        assert params["mongodb_host"] == "polyglottest.1pfykqx.mongodb.net"
        assert params["mongodb_sslmode"] == "required"

    def test_rewrite_connector_host_docker_internal(self):
        from services.connection_groups.spicepod import rewrite_connector_host

        with patch(
            "config.settings.SPICE_CONNECTOR_HOST_MAP",
            "host.docker.internal:127.0.0.1",
            create=True,
        ):
            assert rewrite_connector_host("host.docker.internal") == "127.0.0.1"
            assert rewrite_connector_host("192.168.1.172") == "192.168.1.172"

    def test_rewrite_connector_host_spice_in_docker(self):
        from services.connection_groups.spicepod import rewrite_connector_host

        with patch(
            "config.settings.SPICE_CONNECTOR_HOST_MAP",
            "127.0.0.1:host.docker.internal,localhost:host.docker.internal",
            create=True,
        ):
            assert rewrite_connector_host("127.0.0.1") == "host.docker.internal"
            assert rewrite_connector_host("localhost") == "host.docker.internal"
            assert rewrite_connector_host("192.168.1.172") == "192.168.1.172"

    def test_annotate_schema_card(self):
        card = {
            "members": [
                {"connection_id": 1, "tables": {"users": []}},
            ]
        }
        out = annotate_schema_card_with_spice_names(
            card,
            [{"connection_id": 1, "table": "users", "spice_name": "c1_users"}],
        )
        assert out["members"][0]["spice_tables"]["users"] == "c1_users"
        assert out["spice_catalog"][0]["spice_name"] == "c1_users"

    def test_rewrite_sql_for_spice(self):
        from services.connection_groups.spicepod import rewrite_sql_for_spice

        card = {
            "spice_catalog": [
                {"connection_id": 345, "table": "chats", "spice_name": "c345_chats"},
                {"connection_id": 346, "table": "users", "spice_name": "c346_users"},
            ]
        }
        sql = (
            "SELECT u.name, COUNT(*) AS n FROM chats c "
            "JOIN users u ON c.user_id = u.id GROUP BY u.name"
        )
        out = rewrite_sql_for_spice(sql, card)
        assert "c345_chats" in out
        assert "c346_users" in out
        assert " chats " not in f" {out} "
        assert " users " not in f" {out} "
        # column refs untouched
        assert "user_id" in out
        assert "c345_chats" in rewrite_sql_for_spice(
            "SELECT * FROM spice.public.chats", card
        )
        # MySQL backticks stripped; aliases preserved
        out_bt = rewrite_sql_for_spice(
            "SELECT `u`.`name`, COUNT(*) FROM `chats` `c` "
            "JOIN `users` `u` ON `c`.`user_id` = `u`.`id`",
            card,
        )
        assert "c345_chats" in out_bt and "c346_users" in out_bt
        assert "u.name" in out_bt.replace("`", "")
        assert "user_id" in out_bt

    def test_rewrite_correlated_exists_to_in_for_spice(self):
        from services.connection_groups.spicepod import (
            rewrite_correlated_exists_to_in,
            rewrite_sql_for_spice,
        )

        sql = """
        SELECT c.customer_name, s.total_spending
        FROM (
          SELECT o.customer_id,
                 SUM(oi.quantity * oi.unit_price) AS total_spending
          FROM order_items oi
          JOIN orders o ON oi.order_id = o.order_id
          GROUP BY o.customer_id
        ) s
        JOIN customers c ON s.customer_id = c.customer_id
        WHERE s.total_spending > 50000
          AND EXISTS (
            SELECT 1 FROM shipments sh
            WHERE sh.customer_id = c.customer_id
              AND sh.status = 'in_transit'
          )
        """
        rewritten = rewrite_correlated_exists_to_in(sql)
        assert "EXISTS" not in rewritten.upper()
        assert "IN (" in rewritten.upper() or " IN(" in rewritten.upper()
        assert "in_transit" in rewritten
        assert "c.customer_id" in rewritten or "customer_id" in rewritten

        card = {
            "spice_catalog": [
                {
                    "connection_id": 357,
                    "table": "customers",
                    "spice_name": "c357_customers",
                },
                {
                    "connection_id": 357,
                    "table": "orders",
                    "spice_name": "c357_orders",
                },
                {
                    "connection_id": 357,
                    "table": "order_items",
                    "spice_name": "c357_order_items",
                },
                {
                    "connection_id": 359,
                    "table": "shipments",
                    "spice_name": "c359_shipments",
                },
            ]
        }
        out = rewrite_sql_for_spice(sql, card, preferred_connection_id=357)
        assert "EXISTS" not in out.upper()
        assert "c359_shipments" in out
        assert "c357_customers" in out

    def test_rewrite_dual_home_customers_keeps_mysql_and_mongo(self):
        """Same logical name on two engines must not collapse to one dataset."""
        from services.connection_groups.spicepod import (
            assert_spice_sql_in_group,
            group_allowed_spice_names,
            rewrite_sql_for_spice,
        )

        card = {
            "spice_catalog": [
                {
                    "connection_id": 357,
                    "engine": "mysql",
                    "table": "customers",
                    "spice_name": "c357_customers",
                },
                {
                    "connection_id": 357,
                    "engine": "mysql",
                    "table": "orders",
                    "spice_name": "c357_orders",
                },
                {
                    "connection_id": 359,
                    "engine": "mongodb",
                    "table": "customers",
                    "spice_name": "c359_customers",
                },
            ]
        }
        sql = (
            "SELECT customers.customer_name, COUNT(DISTINCT orders.order_id) AS n, "
            "c359_customers.loyalty_tier "
            "FROM customers "
            "LEFT JOIN orders ON customers.customer_id = orders.customer_id "
            "LEFT JOIN c359_customers ON customers.customer_id = c359_customers.customer_id "
            "GROUP BY customers.customer_id, customers.customer_name, c359_customers.loyalty_tier"
        )
        out = rewrite_sql_for_spice(
            sql,
            card,
            preferred_connection_id=357,
            table_bindings=[
                {"table": "customers", "connection_id": 357, "engine": "mysql"},
                {"table": "orders", "connection_id": 357, "engine": "mysql"},
                {"table": "c359_customers", "connection_id": 359, "engine": "mongodb"},
            ],
        )
        assert "c357_customers" in out
        assert "c357_orders" in out
        assert "c359_customers" in out
        # Logical qualifiers preserved via AS alias (Spice MySQL pushdown).
        assert re.search(r"c357_customers\s+AS\s+customers", out, re.I)
        assert re.search(r"c357_orders\s+AS\s+orders", out, re.I)
        assert "customers.customer_id" in out
        assert out.count("c359_customers") >= sql.count("c359_customers")
        allowed = group_allowed_spice_names(card)
        assert "c357_customers" in allowed
        assert "c359_customers" in allowed
        assert_spice_sql_in_group(out, card)

    def test_spice_group_isolation_blocks_foreign_datasets(self):
        from services.connection_groups.spicepod import (
            SpiceGroupIsolationError,
            assert_spice_sql_in_group,
            rewrite_sql_for_spice,
        )

        card = {
            "spice_catalog": [
                {"connection_id": 345, "table": "chats", "spice_name": "c345_chats"},
                {"connection_id": 346, "table": "users", "spice_name": "c346_users"},
            ]
        }
        ok = rewrite_sql_for_spice(
            "SELECT * FROM chats c JOIN users u ON c.user_id = u.id", card
        )
        assert_spice_sql_in_group(ok, card)

        try:
            assert_spice_sql_in_group(
                "SELECT * FROM c345_chats c JOIN c999_orders o ON c.id = o.chat_id",
                card,
            )
            raise AssertionError("expected SpiceGroupIsolationError")
        except SpiceGroupIsolationError as exc:
            assert "c999_orders" in str(exc)


@pytest.mark.asyncio
async def test_sync_runtime_spicepod_writes_merged_pod(tmp_path):
    from services.connection_groups import spice_sync

    group = SimpleNamespace(id=7, name="g", members=[], join_edges=[])
    conn = SimpleNamespace(
        id=346,
        type="mysql",
        host="localhost",
        port=3306,
        database="spice_demo",
        username="root",
        encrypted_password="enc",
        ssl_mode="prefer",
        connection_name="demo",
        schema_name=None,
    )

    fake_db = AsyncMock()
    exec_result = MagicMock()
    exec_result.scalars.return_value.unique.return_value.all.return_value = [group]
    fake_db.execute = AsyncMock(return_value=exec_result)

    mock_settings = SimpleNamespace(SPICE_SPICEPOD_DIR=str(tmp_path))

    with patch(
        "services.spice_client.spice_enabled", return_value=True
    ), patch(
        "config.settings", mock_settings
    ), patch(
        "services.connection_groups.chat_binding.list_member_connections",
        return_value=[conn],
    ), patch(
        "services.connection_groups.chat_binding.build_group_schema_card",
        new=AsyncMock(
            return_value={
                "members": [{"connection_id": 346, "tables": {"users": []}}],
            }
        ),
    ), patch(
        "services.connection_groups.spicepod.decrypt_password",
        return_value="secret",
    ):
        out = await spice_sync.sync_runtime_spicepod(fake_db)

    assert out["status"] == "ok"
    assert (tmp_path / "spicepod.yaml").exists()
    text = (tmp_path / "spicepod.yaml").read_text()
    assert "c346_users" in text
    assert "SPICE_CONN_346_PASS" in (tmp_path / ".env").read_text()


class TestGroupRoutingWithSpice:
    def test_post_grounding_forces_multi_hop_when_spice_on(self):
        from nlsql.group_grounding import apply_group_post_grounding

        card = {
            "members": [
                {"connection_id": 345, "tables": {"chats": []}},
                {"connection_id": 346, "tables": {"users": []}},
            ],
            "join_edges": [],
        }
        with patch("nlsql.group_grounding._spice_group_federation_enabled", return_value=True):
            out = apply_group_post_grounding(
                {
                    "group_id": 5,
                    "grounded_connection_ids": [346],
                    "group_member_connection_ids": [345, 346],
                    "group_schema_card": card,
                }
            )
        assert out["group_execution_mode"] == "multi_hop"
        assert out.get("group_join_blocked") is None
        assert out.get("skip_join_guardrail") is True
        assert "final_response" not in out

    def test_spice_dual_home_adds_mongo_customers_for_loyalty_tier(self):
        from nlsql.group_grounding import apply_spice_dual_home_for_uncovered_slots

        card = {
            "members": [
                {
                    "connection_id": 357,
                    "engine": "mysql",
                    "tables": {
                        "customers": [
                            {"field": "customer_id", "type": "int", "is_pk": True},
                            {"field": "customer_name", "type": "varchar"},
                        ],
                        "orders": [
                            {"field": "order_id", "type": "int", "is_pk": True},
                            {"field": "customer_id", "type": "int"},
                        ],
                    },
                },
                {
                    "connection_id": 359,
                    "engine": "mongodb",
                    "tables": {
                        "customers": [
                            {"field": "customer_id", "type": "int"},
                            {"field": "loyalty_tier", "type": "string"},
                        ],
                    },
                },
            ],
            "join_edges": [
                {
                    "from_connection_id": 357,
                    "from_table": "customers",
                    "from_field": "customer_id",
                    "to_connection_id": 359,
                    "to_table": "customers",
                    "to_field": "customer_id",
                    "status": "auto_approved",
                }
            ],
        }
        slots = [
            {
                "slot_id": "dimension:loyalty_tier",
                "slot_type": "dimension",
                "value": "loyalty tier",
                "normalized": "loyalty_tier",
                "hardness": "hard",
                "status": "uncovered",
                "covered_by": None,
                "covered_column": None,
            }
        ]
        out = apply_spice_dual_home_for_uncovered_slots(
            grounded_tables=["orders", "customers"],
            column_context={
                "orders": ["order_id", "customer_id"],
                "customers": ["customer_id", "customer_name"],
            },
            join_conditions=[
                {
                    "from_table": "orders",
                    "from_col": "customer_id",
                    "to_table": "customers",
                    "to_col": "customer_id",
                }
            ],
            slots=slots,
            schema_card=card,
            table_owner_hint={"customers": 357, "orders": 357},
        )
        assert "c359_customers" in out["grounded_tables"]
        assert "loyalty_tier" in out["column_context"]["c359_customers"]
        assert out["table_owner_hint"]["c359_customers"] == 359
        assert slots[0]["status"] == "covered"
        assert slots[0]["covered_by"] == "c359_customers"
        assert any(
            {j["from_table"], j["to_table"]} == {"customers", "c359_customers"}
            or {j["from_table"], j["to_table"]} == {"c359_customers", "customers"}
            for j in out["join_conditions"]
        )

    def test_spice_dual_home_binds_shipment_status_to_mongo_shipments(self):
        from nlsql.group_grounding import (
            _find_schema_card_field,
            apply_spice_dual_home_for_uncovered_slots,
        )

        card = {
            "members": [
                {
                    "connection_id": 357,
                    "engine": "mysql",
                    "tables": {
                        "customers": [
                            {"field": "customer_id", "type": "int", "is_pk": True},
                            {"field": "customer_name", "type": "varchar"},
                        ],
                        "orders": [
                            {"field": "order_id", "type": "int", "is_pk": True},
                            {"field": "customer_id", "type": "int"},
                            {"field": "status", "type": "varchar"},
                        ],
                    },
                },
                {
                    "connection_id": 359,
                    "engine": "mongodb",
                    "tables": {
                        "shipments": [
                            {"field": "shipment_id", "type": "string"},
                            {"field": "customer_id", "type": "int"},
                            {"field": "status", "type": "string"},
                        ],
                    },
                },
            ],
            "join_edges": [
                {
                    "from_connection_id": 357,
                    "from_table": "customers",
                    "from_field": "customer_id",
                    "to_connection_id": 359,
                    "to_table": "shipments",
                    "to_field": "customer_id",
                    "status": "auto_approved",
                }
            ],
        }
        hit = _find_schema_card_field(card, "shipment_status")
        assert hit is not None
        assert hit[0] == 359
        assert hit[1] == "shipments"
        assert hit[2] == "status"

        slots = [
            {
                "slot_id": "filter:shipment_status",
                "slot_type": "filter",
                "value": "shipment_status = in_transit",
                "normalized": "shipment_status",
                "column_hint": "shipment_status",
                "hardness": "hard",
                "status": "uncovered",
                "covered_by": None,
                "covered_column": None,
            }
        ]
        out = apply_spice_dual_home_for_uncovered_slots(
            grounded_tables=["customers", "orders", "shipments"],
            column_context={
                "customers": ["customer_id", "customer_name"],
                "orders": ["order_id", "customer_id", "status"],
                "shipments": [
                    "shipment_id",
                    "customer_id",
                    "status",
                ],
            },
            join_conditions=[
                {
                    "from_table": "customers",
                    "from_col": "customer_id",
                    "to_table": "shipments",
                    "to_col": "customer_id",
                }
            ],
            slots=slots,
            schema_card=card,
            table_owner_hint={
                "customers": 357,
                "orders": 357,
                "shipments": 359,
            },
        )
        assert slots[0]["status"] == "covered"
        assert slots[0]["covered_by"] == "shipments"
        assert slots[0]["covered_column"] == "status"
        assert slots[0]["column_hint"] == "status"

    def test_spice_dual_home_binds_preferred_shopping_channel(self):
        from nlsql.group_grounding import (
            _find_schema_card_field,
            apply_spice_dual_home_for_uncovered_slots,
        )

        card = {
            "members": [
                {
                    "connection_id": 401,
                    "engine": "mysql",
                    "tables": {
                        "customers": [
                            {"field": "customer_id", "type": "int", "is_pk": True},
                            {"field": "customer_name", "type": "varchar"},
                        ],
                    },
                },
                {
                    "connection_id": 402,
                    "engine": "mongodb",
                    "tables": {
                        "customers": [
                            {"field": "customer_id", "type": "int"},
                            {"field": "loyalty_tier", "type": "string"},
                            {"field": "lifetime_value", "type": "int"},
                            {"field": "preferred_channel", "type": "string"},
                        ],
                    },
                },
            ],
            "join_edges": [
                {
                    "from_connection_id": 401,
                    "from_table": "customers",
                    "from_field": "customer_id",
                    "to_connection_id": 402,
                    "to_table": "customers",
                    "to_field": "customer_id",
                    "status": "auto_approved",
                }
            ],
        }
        hit = _find_schema_card_field(card, "preferred shopping channel")
        assert hit is not None
        assert hit[0] == 402
        assert hit[2] == "preferred_channel"

        slots = [
            {
                "slot_id": "dimension:preferred_shopping_channel",
                "slot_type": "dimension",
                "value": "preferred shopping channel",
                "normalized": "preferred_shopping_channel",
                "column_hint": "preferred_shopping_channel",
                "hardness": "hard",
                "status": "uncovered",
                "covered_by": None,
                "covered_column": None,
            }
        ]
        out = apply_spice_dual_home_for_uncovered_slots(
            grounded_tables=["customers", "orders", "c402_customers"],
            column_context={
                "customers": ["customer_id", "customer_name"],
                "c402_customers": ["customer_id", "loyalty_tier", "lifetime_value"],
            },
            join_conditions=[
                {
                    "from_table": "customers",
                    "from_col": "customer_id",
                    "to_table": "c402_customers",
                    "to_col": "customer_id",
                }
            ],
            slots=slots,
            schema_card=card,
            table_owner_hint={"customers": 401, "c402_customers": 402},
        )
        assert slots[0]["status"] == "covered"
        assert slots[0]["covered_column"] == "preferred_channel"
        assert "preferred_channel" in out["column_context"]["c402_customers"]
        assert out["added_tables"] == []

    def test_multi_hop_uses_planner_when_spice_on(self):
        with patch("nlsql.group_grounding._spice_group_federation_enabled", return_value=True):
            assert (
                route_group_after_grounding(
                    {"group_id": 1, "group_execution_mode": "multi_hop"}
                )
                == "planner"
            )

    def test_multi_hop_uses_hop_planner_when_spice_off(self):
        with patch("nlsql.group_grounding._spice_group_federation_enabled", return_value=False):
            assert (
                route_group_after_grounding(
                    {"group_id": 1, "group_execution_mode": "multi_hop"}
                )
                == "group_hop_planner"
            )

    def test_outer_skips_hop_executer_when_spice_on(self):
        with patch("nlsql.group_grounding._spice_group_federation_enabled", return_value=True):
            assert (
                route_outer_after_supervisor_group(
                    {
                        "group_execution_mode": "multi_hop",
                        "hop_plan": [{"connection_id": 1}],
                    }
                )
                is None
            )

    def test_outer_hop_executer_when_spice_off(self):
        with patch("nlsql.group_grounding._spice_group_federation_enabled", return_value=False):
            assert (
                route_outer_after_supervisor_group(
                    {
                        "group_execution_mode": "multi_hop",
                        "hop_plan": [{"connection_id": 1}],
                    }
                )
                == "group_hop_executer"
            )

    def test_prove_and_project_keeps_unproved_when_federated(self):
        from nlsql.commitment.types import SchemaCommitment
        from nlsql.supervisor.grounding_node import _prove_and_project

        commitments = [
            SchemaCommitment(table="notifications", hard=True, commit_reason="hard_precommit"),
            SchemaCommitment(table="task_userdetails", hard=True, commit_reason="hard_precommit"),
        ]
        tables = ["notifications", "task_userdetails"]
        proofs, projections = _prove_and_project(
            catalog=None,
            governed_graph=None,
            approved_sql=[],
            commitments=commitments,
            candidates=[],
            committed_tables=tables,
            column_types={},
            allow_federated_unproved=True,
        )
        assert proofs.status == "not_needed"
        assert set(tables) == {"notifications", "task_userdetails"}
        assert {c.table for c in commitments} == {"notifications", "task_userdetails"}
        assert set(projections["grounded_tables"]) == {
            "notifications",
            "task_userdetails",
        }

    def test_phase3_keeps_unproved_when_spice_federated(self):
        from nlsql.commitment.types import SchemaCommitment
        from nlsql.supervisor.phase3_assembler import _drop_unproved_join_extras
        from nlsql.commitment.types import JoinProofSet

        commitments = [
            SchemaCommitment(table="notifications", hard=True),
            SchemaCommitment(table="task_userdetails", hard=True),
        ]
        tables, kept, proof = _drop_unproved_join_extras(
            ["notifications", "task_userdetails"],
            commitments,
            JoinProofSet(status="unproved_join"),
            None,
            keep_federated_unproved=True,
        )
        assert set(tables) == {"notifications", "task_userdetails"}
        assert {c.table for c in kept} == {"notifications", "task_userdetails"}
        assert proof is not None and proof.status == "not_needed"


@pytest.mark.asyncio
async def test_executer_spice_branch():
    from nlsql.post_graph import executer as executer_mod

    state = {
        "generated_sql": "SELECT 1 AS n",
        "group_id": 9,
        "group_execution_mode": "multi_hop",
        "connection_id": "1",
        # The group isolation check runs before execution and fails closed
        # when the group has no registered Spice datasets. Production always
        # supplies the schema card; without it the executor correctly
        # refuses to run rather than executing against another group's
        # datasets.
        "group_schema_card": {
            "members": [
                {"connection_id": 1, "engine": "mysql", "tables": {"orders": [{"field": "id"}]}},
            ],
            "spice_catalog": [
                {
                    "connection_id": 1,
                    "table": "orders",
                    "spice_name": "c1_orders",
                    "engine": "mysql",
                },
            ],
        },
    }
    with patch.object(executer_mod, "spice_enabled", return_value=True), patch.object(
        executer_mod, "execute_spice_sql", AsyncMock(return_value=[{"n": 1}])
    ), patch.object(executer_mod, "adispatch_custom_event", AsyncMock()), patch.object(
        executer_mod, "estimate_query_timeout_seconds", return_value=10
    ):
        result = await executer_mod.executer_node(state)

    assert result["rows_count"] == 1
    assert result["query_result"] == [{"n": 1}]
    assert result["execution_error"] is None
