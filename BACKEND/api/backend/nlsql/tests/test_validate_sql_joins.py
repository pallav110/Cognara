"""Unit tests for services.sql_guardrails.validate_sql_joins."""
import pytest

from services.sql_guardrails import validate_sql_joins

_APPROVED = [
    {"from_table": "orders", "to_table": "customers"},
    {"from_table": "orders", "to_table": "order_items"},
]


class TestValidateSqlJoins:
    def test_approved_edge_passes(self):
        sql = (
            "SELECT o.id, c.name FROM orders o "
            "INNER JOIN customers c ON o.customer_id = c.id"
        )
        assert validate_sql_joins(sql, _APPROVED, dialect="postgresql") == []

    def test_unapproved_edge_fails(self):
        sql = (
            "SELECT o.id, i.total FROM orders o "
            "INNER JOIN invoices i ON o.id = i.order_id"
        )
        errors = validate_sql_joins(sql, _APPROVED, dialect="postgresql")
        assert len(errors) == 1
        assert "Unapproved join" in errors[0]
        assert "invoices" in errors[0]

    def test_no_joins_passes(self):
        sql = "SELECT id, name FROM orders WHERE status = 'open'"
        assert validate_sql_joins(sql, _APPROVED, dialect="postgresql") == []

    def test_schema_qualified_and_aliases_normalized(self):
        sql = (
            "SELECT a.id FROM `public`.`orders` a "
            "JOIN \"customers\" b ON a.customer_id = b.id"
        )
        assert validate_sql_joins(sql, _APPROVED, dialect="mysql") == []

    def test_empty_approved_rejects_any_join(self):
        sql = "SELECT * FROM orders o JOIN customers c ON o.customer_id = c.id"
        errors = validate_sql_joins(sql, [], dialect="postgresql")
        assert len(errors) == 1
        assert "orders" in errors[0] and "customers" in errors[0]

    def test_chained_joins_each_edge_checked(self):
        sql = (
            "SELECT * FROM orders o "
            "JOIN order_items oi ON o.id = oi.order_id "
            "JOIN products p ON oi.product_id = p.id"
        )
        errors = validate_sql_joins(sql, _APPROVED, dialect="postgresql")
        assert any("products" in e for e in errors)

    def test_single_source_cte_resolves_to_physical_table(self):
        sql = (
            "WITH recent AS (SELECT id FROM orders) "
            "SELECT r.id FROM recent r JOIN customers c ON r.id = c.id"
        )
        errors = validate_sql_joins(sql, _APPROVED, dialect="postgresql")
        assert errors == []

    def test_join_inside_cte_is_validated(self):
        sql = (
            "WITH recent AS ("
            "SELECT o.id FROM orders o JOIN invoices i ON o.id = i.order_id"
            ") SELECT id FROM recent"
        )
        errors = validate_sql_joins(sql, _APPROVED, dialect="postgresql")
        assert len(errors) == 1
        assert "invoices" in errors[0]

    def test_parse_failure_returns_soft_error(self):
        errors = validate_sql_joins("SELECT {{{", _APPROVED, dialect="postgresql")
        assert len(errors) == 1
        assert "parse" in errors[0].lower()

    def test_connected_component_does_not_allow_shortcut_edge(self):
        sql = (
            "SELECT c.id FROM customers c "
            "INNER JOIN order_items oi ON c.customer_id = oi.customer_id "
            "INNER JOIN orders o ON oi.order_id = o.order_id"
        )
        approved = [
            {"from_table": "customers", "to_table": "orders"},
            {"from_table": "orders", "to_table": "order_items"},
        ]
        errors = validate_sql_joins(
            sql,
            approved,
            grounded_tables=["customers", "orders", "order_items"],
            allow_connected_grounded=True,
        )
        assert len(errors) == 1
        assert "customers ↔ order_items" in errors[0]

    def test_disconnected_grounded_pair_still_blocked(self):
        sql = (
            "SELECT c.id FROM customers c "
            "INNER JOIN order_reviews r ON c.customer_id = r.customer_id"
        )
        approved = [{"from_table": "customers", "to_table": "orders"}]
        errors = validate_sql_joins(
            sql,
            approved,
            grounded_tables=["customers", "orders", "order_reviews"],
            allow_connected_grounded=True,
        )
        assert len(errors) == 1
        assert "order_reviews" in errors[0]

    def test_chained_join_does_not_invent_phantom_edges(self):
        """customers ⋈ orders ⋈ order_payments must not invent customers↔order_payments."""
        sql = (
            "SELECT c.customer_id, SUM(op.payment_value) AS total_spend "
            "FROM customers c "
            "INNER JOIN orders o ON c.customer_id = o.customer_id "
            "INNER JOIN order_payments op ON o.order_id = op.order_id "
            "GROUP BY c.customer_id ORDER BY total_spend DESC LIMIT 10"
        )
        approved = [
            {"from_table": "customers", "to_table": "orders"},
            {"from_table": "orders", "to_table": "order_payments"},
        ]
        assert validate_sql_joins(sql, approved, dialect="postgresql") == []
        # Without the connected-component escape hatch, phantom clique edges would fail.
        assert validate_sql_joins(
            sql,
            approved,
            dialect="postgresql",
            grounded_tables=["customers", "orders", "order_payments"],
            allow_connected_grounded=False,
        ) == []

    def test_chained_join_still_blocks_true_unapproved_edge(self):
        sql = (
            "SELECT c.customer_id FROM customers c "
            "INNER JOIN orders o ON c.customer_id = o.customer_id "
            "INNER JOIN order_payments op ON o.order_id = op.order_id"
        )
        approved = [{"from_table": "customers", "to_table": "orders"}]
        errors = validate_sql_joins(sql, approved, dialect="postgresql")
        assert len(errors) == 1
        assert "order_payments ↔ orders" in errors[0]
        assert not any("customers ↔ order_payments" in e for e in errors)

    def test_multi_table_cte_cross_join_is_not_a_physical_edge(self):
        """Incident: seller_metrics ↔ order_reviews was a CTE alias false positive."""
        sql = """
        WITH seller_metrics AS (
          SELECT
            s.seller_id,
            SUM(oi.price) AS total_revenue,
            AVG(orv.review_score) AS avg_review_score
          FROM order_items oi
          INNER JOIN sellers s ON oi.seller_id = s.seller_id
          INNER JOIN order_reviews orv ON oi.order_id = orv.order_id
          GROUP BY s.seller_id
        ),
        overall_rating AS (
          SELECT AVG(review_score) AS overall_avg_review_score
          FROM order_reviews
        )
        SELECT sm.seller_id, sm.total_revenue, sm.avg_review_score
        FROM seller_metrics sm
        CROSS JOIN overall_rating oar
        WHERE sm.avg_review_score < oar.overall_avg_review_score
        ORDER BY sm.total_revenue DESC
        LIMIT 1000
        """
        approved = [
            {"from_table": "order_items", "to_table": "sellers"},
            {"from_table": "order_items", "to_table": "order_reviews"},
        ]
        errors = validate_sql_joins(sql, approved, dialect="mysql")
        assert errors == []
        assert not any("seller_metrics" in e for e in errors)

    def test_unapproved_join_inside_cte_still_fails(self):
        sql = (
            "WITH metrics AS ("
            "SELECT o.id FROM orders o JOIN invoices i ON o.id = i.order_id"
            ") SELECT id FROM metrics"
        )
        errors = validate_sql_joins(sql, _APPROVED, dialect="postgresql")
        assert len(errors) == 1
        assert "invoices" in errors[0]
        assert "seller_metrics" not in errors[0]

    def test_cte_on_join_to_unrelated_table_still_fails(self):
        sql = (
            "WITH metrics AS ("
            "SELECT oi.order_id FROM order_items oi "
            "JOIN sellers s ON oi.seller_id = s.seller_id"
            ") SELECT m.order_id FROM metrics m "
            "JOIN invoices i ON m.order_id = i.order_id"
        )
        approved = [
            {"from_table": "order_items", "to_table": "sellers"},
        ]
        errors = validate_sql_joins(sql, approved, dialect="postgresql")
        assert len(errors) == 1
        assert "invoices" in errors[0]
        assert not any("metrics" in e for e in errors)

    def test_cte_on_join_to_lineage_neighbor_passes(self):
        sql = (
            "WITH metrics AS ("
            "SELECT oi.order_id FROM order_items oi "
            "JOIN sellers s ON oi.seller_id = s.seller_id"
            ") SELECT m.order_id FROM metrics m "
            "JOIN order_reviews r ON m.order_id = r.order_id"
        )
        approved = [
            {"from_table": "order_items", "to_table": "sellers"},
            {"from_table": "order_items", "to_table": "order_reviews"},
        ]
        assert validate_sql_joins(sql, approved, dialect="postgresql") == []


class TestJoinColumnPredicates:
    def test_wrong_join_columns_fail_when_pairs_required(self):
        approved = [
            {
                "from_table": "orders",
                "to_table": "customers",
                "pairs": [["customer_id", "id"]],
            }
        ]
        sql = (
            "SELECT o.id, c.name FROM orders o "
            "INNER JOIN customers c ON o.id = c.id"
        )
        errors = validate_sql_joins(sql, approved, dialect="postgresql")
        assert len(errors) == 1
        assert "predicate mismatch" in errors[0].lower()

    def test_composite_join_columns_must_all_match(self):
        approved = [
            {
                "from_table": "line_items",
                "to_table": "accounts",
                "pairs": [
                    ["tenant_id", "tenant_id"],
                    ["account_id", "account_id"],
                ],
            }
        ]
        good_sql = (
            "SELECT li.id FROM line_items li "
            "JOIN accounts a ON li.tenant_id = a.tenant_id "
            "AND li.account_id = a.account_id"
        )
        assert validate_sql_joins(good_sql, approved, dialect="postgresql") == []

        bad_sql = (
            "SELECT li.id FROM line_items li "
            "JOIN accounts a ON li.tenant_id = a.tenant_id"
        )
        errors = validate_sql_joins(bad_sql, approved, dialect="postgresql")
        assert len(errors) == 1
        assert "predicate mismatch" in errors[0].lower()


class TestExtractJoinPathsFromSql:
    def test_resolves_aliases_to_physical_tables(self):
        from services.sql_guardrails import extract_join_paths_from_sql

        sql = (
            "SELECT c.customer_id, SUM(op.payment_value) AS total_spend "
            "FROM customers c "
            "INNER JOIN orders o ON c.customer_id = o.customer_id "
            "INNER JOIN order_payments op ON o.order_id = op.order_id "
            "GROUP BY c.customer_id LIMIT 10"
        )
        paths = extract_join_paths_from_sql(sql, dialect="postgresql")
        pairs = {frozenset({p["from_table"], p["to_table"]}) for p in paths}
        assert frozenset({"customers", "orders"}) in pairs
        assert frozenset({"order_payments", "orders"}) in pairs
        assert frozenset({"c", "o"}) not in pairs

    def test_cte_join_stamps_lineage_edges_and_passes_guardrail(self):
        from services.sql_guardrails import extract_join_paths_from_sql, validate_sql_joins

        sql = (
            "WITH order_totals AS ("
            "SELECT o.order_id, o.customer_id, SUM(op.payment_value) AS order_payment_total "
            "FROM orders o INNER JOIN order_payments op ON o.order_id = op.order_id "
            "GROUP BY o.order_id, o.customer_id"
            "), customer_totals AS ("
            "SELECT c.customer_id, c.customer_unique_id, COUNT(*) AS total_orders, "
            "SUM(ot.order_payment_total) AS total_spending "
            "FROM customers c INNER JOIN order_totals ot ON c.customer_id = ot.customer_id "
            "GROUP BY c.customer_id, c.customer_unique_id"
            ") SELECT customer_id, total_spending FROM customer_totals "
            "ORDER BY total_spending DESC LIMIT 10"
        )
        paths = extract_join_paths_from_sql(sql, dialect="postgresql")
        pairs = {frozenset({p["from_table"], p["to_table"]}) for p in paths}
        assert frozenset({"orders", "order_payments"}) in pairs
        assert (
            frozenset({"customers", "orders"}) in pairs
            or frozenset({"customers", "order_payments"}) in pairs
        )
        assert validate_sql_joins(sql, paths, dialect="postgresql") == []

    def test_physical_tables_exclude_cte_aliases(self):
        from services.sql_guardrails import extract_physical_tables_from_sql

        sql = (
            "WITH order_totals AS ("
            "SELECT o.order_id FROM orders o "
            "INNER JOIN order_payments op ON o.order_id = op.order_id"
            ") SELECT customer_id FROM customers c "
            "INNER JOIN order_totals ot ON c.customer_id = ot.customer_id"
        )
        tables = set(extract_physical_tables_from_sql(sql, dialect="postgresql"))
        assert {"orders", "order_payments", "customers"} <= tables
        assert "order_totals" not in tables

    def test_empty_sql_returns_no_paths(self):
        from services.sql_guardrails import extract_join_paths_from_sql

        assert extract_join_paths_from_sql("") == []
        assert extract_join_paths_from_sql("SELECT 1") == []
