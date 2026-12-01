"""
Unit tests for the AST-based expression validator (governance/expression_validator.py).
"""

import pytest
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.expression_validator import (
    validate_metric_expression,
    ExpressionValidationStatus,
)


@pytest.fixture
def test_catalog() -> SchemaCatalog:
    """Fixture providing a mock SchemaCatalog for testing."""
    snapshot = {
        "tables": {
            "orders": {
                "columns": [
                    {"name": "id", "type": "INT", "is_primary_key": True},
                    {"name": "amount", "type": "DECIMAL(10,2)"},
                    {"name": "qty", "type": "INT"},
                    {"name": "status", "type": "VARCHAR(50)"},
                    {"name": "delivered_at", "type": "DATETIME"},
                    {"name": "estimated_delivery_date", "type": "DATETIME"},
                ]
            },
            "invoices": {
                "columns": [
                    {"name": "id", "type": "INT", "is_primary_key": True},
                    {"name": "amount", "type": "DECIMAL(10,2)"},
                    {"name": "tax", "type": "DECIMAL(10,2)"},
                ]
            },
        }
    }
    return SchemaCatalog.from_snapshot(snapshot, dialect="mysql")


def test_valid_qualified_expression(test_catalog: SchemaCatalog):
    """Test valid expression with qualified column names."""
    res = validate_metric_expression(
        "SUM(orders.amount)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert len(res.bindings) == 1
    assert res.bindings[0].resolved_table == "orders"
    assert res.bindings[0].resolved_column == "amount"
    assert res.dependency_keys == ["entity:column:orders:amount"]
    assert res.finding_codes == []


def test_complex_valid_expression(test_catalog: SchemaCatalog):
    """Test complex valid expression using allowed scalar and aggregate functions."""
    res = validate_metric_expression(
        "COALESCE(SUM(orders.amount), 0) + COUNT(orders.id)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert len(res.bindings) == 2
    assert "entity:column:orders:amount" in res.dependency_keys
    assert "entity:column:orders:id" in res.dependency_keys
    assert res.finding_codes == []


def test_unqualified_column_single_match(test_catalog: SchemaCatalog):
    """Test unqualified column binding when matching exactly one accepted table."""
    res = validate_metric_expression(
        "SUM(qty)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert res.bindings[0].resolved_table == "orders"
    assert res.bindings[0].resolved_column == "qty"
    assert res.dependency_keys == ["entity:column:orders:qty"]


def test_unqualified_column_ambiguous_match(test_catalog: SchemaCatalog):
    """Test unqualified column binding matching multiple accepted tables -> AMBIGUOUS."""
    res = validate_metric_expression(
        "SUM(amount)",
        catalog=test_catalog,
        accepted_tables={"orders", "invoices"},
    )
    assert res.status == ExpressionValidationStatus.AMBIGUOUS
    assert "ambiguous_identifier" in res.finding_codes
    assert len(res.bindings[0].ambiguous_candidates) == 2


def test_unknown_identifier(test_catalog: SchemaCatalog):
    """Test unknown table or column reference -> INVALID."""
    res = validate_metric_expression(
        "SUM(orders.non_existent_column)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "unknown_identifier" in res.finding_codes
    assert len(res.errors) > 0


def test_ddl_dml_rejection(test_catalog: SchemaCatalog):
    """Test rejection of DDL and DML statements -> INVALID."""
    res = validate_metric_expression(
        "DROP TABLE orders",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res.finding_codes

    res_dml = validate_metric_expression(
        "DELETE FROM orders",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res_dml.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res_dml.finding_codes


def test_subquery_rejection(test_catalog: SchemaCatalog):
    """Test rejection of SELECT subqueries -> INVALID."""
    res = validate_metric_expression(
        "SELECT * FROM orders",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res.finding_codes


def test_comments_rejection(test_catalog: SchemaCatalog):
    """Test rejection of comments in SQL -> INVALID."""
    res = validate_metric_expression(
        "SUM(orders.amount) -- inline comment",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res.finding_codes

    res_block = validate_metric_expression(
        "/* block comment */ SUM(orders.amount)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res_block.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res_block.finding_codes


def test_disallowed_function(test_catalog: SchemaCatalog):
    """Test rejection of functions not in the allowlist -> INVALID."""
    res = validate_metric_expression(
        "CUSTOM_FUNC(orders.amount)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res.finding_codes


def test_division_by_literal_zero(test_catalog: SchemaCatalog):
    """Test division by literal zero -> VALID_WITH_WARNING."""
    res = validate_metric_expression(
        "orders.amount / 0",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID_WITH_WARNING
    assert "division_by_zero_warning" in res.finding_codes
    assert len(res.warnings) > 0


def test_unprotected_division_by_column(test_catalog: SchemaCatalog):
    """Test division by column without NULLIF protection -> VALID_WITH_WARNING."""
    res = validate_metric_expression(
        "orders.amount / orders.qty",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID_WITH_WARNING
    assert "division_by_zero_warning" in res.finding_codes


def test_protected_division_by_column(test_catalog: SchemaCatalog):
    """Test division by column wrapped in NULLIF -> VALID (no warning)."""
    res = validate_metric_expression(
        "orders.amount / NULLIF(orders.qty, 0)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert res.finding_codes == []


def test_invalid_parse_syntax_error(test_catalog: SchemaCatalog):
    """Test unparseable syntax error -> INVALID with invalid_parse."""
    res = validate_metric_expression(
        "SUM(orders.amount +",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "invalid_parse" in res.finding_codes


def test_multi_statement_rejection(test_catalog: SchemaCatalog):
    """Test rejection of multi-statement SQL -> INVALID."""
    res = validate_metric_expression(
        "orders.amount + 10; orders.qty - 5",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.INVALID
    assert "disallowed_sql_construct" in res.finding_codes


def test_date_functions(test_catalog: SchemaCatalog):
    """Test allowed date scalar functions like DATE_TRUNC and DATE_FORMAT."""
    res = validate_metric_expression(
        "DATE_FORMAT(orders.amount, '%Y-%m')",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert res.finding_codes == []


def test_bare_formula_auto_wrapping(test_catalog: SchemaCatalog):
    """Test bare formulas (without SELECT) parse cleanly via auto-wrapping."""
    res = validate_metric_expression(
        "COUNT(orders.id)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert res.bindings[0].resolved_table == "orders"
    assert res.bindings[0].resolved_column == "id"
    assert res.finding_codes == []


def test_schema_baseline_row_count_is_valid_without_an_identifier(test_catalog: SchemaCatalog):
    """COUNT(*) is the portable safe fallback when a table key is unknown."""
    res = validate_metric_expression(
        "COUNT(*)",
        catalog=test_catalog,
        accepted_tables={"orders"},
        target_table="orders",
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert res.finding_codes == []


def test_case_when_conditional_aggregation(test_catalog: SchemaCatalog):
    """Test CASE WHEN conditional aggregate expressions -> VALID."""
    res = validate_metric_expression(
        "COUNT(CASE WHEN orders.status = 'paid' THEN 1 END)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert res.finding_codes == []
    assert len(res.bindings) >= 1


def test_case_when_and_or_operators_are_allowed(test_catalog: SchemaCatalog):
    """Boolean AND/OR are operators; sqlglot still types them as Func."""
    res = validate_metric_expression(
        "SUM(CASE WHEN orders.status = 'delivered' "
        "AND orders.delivered_at <= orders.estimated_delivery_date "
        "THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert not any("AND" in e or "OR" in e for e in res.errors)

    res_or = validate_metric_expression(
        "COUNT(CASE WHEN orders.status = 'paid' OR orders.status = 'delivered' THEN 1 END)",
        catalog=test_catalog,
        accepted_tables={"orders"},
    )
    assert res_or.status == ExpressionValidationStatus.VALID
    assert not any("OR" in e for e in res_or.errors)


def test_unqualified_column_auto_bind_with_target_table(test_catalog: SchemaCatalog):
    """Test ambiguous column auto-binding using target_table context."""
    res = validate_metric_expression(
        "SUM(amount)",
        catalog=test_catalog,
        accepted_tables={"orders", "invoices"},
        target_table="invoices",
    )
    assert res.status == ExpressionValidationStatus.VALID
    assert "ambiguous_identifier" not in res.finding_codes
    assert res.bindings[0].resolved_table == "invoices"
    assert res.bindings[0].resolved_column == "amount"
