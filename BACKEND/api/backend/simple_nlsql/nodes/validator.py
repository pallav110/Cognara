"""Thin wrapper around nlsql.post_graph.validator with plan/SQL consistency checks."""

from __future__ import annotations

from nlsql.post_graph.validator import validator_node
from simple_nlsql.nodes.sql_from_evidence import _excluded_measures
from simple_nlsql.schema_explorer.plan_sql_consistency import check_plan_sql_consistency
from simple_nlsql.state import SimpleNLSQLState


async def validator_node_wrapper(state: SimpleNLSQLState) -> dict:
    sql = (state.get("generated_sql") or "").strip()
    hypothesis = state.get("sql_hypothesis")
    dialect = str(state.get("sql_dialect") or state.get("db_type") or "mysql")
    retry = state.get("sql_retry_count") or 0

    if sql and hypothesis:
        plan_errors = check_plan_sql_consistency(
            hypothesis,
            sql,
            dialect=dialect,
            excluded_measures=_excluded_measures(state),
        )
        if plan_errors:
            return {
                "validation_passed": False,
                "validation_errors": plan_errors,
                "sql_retry_count": retry + 1,
            }

    return await validator_node(state)
