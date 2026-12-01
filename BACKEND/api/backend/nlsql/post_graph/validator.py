import json
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.prompts_v2 import SQL_PLAN_CHECK_SYSTEM_PROMPT
from nlsql.state import NLSQLState
from services.llm_provider import get_llm_lite
from services.sql_guardrails import (
    validate_mandatory_filters,
    validate_sql_columns,
    validate_sql_joins,
    validate_sql_query,
    validate_sql_table_scope,
)
from services.sql_normalizer import normalize_sql_join_qualifiers, validate_sql_alias_scope
from nlsql.agent_core.tools import get_langchain_db
from nlsql.step_narration import narrate_step

import sqlglot
from sqlglot import exp

_log = logging.getLogger("nlsql.post_graph.validator")

MAX_RETRIES = 3
HARD_ROW_LIMIT = 1000


async def _emit_validator_complete(payload: dict) -> None:
    passed = bool(payload.get("passed"))
    err_count = int(payload.get("errors") or 0)
    if payload.get("blocked"):
        message = "SQL could not be run safely — adjusting the query."
    elif passed:
        message = "SQL passed safety checks."
    else:
        message = f"SQL needs {err_count} correction(s) before it can run."
    payload = {**payload, "message": message}
    await narrate_step("validator", message)
    await adispatch_custom_event("validator_complete", payload)

_SQLGLOT_DIALECT_MAP = {
    "postgresql": "postgres",
    "postgres": "postgres",
    "mysql": "mysql",
    "mssql": "tsql",
    "tsql": "tsql",
    "sqlite": "sqlite",
}


def _strip_sql_noise(sql: str) -> str:
    """Remove comments + string literals so keyword/column scans don't false-positive."""
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)
    sql = re.sub(r"--[^\n]*", "", sql)
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return sql


def _check_mandatory_filters(sql: str, mandatory_filters: list, dialect: str = "postgresql") -> list:
    """AST-based mandatory-filter validation using SQLGlot."""
    return validate_mandatory_filters(sql, mandatory_filters, dialect=dialect)


def _authorized_table_scope(state: NLSQLState, assembled=None) -> list[str] | None:
    if state.get("early_sql"):
        return None
    tables: list[str] = []
    commitments = state.get("schema_commitments")
    if commitments:
        for item in commitments:
            if isinstance(item, dict):
                table = str(item.get("table") or "").strip()
            else:
                table = str(getattr(item, "table", "") or "").strip()
            if table and table not in tables:
                tables.append(table)
    # Spice dual-home extras (c{id}_*) live in grounded_tables only.
    for table in state.get("grounded_tables") or []:
        name = str(table or "").strip()
        if name and name not in tables:
            tables.append(name)
    # An approved join path authorises the tables it connects. Without this,
    # a query that follows an approved join between "orders" and "customers"
    # is rejected by the table-scope check for touching "customers" -- even
    # though the join guardrail just approved exactly that path.
    for path in _approved_join_paths_from_state(state, assembled):
        for key in ("from_table", "to_table"):
            name = str(path.get(key) or "").strip()
            if name and name not in tables:
                tables.append(name)
    return tables or None


_ENGINE_NOISE = frozenset({
    "mysql", "mongodb", "mongo", "postgres", "postgresql", "sqlserver",
    "mssql", "oracle", "snowflake", "bigquery", "spice", "sqlite",
})


def _check_missing_bound_slots(sql: str, state: NLSQLState) -> list[str]:
    """Fail when committed covered_by / covered_column bindings are absent from SQL."""
    sql_l = (sql or "").lower()
    errors: list[str] = []
    for raw in state.get("requirement_slots") or []:
        if not isinstance(raw, dict):
            continue
        normalized = str(raw.get("normalized") or "").strip().lower()
        value = str(raw.get("value") or "").strip().lower()
        if normalized in _ENGINE_NOISE or value in _ENGINE_NOISE:
            continue
        covered_by = str(raw.get("covered_by") or "").strip()
        if not covered_by:
            continue
        if covered_by.lower() not in sql_l:
            col = str(raw.get("covered_column") or "").strip()
            slot = str(raw.get("value") or covered_by).strip()
            if col:
                errors.append(
                    f"Missing bound table/column for '{slot}': SQL must use "
                    f"{covered_by}.{col} (JOIN {covered_by} if needed)."
                )
            else:
                errors.append(
                    f"Missing bound table for '{slot}': SQL must include {covered_by}."
                )
            continue
        covered_column = str(raw.get("covered_column") or "").strip()
        if covered_column and covered_column.lower() not in sql_l:
            slot = str(raw.get("value") or covered_column).strip()
            errors.append(
                f"Missing bound column for '{slot}': SQL must reference "
                f"{covered_by}.{covered_column}."
            )
    return errors


def _grounding_context_for_plan_check(state: NLSQLState) -> str:
    """Compact grounding facts so plan-check cannot invent filters/columns."""
    slots = []
    for raw in state.get("requirement_slots") or []:
        if not isinstance(raw, dict):
            continue
        slots.append({
            "slot_id": raw.get("slot_id"),
            "value": raw.get("value"),
            "normalized": raw.get("normalized"),
            "covered_by": raw.get("covered_by"),
            "covered_column": raw.get("covered_column"),
            "status": raw.get("status"),
        })
    payload = {
        "grounded_tables": list(state.get("grounded_tables") or []),
        "column_context": state.get("column_context") or {},
        "join_conditions": state.get("join_conditions") or [],
        "requirement_slots": slots,
        "note": (
            "Engine/dialect tokens (MySQL, MongoDB, …) are connection metadata, "
            "not source filters. Bound covered_by/covered_column must appear in SQL."
        ),
    }
    return json.dumps(payload, default=str)



def _inject_mandatory_filter_ast(sql: str, filter_sql: str, dialect: str = "postgresql") -> str:
    """Inject an immutable policy predicate into a SQL query using SQLGlot AST manipulation.

    Appends the predicate using AST `.where(policy_ast, append=True)` to safely
    ensure conjunction (AND) without string concatenation or SQL injection risks.
    """
    sqlglot_dialect = _SQLGLOT_DIALECT_MAP.get((dialect or "").lower(), "postgres")
    try:
        query_ast = sqlglot.parse_one(sql, read=sqlglot_dialect)
        policy_ast = sqlglot.parse_one(filter_sql, read=sqlglot_dialect)
        if policy_ast is None:
            policy_ast = sqlglot.parse_one(f"WHERE {filter_sql}", read=sqlglot_dialect).this

        if query_ast and policy_ast:
            injected_ast = query_ast.where(policy_ast, append=True)
            return injected_ast.sql(dialect=sqlglot_dialect)
    except Exception as exc:
        _log.warning("[validator] Failed to inject mandatory filter AST: %s", exc)
    return sql



def _enforce_row_limit(sql: str, intent: dict) -> tuple[str, bool]:
    """Inject a hard LIMIT when the query is a SELECT/CTE with no explicit LIMIT.

    Returns (possibly_modified_sql, was_modified). Respects an explicit user row
    request (e.g. "top 3") already present as LIMIT N.
    """
    scrubbed_upper = _strip_sql_noise(sql).upper()
    if not (scrubbed_upper.lstrip().startswith("SELECT") or scrubbed_upper.lstrip().startswith("WITH")):
        return sql, False
    if re.search(r"\bLIMIT\s+\d+", scrubbed_upper):
        return sql, False
    trimmed = sql.rstrip().rstrip(";")
    return f"{trimmed}\nLIMIT {HARD_ROW_LIMIT}", True


def _resolve_dialect(connection_id: str) -> str:
    try:
        conn_id_int = int(connection_id) if str(connection_id).isdigit() else 0
        db_tool = get_langchain_db(conn_id_int)
        return getattr(db_tool, "dialect", "postgresql") or "postgresql"
    except Exception:
        return "postgresql"


def _sql_has_explicit_join(sql: str) -> bool:
    scrubbed = _strip_sql_noise(sql).upper()
    return bool(re.search(r"\bJOIN\b", scrubbed))


def _prior_join_guardrail_warned(errors: list) -> bool:
    return any(
        "unapproved join" in str(error).lower()
        or "approved join paths" in str(error).lower()
        or "join topology" in str(error).lower()
        for error in errors
    )


def _format_approved_join_paths(approved: list[dict]) -> str:
    if not approved:
        return "(none)"
    lines = []
    for path in approved:
        from_t = path.get("from_table") or path.get("left_table") or "?"
        to_t = path.get("to_table") or path.get("right_table") or "?"
        lines.append(f"  - {from_t} ↔ {to_t}")
    return "\n".join(lines)


def _pair_from_join_record(record: dict) -> dict[str, str] | None:
    left = record.get("from_table") or record.get("left_table") or ""
    right = record.get("to_table") or record.get("right_table") or ""
    if not left or not right:
        return None
    return {"from_table": left, "to_table": right, "left_table": left, "right_table": right}


def _approved_join_paths_from_state(state: NLSQLState, assembled) -> list[dict]:
    """Prefer assembled join_paths, then join_proofs, then join_conditions.

    Follow-up / cosmetic SQL can skip Phase 3 assembly. Grounding proofs and
    projected join_conditions are still a valid approval list.

    ``exact_match`` / ``filter_change`` skip grounding and must not inherit
    the previous turn's proofs — callers should pass SQL-derived paths when
    ``early_sql`` equals ``generated_sql``.
    """
    seen: set[tuple[str, str]] = set()
    paths: list[dict] = []

    def _add(record: dict | None) -> None:
        source = record or {}
        pair = _pair_from_join_record(source)
        if pair is None:
            return
        key = tuple(sorted((pair["from_table"].lower(), pair["to_table"].lower())))
        if key in seen:
            return
        seen.add(key)
        enriched = dict(pair)
        pairs = source.get("pairs")
        if pairs:
            enriched["pairs"] = pairs
        for field in ("left_column", "right_column", "authority", "constraint"):
            value = source.get(field)
            if value:
                enriched[field] = value
        paths.append(enriched)

    if isinstance(assembled, dict):
        for path in (assembled.get("p2_grounded") or {}).get("join_paths") or []:
            if isinstance(path, dict):
                _add(path)

    proofs = state.get("join_proofs") or {}
    if isinstance(proofs, dict):
        for proof in proofs.get("proofs") or []:
            if isinstance(proof, dict):
                _add(proof)

    for cond in state.get("join_conditions") or []:
        if isinstance(cond, dict):
            _add(cond)

    return paths


def _tables_allowed_for_guard(state: NLSQLState) -> list[str]:
    """available_tables ∪ grounded dual-home names (c{id}_*).

    Group fan-out lists logical names only (customers, orders). Spice dual-home
    commits ``c359_customers`` into grounded_tables — guard must accept those.
    """
    tables: list[str] = []
    seen: set[str] = set()
    for raw in list(state.get("available_tables") or []) + list(state.get("grounded_tables") or []):
        name = str(raw or "").strip()
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        tables.append(name)
    # Spice catalog aliases from group card, when present.
    card = state.get("group_schema_card") or {}
    for entry in card.get("spice_catalog") or []:
        if not isinstance(entry, dict):
            continue
        spice_name = str(entry.get("spice_name") or "").strip()
        if not spice_name:
            continue
        key = spice_name.lower()
        if key in seen:
            continue
        seen.add(key)
        tables.append(spice_name)
    return tables


def _column_context_for_validation(state: NLSQLState) -> dict:
    column_context = dict(state.get("column_context") or {})
    if column_context:
        return column_context

    jev_ctx = state.get("jev_pipeline_ctx") or {}
    catalog = jev_ctx.get("catalog")
    if catalog is None:
        return {}

    try:
        from jev_nlsql.catalog_context import build_column_context_from_catalog

        return build_column_context_from_catalog(catalog)
    except Exception as exc:
        _log.debug("[validator] failed to build Jev column_context: %s", exc)
        return {}


async def validator_node(state: NLSQLState) -> dict:
    sql = (state.get("generated_sql") or "").strip()
    retry = state.get("sql_retry_count") or 0
    intent = state.get("structured_intent") or {}
    available_tables = _tables_allowed_for_guard(state)
    column_context = _column_context_for_validation(state)
    connection_id = state.get("connection_id", "")

    assembled = state.get("assembled_context")
    if isinstance(assembled, dict):
        mandatory_filters = (assembled.get("p3_planner") or {}).get("mandatory_filters") or []
        _log.info(
            "[validator] mandatory_filters sourced from assembled_context p3_planner: count=%d",
            len(mandatory_filters),
        )
    else:
        planner_kb = (state.get("planner_context") or {}).get("kb_results") or {}
        mandatory_filters = (
            planner_kb.get("mandatory_filters")
            or (state.get("kb_agent_result") or {}).get("mandatory_filters")
            or []
        )
        _log.info(
            "[validator] assembled_context not a dict — mandatory_filters from planner_context/kb_agent: count=%d",
            len(mandatory_filters),
        )

    _log.info("[validator] START retry=%d tables=%d context=%s", retry, len(available_tables), bool(column_context))

    await adispatch_custom_event("validator_start", {"retry": retry})

    errors = []

    if not sql or len(sql) < 10:
        errors.append("Empty or too-short SQL")
        return {"validation_passed": False, "validation_errors": errors, "sql_retry_count": retry + 1}

    dialect = _resolve_dialect(connection_id)
    sql = normalize_sql_join_qualifiers(sql, dialect=dialect)
    alias_errors = validate_sql_alias_scope(sql, dialect=dialect)
    if alias_errors:
        errors.extend(alias_errors)
        await _emit_validator_complete(
            {"passed": False, "errors": len(errors), "blocked": True, "alias_scope": True},
        )
        _log.warning(
            "[validator] ALIAS_SCOPE_BLOCK: %s (retry %d/%d)",
            alias_errors,
            retry + 1,
            MAX_RETRIES,
        )
        return {
            "validation_passed": False,
            "validation_errors": errors,
            "sql_retry_count": retry + 1,
            "generated_sql": sql,
        }

    # ── #1 Hard guardrails: destructive-op block + schema (table) validation ──
    guard = validate_sql_query(sql, available_tables, dialect=dialect)

    if not guard.get("valid", False):
        err = guard.get("error", "SQL failed guardrail validation")
        suggestion = guard.get("suggestion", "")
        errors.append(f"{err}{(' — ' + suggestion) if suggestion else ''}")
        await _emit_validator_complete({"passed": False, "errors": len(errors), "blocked": True})
        _log.warning("[validator] GUARDRAIL_BLOCK: %s (retry %d/%d)", err, retry + 1, MAX_RETRIES)
        return {
            "validation_passed": False,
            "validation_errors": errors,
            "sql_retry_count": retry + 1,
        }

    authorized_tables = _authorized_table_scope(state, assembled)
    scope_errors: list[str] = []
    if authorized_tables is not None:
        scope_errors = validate_sql_table_scope(
            sql,
            authorized_tables,
            dialect=dialect,
        )
        if scope_errors:
            # The table-scope violation is recorded, but the join guardrail
            # below still runs: an unapproved join is the more specific and
            # more actionable error, and the retry hint ("use only these
            # approved join paths") is what lets the LLM fix the query.
            # Returning here first hid the join signal entirely.
            errors.extend(scope_errors)
            _log.warning(
                "[validator] TABLE_SCOPE_BLOCK: %s (retry %d/%d)",
                scope_errors,
                retry + 1,
                MAX_RETRIES,
            )

    # ── #2 Column validation (cross-check against available schema) ────────────
    if column_context:
        col_errors = validate_sql_columns(sql, column_context, dialect=dialect)
        if col_errors:
            err = f"Query references unknown column(s): {', '.join(col_errors)}"
            errors.append(err)
            await _emit_validator_complete({"passed": False, "errors": len(errors), "blocked": True})
            _log.warning("[validator] COLUMN_VALIDATION_BLOCK: %s (retry %d/%d)", col_errors, retry + 1, MAX_RETRIES)
            return {
                "validation_passed": False,
                "validation_errors": errors,
                "sql_retry_count": retry + 1,
            }

    # ── Join topology guardrail (assembled paths, else grounding proofs) ──
    # Spice polyglot groups intentionally join across engines without a local
    # governed-graph edge; the spicepod rewrite enforces group isolation instead.
    spice_federation = False
    if state.get("group_id") and state.get("group_execution_mode") == "multi_hop":
        try:
            from nlsql.group_grounding import _spice_group_federation_enabled

            spice_federation = bool(_spice_group_federation_enabled())
        except Exception:
            spice_federation = False

    join_planning_failed = bool(state.get("join_planning_failed"))
    approved_join_paths = _approved_join_paths_from_state(state, assembled)

    has_explicit_join = _sql_has_explicit_join(sql)
    should_check_joins = join_planning_failed or has_explicit_join
    if (
        not state.get("skip_join_guardrail")
        and not spice_federation
        and should_check_joins
    ):
        join_errors = validate_sql_joins(
            sql,
            approved_join_paths,
            dialect=dialect,
            grounded_tables=state.get("grounded_tables") or [],
        )
        if join_errors:
            errors.extend(join_errors)
            # Hard-fail only after a prior *join* warning. sql_retry_count also
            # increments for LLM plan-check errors, which must not consume the
            # join-path hint on the first explicit JOIN.
            hard_fail = join_planning_failed or _prior_join_guardrail_warned(
                state.get("validation_errors") or []
            )
            if not hard_fail:
                errors.append(
                    "Use only these approved join paths:\n"
                    + _format_approved_join_paths(approved_join_paths)
                )
            await _emit_validator_complete(
                {"passed": False, "errors": len(errors), "blocked": True, "join_guardrail": True},
            )
            _log.warning(
                "[validator] JOIN_GUARDRAIL_BLOCK: %s (hard_fail=%s retry=%d)",
                join_errors, hard_fail, retry,
            )
            result = {
                "validation_passed": False,
                "validation_errors": errors,
                "join_guardrail_blocked": hard_fail,
            }
            if not hard_fail:
                result["sql_retry_count"] = retry + 1
            return result

    # The join guardrail had the chance to report a more specific error, so
    # the table-scope violation can now block the query.
    if scope_errors:
        await _emit_validator_complete(
            {"passed": False, "errors": len(errors), "blocked": True, "table_scope": True},
        )
        return {
            "validation_passed": False,
            "validation_errors": errors,
            "sql_retry_count": retry + 1,
        }

    # ── Bound dual-home / covered slots (structural — before LLM invents filters) ──
    bound_errors = _check_missing_bound_slots(sql, state)
    if bound_errors:
        errors.extend(bound_errors)

    # ── #13 Mandatory filters (structural AST check via SQLGlot) ───
    mand = _check_mandatory_filters(sql, mandatory_filters, dialect=dialect)
    errors.extend(mand)

    # ── #3 Enforce hard row limit (mutate SQL in place when safe) ─────────────
    sql, limit_added = _enforce_row_limit(sql, intent)

    # ── LLM plan check for non-simple queries or on retry ─────────────────────
    if intent.get("complexity", "simple") != "simple" or retry > 0:
        try:
            llm = get_llm_lite()
            grounding_ctx = _grounding_context_for_plan_check(state)
            response = await llm.ainvoke([
                {"role": "system", "content": SQL_PLAN_CHECK_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"INTENT: {intent}\n\n"
                        f"GROUNDING: {grounding_ctx}\n\n"
                        f"SQL:\n{sql}"
                    ),
                },
            ])
            content = getattr(response, "content", "") or ""
            clean = re.sub(r"```[a-z]*", "", content).strip().strip("```")
            data = json.loads(clean)
            if not data.get("is_valid", True):
                for err in data.get("errors", []) or []:
                    err_l = str(err).lower()
                    # Drop hallucinated source-system filter demands.
                    if (
                        "source" in err_l
                        and ("mysql" in err_l or "mongo" in err_l or "postgres" in err_l)
                        and ("filter" in err_l or "sourced" in err_l)
                    ):
                        _log.info("[validator] dropped invent-source plan-check error: %s", err)
                        continue
                    errors.append(err)
        except Exception as e:
            _log.debug("[validator] LLM check failed: %s", e)

    passed = len(errors) == 0
    await _emit_validator_complete({
        "passed": passed, "errors": len(errors), "limit_added": limit_added,
    })
    _log.info("[validator] COMPLETE passed=%s errors=%d retry=%d limit_added=%s", passed, len(errors), retry, limit_added)

    result = {
        "validation_passed": passed,
        "validation_errors": errors if not passed else [],
        "sql_retry_count": retry + (0 if passed else 1),
        "generated_sql": sql,
    }
    return result