"""Tests for post_graph/validator.py — fixes #1, #3, #13."""
import pytest
from unittest.mock import patch, MagicMock, AsyncMock

pytestmark = pytest.mark.asyncio


# ── helpers ──────────────────────────────────────────────────────────────────

def _state(**kw):
    from nlsql.tests.conftest import make_base_state
    return make_base_state(**kw)


async def _run_validator(state_kw: dict, available_tables=None):
    from nlsql.post_graph.validator import validator_node

    state = _state(**state_kw)
    if available_tables is not None:
        state["available_tables"] = available_tables

    with patch("nlsql.post_graph.validator.adispatch_custom_event", new=AsyncMock()), \
         patch("nlsql.post_graph.validator.get_langchain_db", return_value=MagicMock(dialect="sqlite")):
        return await validator_node(state)


# ── Alias normalization ───────────────────────────────────────────────────────

class TestAliasNormalization:
    async def test_normalizes_shadowed_join_qualifiers(self):
        sql = """
            SELECT oi.seller_id
            FROM order_items AS oi
            JOIN orders AS o ON order_items.order_id = orders.order_id
            LIMIT 1000
        """
        res = await _run_validator(
            {
                "generated_sql": sql,
                "structured_intent": {"complexity": "simple"},
                "schema_commitments": [{"table": "order_items"}, {"table": "orders"}],
                "grounded_tables": ["order_items", "orders"],
                "join_conditions": [
                    {
                        "from_table": "order_items",
                        "to_table": "orders",
                        "left_table": "order_items",
                        "right_table": "orders",
                    }
                ],
            },
            available_tables=["order_items", "orders"],
        )
        assert res["validation_passed"], res["validation_errors"]
        normalized = res["generated_sql"].replace("`", "")
        assert "oi.order_id = o.order_id" in normalized
        assert "order_items.order_id" not in normalized

    async def test_blocks_unresolved_alias_scope(self):
        sql = """
            SELECT o1.order_id
            FROM orders AS o1
            JOIN orders AS o2 ON orders.customer_id = o2.customer_id
            LIMIT 1000
        """
        res = await _run_validator(
            {
                "generated_sql": sql,
                "structured_intent": {"complexity": "simple"},
            },
            available_tables=["orders"],
        )
        assert not res["validation_passed"]
        assert any("ALIAS_OUT_OF_SCOPE" in error for error in res["validation_errors"])


# ── Fix #1: guardrails ────────────────────────────────────────────────────────

class TestGuardrails:
    async def test_blocks_delete(self):
        res = await _run_validator({"generated_sql": "DELETE FROM orders WHERE 1=1"})
        assert not res["validation_passed"]
        assert any("DELETE" in e or "destructive" in e.lower() for e in res["validation_errors"])

    async def test_blocks_drop(self):
        res = await _run_validator({"generated_sql": "DROP TABLE orders"})
        assert not res["validation_passed"]

    async def test_blocks_update(self):
        res = await _run_validator({"generated_sql": "UPDATE orders SET status='x'"})
        assert not res["validation_passed"]

    async def test_blocks_insert(self):
        res = await _run_validator({"generated_sql": "INSERT INTO orders VALUES (1,2,3)"})
        assert not res["validation_passed"]

    async def test_allows_select(self):
        res = await _run_validator(
            {"generated_sql": "SELECT order_amount FROM orders LIMIT 100"},
            available_tables=["orders"],
        )
        assert res["validation_passed"], res["validation_errors"]

    async def test_allows_with_cte(self):
        sql = "WITH t AS (SELECT 1) SELECT * FROM t"
        res = await _run_validator({"generated_sql": sql}, available_tables=["orders"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_false_positive_string_literal_not_blocked(self):
        # 'Drop Ship Only' in a WHERE clause — should NOT trigger DROP guard
        sql = "SELECT * FROM orders WHERE status = 'Drop Ship Only' LIMIT 100"
        res = await _run_validator({"generated_sql": sql}, available_tables=["orders"])
        assert res["validation_passed"], res["validation_errors"]

    @pytest.mark.parametrize("sql", [
        "SELECT SLEEP(10) FROM orders",
        "SELECT LOAD_FILE('/etc/passwd') FROM orders",
        "SELECT * FROM orders FOR UPDATE",
    ])
    async def test_blocks_read_side_effects(self, sql):
        res = await _run_validator({"generated_sql": sql}, available_tables=["orders"])
        assert not res["validation_passed"]

    async def test_unknown_table_blocked(self):
        sql = "SELECT * FROM nonexistent_table LIMIT 100"
        res = await _run_validator(
            {"generated_sql": sql},
            available_tables=["orders", "customers"],
        )
        assert not res["validation_passed"]
        assert any("nonexistent_table" in e for e in res["validation_errors"])

    async def test_empty_sql_blocked(self):
        res = await _run_validator({"generated_sql": ""})
        assert not res["validation_passed"]

    async def test_retry_count_incremented_on_failure(self):
        res = await _run_validator({"generated_sql": "DELETE FROM x", "sql_retry_count": 1})
        assert res["sql_retry_count"] == 2

    async def test_blocks_table_outside_schema_commitments(self):
        res = await _run_validator({
            "generated_sql": "SELECT * FROM orders JOIN customers ON orders.customer_id = customers.id",
            "schema_commitments": [{"table": "orders"}],
        }, available_tables=["orders", "customers"])
        assert not res["validation_passed"]
        assert any("outside the committed query scope" in error for error in res["validation_errors"])

    async def test_allows_authorized_bridge_commitment(self):
        res = await _run_validator({
            "generated_sql": (
                "SELECT c.id FROM customers c "
                "JOIN orders o ON c.id = o.customer_id "
                "JOIN order_items oi ON o.id = oi.order_id"
            ),
            "schema_commitments": [
                {"table": "customers"},
                {"table": "orders", "commit_reason": "grow"},
                {"table": "order_items"},
            ],
            "assembled_context": {"p2_grounded": {"join_paths": [
                {"from_table": "customers", "to_table": "orders"},
                {"from_table": "orders", "to_table": "order_items"},
            ]}},
        }, available_tables=["customers", "orders", "order_items"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_approved_early_sql_uses_extracted_grounded_scope(self):
        res = await _run_validator({
            "generated_sql": "SELECT id FROM orders",
            "early_sql": "SELECT id FROM orders",
            "grounded_tables": ["orders"],
            "schema_commitments": [],
        }, available_tables=["orders", "customers"])
        assert res["validation_passed"], res["validation_errors"]


# ── Fix #3: row limit ─────────────────────────────────────────────────────────

class TestRowLimit:
    async def test_limit_injected_when_absent(self):
        sql = "SELECT order_amount FROM orders"
        res = await _run_validator(
            {"generated_sql": sql},
            available_tables=["orders"],
        )
        assert res["validation_passed"]
        assert "LIMIT" in res.get("generated_sql", sql).upper()

    async def test_existing_limit_not_replaced(self):
        sql = "SELECT order_amount FROM orders LIMIT 5"
        res = await _run_validator({"generated_sql": sql}, available_tables=["orders"])
        assert res["validation_passed"]
        # Should not double-add a second LIMIT
        assert res.get("generated_sql", sql).upper().count("LIMIT") == 1

    async def test_delete_not_given_limit(self):
        # Destructive SQL should be rejected, not patched with LIMIT
        res = await _run_validator({"generated_sql": "DELETE FROM orders WHERE 1=1"})
        assert not res["validation_passed"]
        assert "LIMIT" not in str(res.get("generated_sql", "")).upper()


# ── Fix #13: mandatory filter parse ──────────────────────────────────────────

class TestMandatoryFilters:
    def _kb_with_filter(self, filter_sql: str):
        return {
            "joins": [], "metrics": [], "constraints": [],
            "business_rules": [],
            "mandatory_filters": [{"filter_sql": filter_sql, "reason": "security", "table": "orders"}],
            "kpis": [],
        }

    async def test_missing_mandatory_filter_fails(self):
        sql = "SELECT order_amount FROM orders LIMIT 100"
        res = await _run_validator({
            "generated_sql": sql,
            "kb_agent_result": self._kb_with_filter("company_id = 1"),
        }, available_tables=["orders"])
        # company_id is in a filter but not in the WHERE clause
        assert not res["validation_passed"]
        assert any("company_id" in e for e in res["validation_errors"])

    async def test_present_mandatory_filter_passes(self):
        sql = "SELECT order_amount FROM orders WHERE company_id = 1 LIMIT 100"
        res = await _run_validator({
            "generated_sql": sql,
            "kb_agent_result": self._kb_with_filter("company_id = 1"),
        }, available_tables=["orders"])
        # Filter column is in WHERE → should pass (unless LLM check fails, skip for unit)
        assert "company_id" not in " ".join(
            e for e in res["validation_errors"] if "mandatory" in e.lower()
        ), res["validation_errors"]

    async def test_short_col_mandatory_filter_is_enforced(self):
        sql = "SELECT 1 FROM orders LIMIT 100"
        res = await _run_validator({
            "generated_sql": sql,
            "kb_agent_result": self._kb_with_filter("id = 1"),
        }, available_tables=["orders"])
        mand_errors = [e for e in res.get("validation_errors", []) if "mandatory" in e.lower()]
        assert mand_errors

    async def test_mandatory_filter_cannot_be_weakened_by_or_true(self):
        sql = "SELECT order_amount FROM orders WHERE company_id = 1 OR 1 = 1 LIMIT 100"
        res = await _run_validator({
            "generated_sql": sql,
            "kb_agent_result": self._kb_with_filter("company_id = 1"),
        }, available_tables=["orders"])
        assert not res["validation_passed"]
        assert any("mandatory filter" in error.lower() for error in res["validation_errors"])


# ── Join topology guardrail ───────────────────────────────────────────────────

class TestJoinGuardrails:
    def _assembled_with_joins(self, join_paths: list[dict]):
        return {"p2_grounded": {"join_paths": join_paths}}

    async def test_unapproved_join_sets_guardrail_blocked_on_hard_fail(self):
        sql = (
            "SELECT o.id, i.total FROM orders o "
            "INNER JOIN invoices i ON o.id = i.order_id LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "join_planning_failed": True,
            "assembled_context": self._assembled_with_joins([
                {"from_table": "orders", "to_table": "customers"},
            ]),
        }, available_tables=["orders", "invoices", "customers"])
        assert not res["validation_passed"]
        assert res.get("join_guardrail_blocked") is True
        assert res.get("sql_retry_count", 0) == 0
        assert any("Unapproved join" in e for e in res["validation_errors"])

    async def test_wrong_edge_first_offense_retries_with_hint(self):
        sql = (
            "SELECT o.id, i.total FROM orders o "
            "INNER JOIN invoices i ON o.id = i.order_id LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "join_planning_failed": False,
            "sql_retry_count": 0,
            "assembled_context": self._assembled_with_joins([
                {"from_table": "orders", "to_table": "customers"},
            ]),
        }, available_tables=["orders", "invoices", "customers"])
        assert not res["validation_passed"]
        assert not res.get("join_guardrail_blocked")
        assert res["sql_retry_count"] == 1
        assert any("approved join paths" in e.lower() for e in res["validation_errors"])

    async def test_approved_join_passes(self):
        sql = (
            "SELECT o.id, c.name FROM orders o "
            "INNER JOIN customers c ON o.customer_id = c.id LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "assembled_context": self._assembled_with_joins([
                {"from_table": "orders", "to_table": "customers"},
            ]),
        }, available_tables=["orders", "customers"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_multi_hop_sql_requires_each_exact_edge(self):
        sql = (
            "SELECT c.id, SUM(oi.qty) FROM customers c "
            "INNER JOIN orders o ON c.customer_id = o.customer_id "
            "INNER JOIN order_items oi ON o.order_id = oi.order_id "
            "LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "join_planning_failed": False,
            "grounded_tables": ["customers", "orders", "order_items"],
            "assembled_context": self._assembled_with_joins([
                {"from_table": "customers", "to_table": "orders"},
                {"from_table": "orders", "to_table": "order_items"},
            ]),
        }, available_tables=["customers", "orders", "order_items"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_wrong_edge_second_offense_hard_fails(self):
        sql = (
            "SELECT o.id, i.total FROM orders o "
            "INNER JOIN invoices i ON o.id = i.order_id LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "join_planning_failed": False,
            "sql_retry_count": 1,
            "validation_errors": [
                "Unapproved join: invoices ↔ orders (not in approved join paths)",
                "Use only these approved join paths:\n  - orders ↔ customers",
            ],
            "grounded_tables": ["orders", "customers"],
            "assembled_context": self._assembled_with_joins([
                {"from_table": "orders", "to_table": "customers"},
            ]),
        }, available_tables=["orders", "invoices", "customers"])
        assert not res["validation_passed"]
        assert res.get("join_guardrail_blocked") is True
        assert "sql_retry_count" not in res

    async def test_join_error_after_plan_check_retry_still_hints(self):
        """sql_retry_count from an LLM plan check must not skip the join-path hint."""
        sql = (
            "SELECT o.id, i.total FROM orders o "
            "INNER JOIN invoices i ON o.id = i.order_id LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "join_planning_failed": False,
            "sql_retry_count": 1,
            "validation_errors": [
                "SQL does not rank by the requested metric",
            ],
            "grounded_tables": ["orders", "customers"],
            "assembled_context": self._assembled_with_joins([
                {"from_table": "orders", "to_table": "customers"},
            ]),
        }, available_tables=["orders", "invoices", "customers"])
        assert not res["validation_passed"]
        assert not res.get("join_guardrail_blocked")
        assert res["sql_retry_count"] == 2
        assert any("approved join paths" in e.lower() for e in res["validation_errors"])

    async def test_join_check_does_not_call_kb_adapter(self):
        sql = (
            "SELECT o.id, i.total FROM orders o "
            "INNER JOIN invoices i ON o.id = i.order_id LIMIT 100"
        )
        with patch("nlsql.agent_core.kb_adapter.KBAdapter.get_joins", new=AsyncMock()) as mock_get_joins:
            res = await _run_validator({
                "generated_sql": sql,
                "join_planning_failed": True,
                "assembled_context": self._assembled_with_joins([]),
            }, available_tables=["orders", "invoices"])
        mock_get_joins.assert_not_called()
        assert not res["validation_passed"]

    async def test_cte_cross_join_passes_when_inner_joins_are_approved(self):
        sql = (
            "WITH seller_metrics AS ("
            "SELECT s.seller_id, SUM(oi.price) AS total_revenue, "
            "AVG(orv.review_score) AS avg_review_score "
            "FROM order_items oi "
            "INNER JOIN sellers s ON oi.seller_id = s.seller_id "
            "INNER JOIN order_reviews orv ON oi.order_id = orv.order_id "
            "GROUP BY s.seller_id"
            "), overall_rating AS ("
            "SELECT AVG(review_score) AS overall_avg_review_score FROM order_reviews"
            ") SELECT sm.seller_id FROM seller_metrics sm "
            "CROSS JOIN overall_rating oar "
            "WHERE sm.avg_review_score < oar.overall_avg_review_score LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "assembled_context": self._assembled_with_joins([
                {"from_table": "order_items", "to_table": "sellers"},
                {"from_table": "order_items", "to_table": "order_reviews"},
            ]),
        }, available_tables=["sellers", "order_items", "order_reviews"])
        assert res["validation_passed"], res["validation_errors"]
        assert not res.get("join_guardrail_blocked")

    async def test_join_proofs_used_when_assembled_context_missing(self):
        sql = (
            "SELECT s.seller_id FROM order_items oi "
            "INNER JOIN sellers s ON oi.seller_id = s.seller_id "
            "INNER JOIN order_reviews orv ON oi.order_id = orv.order_id LIMIT 100"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "assembled_context": None,
            "join_proofs": {
                "status": "success",
                "proofs": [
                    {"left_table": "order_items", "right_table": "sellers"},
                    {"left_table": "order_items", "right_table": "order_reviews"},
                ],
            },
        }, available_tables=["sellers", "order_items", "order_reviews"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_skip_join_guardrail_allows_unapproved_cross_engine_join(self):
        sql = (
            "SELECT u.name, COUNT(*) AS notification_count "
            "FROM notifications n "
            "INNER JOIN task_userdetails u ON CAST(n.user_id AS BIGINT) = u.id "
            "GROUP BY u.id, u.name ORDER BY notification_count DESC LIMIT 5"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "skip_join_guardrail": True,
            "group_id": 7,
            "group_execution_mode": "multi_hop",
            "assembled_context": self._assembled_with_joins([]),
            "grounded_tables": ["notifications", "task_userdetails"],
        }, available_tables=["notifications", "task_userdetails"])
        assert res["validation_passed"], res["validation_errors"]
        assert not res.get("join_guardrail_blocked")

    async def test_spice_federation_skips_join_guardrail_without_flag(self):
        sql = (
            "SELECT u.name, COUNT(*) AS notification_count "
            "FROM notifications n "
            "INNER JOIN task_userdetails u ON CAST(n.user_id AS BIGINT) = u.id "
            "GROUP BY u.id, u.name ORDER BY notification_count DESC LIMIT 5"
        )
        with patch(
            "nlsql.group_grounding._spice_group_federation_enabled",
            return_value=True,
        ):
            res = await _run_validator({
                "generated_sql": sql,
                "skip_join_guardrail": False,
                "group_id": 7,
                "group_execution_mode": "multi_hop",
                "assembled_context": self._assembled_with_joins([]),
                "grounded_tables": ["notifications", "task_userdetails"],
            }, available_tables=["notifications", "task_userdetails"])
        assert res["validation_passed"], res["validation_errors"]
        assert not res.get("join_guardrail_blocked")

    async def test_early_sql_cannot_self_approve_unproved_joins(self):
        sql = (
            "SELECT c.customer_id, SUM(op.payment_value) AS total_spend "
            "FROM customers c "
            "INNER JOIN orders o ON c.customer_id = o.customer_id "
            "INNER JOIN order_payments op ON o.order_id = op.order_id "
            "GROUP BY c.customer_id ORDER BY total_spend DESC LIMIT 10"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "early_sql": sql,
            "assembled_context": None,
            "join_proofs": {
                "status": "success",
                "proofs": [{"left_table": "order_items", "right_table": "products"}],
            },
            "join_conditions": [
                {"from_table": "order_items", "to_table": "products"},
            ],
        }, available_tables=["customers", "orders", "order_payments", "order_items", "products"])
        assert not res["validation_passed"]
        assert any("Unapproved join" in error for error in res["validation_errors"])

    async def test_early_sql_cte_requires_governed_lineage_proofs(self):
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
            ") SELECT customer_id, customer_unique_id, total_orders, total_spending "
            "FROM customer_totals ORDER BY total_spending DESC LIMIT 10"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "early_sql": sql,
            "assembled_context": None,
            "join_proofs": {
                "status": "success",
                "proofs": [
                    {"left_table": "order_payments", "right_table": "orders"},
                    {"left_table": "customers", "right_table": "orders"},
                ],
            },
        }, available_tables=["customers", "orders", "order_payments"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_leftover_join_proofs_still_block_without_early_sql(self):
        sql = (
            "SELECT c.customer_id, SUM(op.payment_value) AS total_spend "
            "FROM customers c "
            "INNER JOIN orders o ON c.customer_id = o.customer_id "
            "INNER JOIN order_payments op ON o.order_id = op.order_id "
            "GROUP BY c.customer_id ORDER BY total_spend DESC LIMIT 10"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "assembled_context": None,
            "join_proofs": {
                "status": "success",
                "proofs": [{"left_table": "order_items", "right_table": "products"}],
            },
        }, available_tables=["customers", "orders", "order_payments", "order_items", "products"])
        assert not res["validation_passed"]
        assert any("Unapproved join" in e for e in res["validation_errors"])


class TestSpiceBoundSlots:
    async def test_allows_dual_home_table_in_grounded_scope(self):
        sql = (
            "SELECT c.customer_name, m.loyalty_tier, COUNT(DISTINCT o.order_id) AS n "
            "FROM customers c "
            "LEFT JOIN orders o ON c.customer_id = o.customer_id "
            "LEFT JOIN c359_customers m ON c.customer_id = m.customer_id "
            "GROUP BY c.customer_id, c.customer_name, m.loyalty_tier LIMIT 1000"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "schema_commitments": [{"table": "orders"}, {"table": "customers"}],
            "grounded_tables": ["orders", "customers", "c359_customers"],
            "column_context": {
                "orders": ["order_id", "customer_id"],
                "customers": ["customer_id", "customer_name"],
                "c359_customers": ["customer_id", "loyalty_tier"],
            },
            "requirement_slots": [
                {
                    "slot_id": "dimension:loyalty_tier",
                    "value": "loyalty tier",
                    "normalized": "loyalty_tier",
                    "covered_by": "c359_customers",
                    "covered_column": "loyalty_tier",
                    "status": "covered",
                }
            ],
            "skip_join_guardrail": True,
            "structured_intent": {"complexity": "simple"},
        }, available_tables=["orders", "customers", "c359_customers"])
        assert res["validation_passed"], res["validation_errors"]

    async def test_missing_bound_loyalty_table_fails(self):
        sql = (
            "SELECT c.customer_name, c.customer_segment AS loyalty_tier, "
            "COUNT(DISTINCT o.order_id) AS n "
            "FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id "
            "GROUP BY c.customer_id, c.customer_name, c.customer_segment LIMIT 1000"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "schema_commitments": [{"table": "orders"}, {"table": "customers"}],
            "grounded_tables": ["orders", "customers", "c359_customers"],
            "column_context": {
                "orders": ["order_id", "customer_id"],
                "customers": ["customer_id", "customer_name", "customer_segment"],
                "c359_customers": ["customer_id", "loyalty_tier"],
            },
            "requirement_slots": [
                {
                    "slot_id": "dimension:loyalty_tier",
                    "value": "loyalty tier",
                    "normalized": "loyalty_tier",
                    "covered_by": "c359_customers",
                    "covered_column": "loyalty_tier",
                    "status": "covered",
                }
            ],
            "skip_join_guardrail": True,
            "structured_intent": {"complexity": "simple"},
        }, available_tables=["orders", "customers", "c359_customers"])
        assert not res["validation_passed"]
        assert any("c359_customers" in e for e in res["validation_errors"])

    async def test_dual_home_allowed_when_missing_from_available_tables(self):
        """available_tables is logical fan-out; grounded c359_* must still pass guard."""
        sql = (
            "SELECT c.customer_name, m.loyalty_tier, COUNT(DISTINCT o.order_id) AS n "
            "FROM customers c "
            "LEFT JOIN orders o ON c.customer_id = o.customer_id "
            "LEFT JOIN c359_customers m ON c.customer_id = m.customer_id "
            "GROUP BY c.customer_id, c.customer_name, m.loyalty_tier LIMIT 1000"
        )
        res = await _run_validator({
            "generated_sql": sql,
            "schema_commitments": [{"table": "orders"}, {"table": "customers"}],
            "grounded_tables": ["orders", "customers", "c359_customers"],
            "column_context": {
                "orders": ["order_id", "customer_id"],
                "customers": ["customer_id", "customer_name"],
                "c359_customers": ["customer_id", "loyalty_tier"],
            },
            "requirement_slots": [
                {
                    "slot_id": "dimension:loyalty_tier",
                    "value": "loyalty tier",
                    "normalized": "loyalty_tier",
                    "covered_by": "c359_customers",
                    "covered_column": "loyalty_tier",
                    "status": "covered",
                }
            ],
            "skip_join_guardrail": True,
            "structured_intent": {"complexity": "simple"},
        }, available_tables=[
            "categories", "customers", "order_items", "orders", "payments",
            "products", "regions", "reviews", "sellers", "shipments", "warehouses",
        ])
        assert res["validation_passed"], res["validation_errors"]
