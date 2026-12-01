from knowledge_base.governance.schema_catalog import SchemaCatalog


def test_nested_v1_foreign_keys_are_normalized_and_parsed():
    snapshot = {
        "dialect": "mysql",
        "tables": {
            "orders": {
                "columns": [
                    {"name": "customer_id", "type": "BIGINT", "nullable": False, "default": "0"},
                ],
                "foreign_keys": [
                    {"column": "customer_id", "ref_table": "customers", "ref_column": "id"},
                ],
            },
            "customers": {"columns": [{"name": "id", "type": "BIGINT", "primary_key": True}]},
        },
    }

    normalized = SchemaCatalog.normalize_snapshot(snapshot)
    catalog = SchemaCatalog.from_snapshot(snapshot)

    assert normalized["schema_snapshot_version"] == 2
    assert "foreign_keys" not in normalized["tables"]["orders"]
    assert normalized["foreign_keys"] == [{
        "constraint_name": None,
        "left_table": "orders",
        "left_columns": ["customer_id"],
        "right_table": "customers",
        "right_columns": ["id"],
    }]
    assert catalog.foreign_keys[0].left_table == "orders"
    assert catalog.get_table("orders").get_column("customer_id").default == "0"
    assert catalog.get_table("customers").get_column("id").is_primary_key is True


def test_v2_foreign_keys_are_deduplicated_without_table_local_copy():
    fk = {
        "left_table": "orders",
        "left_columns": ["customer_id"],
        "right_table": "customers",
        "right_columns": ["id"],
    }
    snapshot = {
        "schema_snapshot_version": 2,
        "tables": {"orders": {"columns": []}, "customers": {"columns": []}},
        "foreign_keys": [fk, dict(fk)],
    }

    normalized = SchemaCatalog.normalize_snapshot(snapshot)

    assert len(normalized["foreign_keys"]) == 1


def test_render_ddl_includes_declared_foreign_keys():
    catalog = SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "orders": {
                "columns": [
                    {"name": "order_id", "type": "CHAR(32)", "primary_key": True},
                    {"name": "customer_id", "type": "CHAR(32)"},
                ],
            },
            "customers": {
                "columns": [{"name": "customer_id", "type": "CHAR(32)", "primary_key": True}],
            },
        },
        "foreign_keys": [{
            "constraint_name": "fk_orders_customer",
            "left_table": "orders",
            "left_columns": ["customer_id"],
            "right_table": "customers",
            "right_columns": ["customer_id"],
        }],
    })

    ddl = catalog.render_ddl_for_agents()
    assert "CONSTRAINT `fk_orders_customer` FOREIGN KEY (`customer_id`)" in ddl
    assert "REFERENCES `customers` (`customer_id`)" in ddl


def test_parse_mysql_schema_dump_keeps_foreign_keys():
    from services.tres_proxy import parse_mysql_schema_dump

    sql = """
    -- Database: `olist_test`
    CREATE TABLE `orders` (
      `order_id` char(32) NOT NULL,
      `customer_id` char(32) NOT NULL,
      PRIMARY KEY (`order_id`),
      CONSTRAINT `fk_orders_customer` FOREIGN KEY (`customer_id`) REFERENCES `customers` (`customer_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    CREATE TABLE `customers` (
      `customer_id` char(32) NOT NULL,
      PRIMARY KEY (`customer_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
    """
    _, tables = parse_mysql_schema_dump(sql)
    by_name = {t["table_name"]: t for t in tables}
    fks = by_name["orders"]["schema_info"]["foreign_keys"]
    assert len(fks) == 1
    assert fks[0]["constraint_name"] == "fk_orders_customer"
    assert fks[0]["column"] == "customer_id"
    assert fks[0]["ref_table"] == "customers"
    assert fks[0]["ref_column"] == "customer_id"
