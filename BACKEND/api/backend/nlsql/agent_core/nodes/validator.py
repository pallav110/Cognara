"""Validator node — enforces plan adherence AND rule-level SQL safety.

Replaces the old `self_evaluator_node`. Keeps every rule check the previous
version ran (grounded-tables empty, empty SQL, UNABLE_TO_GENERATE replan,
dangerous mutation keywords, ungrounded column names) and adds a
plan-adherence gate:

  1. Rule checks  — cheap, deterministic, short-circuit on first failure.
  2. Deterministic plan-adherence probes — collect findings (not failures yet):
       · every mandatory_filters[i].sql_fragment appears verbatim
       · at least one grounded table name appears in FROM / JOIN
       · aggregation queries contain an aggregate function
       · join-heavy queries contain at least one JOIN keyword
  3. LLM plan-adherence verdict — compares SQL against structured_intent,
     mandatory_filters, grounded_tables. Uses the deterministic findings as
     strong hints. Produces one of:
        · pass         → response_synthesizer
        · retry        → sql_generator (with critical_issues fed into eval_errors)
        · hard_fail    → response_synthesizer (with unrecoverable error)

The LLM step is skipped when the deterministic checks already flag a clear
issue that can be fed directly to the sql_generator — saves tokens + latency.
"""
import asyncio
import re
import logging
from typing import Any

import sqlglot
from sqlglot import exp
from sqlalchemy import text
from langgraph.types import Command
from langchain_core.callbacks.manager import adispatch_custom_event

from core.connection_pool import connection_pool
from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.agent_core.kb_types import PlanStep, PlanAdherenceVerdict
from nlsql.agent_core.prompts import VALIDATOR_PROMPT
from services.duckdb_source_executor import execute_query as execute_file_query
from services.llm_provider import get_llm_lite
from services.sql_guardrails import validate_mandatory_filters, validate_read_only_sql
from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
from utils.report_helpers import convert_decimals_for_json

_log = logging.getLogger("nlsql.agent_core.nodes.validator")

MAX_REPLAN_FROM_UNABLE = 1
MAX_SQL_RETRIES = 2
MAX_ADHERENCE_RETRIES = 2
# Independent retry budget for SQL execution failures (collation mismatch,
# unknown column at runtime, type errors). Two attempts total — one initial
# execution and one repaired regeneration.
MAX_EXECUTION_RETRIES = 2

_AGG_FUNC_PATTERN = re.compile(r'\b(SUM|AVG|COUNT|MIN|MAX|GROUP_CONCAT|STDDEV|VARIANCE)\s*\(', re.IGNORECASE)
_JOIN_PATTERN = re.compile(r'\bJOIN\b', re.IGNORECASE)
_SQL_LINE_COMMENT = re.compile(r'--[^\n]*')
_SQL_BLOCK_COMMENT = re.compile(r'/\*.*?\*/', re.DOTALL)
_FIRST_TOKEN = re.compile(r'\s*(\w+)')
# Matches single-quoted SQL string literals, handling both '' and \' escapes.
_SQL_STRING_LITERAL = re.compile(r"'(?:[^'\\]|''|\\.)*'")
# Strips LOWER(...) wrappers for fragment matching — handles simple column refs only.
_LOWER_WRAPPER = re.compile(r'lower\(([^()]+)\)')

# Maps each KB tool name to the assembled_context section header it populates.
_TOOL_TO_SECTION: dict[str, str] = {
    "kb_schema_fetch":           "=== SCHEMA ===",
    "kb_column_fetch":           "=== COLUMN INTELLIGENCE ===",
    "kb_join_discovery":         "=== JOIN PATHS ===",
    "kb_metric_lookup":          "=== METRICS & KPIs ===",
    "kb_constraint_lookup":      "=== CONSTRAINTS ===",
    "kb_derived_logic_lookup":   "=== DERIVED LOGIC ===",
    "kb_mandatory_filter_lookup": "=== MANDATORY FILTERS",  # partial match — section may have suffix
}


# ---------------------------------------------------------------------------
# Rule-level helpers (kept from self_evaluator)
# ---------------------------------------------------------------------------

def _find_ungrounded_columns(sql: str, column_map: dict) -> list[str]:
    """Return backtick-quoted identifiers in the SQL that don't exist in any table's column list."""
    if not column_map:
        return []

    all_known: set[str] = set()
    for cols in column_map.values():
        for c in cols:
            all_known.add(c.lower())
    for tbl in column_map:
        all_known.add(tbl.lower())

    SQL_KEYWORDS = {
        "select", "from", "where", "join", "on", "and", "or", "not", "in", "is",
        "null", "like", "between", "order", "by", "group", "having", "limit",
        "offset", "as", "distinct", "count", "sum", "avg", "min", "max", "case",
        "when", "then", "else", "end", "inner", "left", "right", "outer", "cross",
        "union", "all", "exists", "coalesce", "if", "ifnull", "isnull", "cast",
        "convert", "date", "time", "year", "month", "day", "now", "curdate",
        "interval", "true", "false", "asc", "desc", "with", "create", "insert",
        "update", "delete", "drop", "table", "index", "view", "using",
    }

    backtick_refs = re.findall(r'`([^`]+)`', sql)
    suspicious = []
    for ref in backtick_refs:
        ref_lower = ref.lower()
        if ref_lower not in all_known and ref_lower not in SQL_KEYWORDS:
            suspicious.append(ref)
    return suspicious


# ---------------------------------------------------------------------------
# Plan-step helpers
# ---------------------------------------------------------------------------

def _summarize_plan_steps(dynamic_plan: list) -> str:
    """Build a concise summary of completed plan steps for the LLM adherence prompt."""
    lines: list[str] = []
    for step in dynamic_plan:
        if step.get("status") != "done":
            continue
        summary = (step.get("result_summary") or "").strip()[:200]
        if not summary:
            continue
        lines.append(
            f"- [{step.get('tool_name', '?')}] {step.get('description', '')}\n"
            f"  Findings: {summary}"
        )
    return "\n".join(lines) if lines else "No completed steps with findings."


def _check_context_vs_plan(assembled_context: str, dynamic_plan: list) -> list[str]:
    """Verify each completed plan step's findings are reflected in assembled_context.

    For every step that actually returned data (has_data=True), the corresponding
    assembled_context section must exist and be non-empty.  Returns a list of
    issues (empty list = no problems detected).
    """
    issues: list[str] = []
    for step in dynamic_plan:
        if step.get("status") != "done":
            continue
        if not step.get("has_data", False):
            continue  # step ran but found nothing — context absence is expected
        tool = step.get("tool_name", "")
        header = _TOOL_TO_SECTION.get(tool)
        if not header:
            continue
        idx = assembled_context.find(header)
        if idx == -1:
            issues.append(
                f"Plan step '{tool}' returned findings but '{header}' section "
                f"is absent from assembled context"
            )
            continue
        content_start = idx + len(header)
        next_section = assembled_context.find("===", content_start)
        body = (
            assembled_context[content_start:next_section]
            if next_section != -1
            else assembled_context[content_start:]
        ).strip()
        if not body:
            issues.append(
                f"Plan step '{tool}' returned findings but '{header}' section "
                f"is empty in assembled context"
            )
    return issues


# ---------------------------------------------------------------------------
# Deterministic plan-adherence probes
# ---------------------------------------------------------------------------

def _normalize_for_match(s: str) -> str:
    """Lowercase + collapse whitespace/backticks to make verbatim matching resilient."""
    s = s.lower()
    s = s.replace("`", "")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _collect_adherence_findings(
    sql: str,
    state: SQLAgentState,
    assembled_context: str = "",
    dynamic_plan: list | None = None,
) -> list[str]:
    """Run deterministic plan-adherence checks and return a list of findings.

    Empty list means no issues surfaced by deterministic probes.
    """
    from nlsql.validation.batch_validator_helpers import classify_candidate_from_state

    probe_state = dict(state)
    if assembled_context:
        probe_state["assembled_context"] = assembled_context
    if dynamic_plan is not None:
        probe_state["dynamic_plan"] = dynamic_plan
    return classify_candidate_from_state(sql, probe_state).all_findings


def _validate_approved_joins(sql: str, approved_joins: list[dict], dialect: str) -> list[str]:
    """Require every physical JOIN to use an approved governed relationship."""
    try:
        parsed = sqlglot.parse_one(
            sql,
            read={"postgresql": "postgres", "postgres": "postgres"}.get(dialect, dialect),
        )
    except Exception as exc:
        return [f"Unable to validate JOIN policy: {exc}"]

    joins = list(parsed.find_all(exp.Join))
    if not joins:
        return []

    alias_map: dict[str, str] = {}
    for table in parsed.find_all(exp.Table):
        physical_name = (table.name or "").lower()
        if not physical_name:
            continue
        alias_map[physical_name] = physical_name
        if table.alias:
            alias_map[table.alias.lower()] = physical_name

    allowed_pairs: set[frozenset[tuple[str, str]]] = set()
    for item in approved_joins or []:
        left_table = str(item.get("left_table") or "").lower()
        right_table = str(item.get("right_table") or "").lower()
        left_column = str(item.get("left_column") or "").lower()
        right_column = str(item.get("right_column") or "").lower()
        if left_table and right_table and left_column and right_column:
            allowed_pairs.add(
                frozenset({(left_table, left_column), (right_table, right_column)})
            )

    issues: list[str] = []
    for join in joins:
        if str(join.args.get("kind") or "").upper() == "CROSS":
            issues.append("CROSS JOIN is not permitted without an approved relationship")
            continue
        on_expression = join.args.get("on")
        matched = False
        if on_expression is not None:
            for equality in on_expression.find_all(exp.EQ):
                left = equality.left
                right = equality.right
                if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                    continue
                left_table = alias_map.get((left.table or "").lower(), (left.table or "").lower())
                right_table = alias_map.get((right.table or "").lower(), (right.table or "").lower())
                pair = frozenset({
                    (left_table, (left.name or "").lower()),
                    (right_table, (right.name or "").lower()),
                })
                if left_table and right_table and pair in allowed_pairs:
                    matched = True
                    break
        if not matched:
            issues.append(
                f"JOIN is not backed by an approved relationship: `{join.sql()}`"
            )
    return issues


# ---------------------------------------------------------------------------
# LLM plan-adherence verdict
# ---------------------------------------------------------------------------

async def _run_llm_adherence_check(
    sql: str,
    state: SQLAgentState,
    deterministic_findings: list[str],
    dynamic_plan: list | None = None,
) -> PlanAdherenceVerdict:
    intent = state.get("structured_intent") or {}
    intent_class = state.get("intent_classification") or {}
    grounded_tables = state.get("grounded_tables") or []
    mandatory_filters = state.get("mandatory_filters") or []
    clarification_answers = state.get("clarification_answers") or []

    mandatory_filter_lines = "\n".join(
        f"- {mf.get('sql_fragment', '')}  ({mf.get('description', '')[:80]})"
        for mf in mandatory_filters if mf.get("sql_fragment")
    ) or "(none)"

    if isinstance(clarification_answers, list) and clarification_answers:
        clarification_block = "\n".join(
            f"- Q: {a.get('question_text', a.get('question_id', '?'))}\n  A: {a.get('answer', '(no answer)')}"
            for a in clarification_answers
        )
    elif isinstance(clarification_answers, dict) and clarification_answers:
        clarification_block = "\n".join(f"- {k}: {v}" for k, v in clarification_answers.items())
    else:
        clarification_block = "(none)"

    findings_block = "\n".join(f"- {f}" for f in deterministic_findings) or "(none)"

    plan_steps_block = _summarize_plan_steps(dynamic_plan or [])

    user_message = f"""Original user query:
{state.get("query", "")}

Structured intent:
- Metric: {intent.get('metric', 'N/A')}
- Dimensions: {', '.join(intent.get('dimensions', []))}
- Filters: {', '.join(intent.get('filters', []))}
- Time range: {intent.get('time_range', 'N/A')}
- Key entities: {', '.join(intent.get('key_entities', []))}
- Complexity: {intent.get('complexity', 'moderate')}

Intent classification:
- is_aggregation={intent_class.get('is_aggregation', False)}
- is_join_heavy={intent_class.get('is_join_heavy', False)}
- is_temporal={intent_class.get('is_temporal', False)}
- needs_business_rules={intent_class.get('needs_business_rules', True)}
- needs_derived_logic={intent_class.get('needs_derived_logic', False)}

User clarifications (authoritative — SQL MUST respect these exactly):
{clarification_block}

Grounded tables: {grounded_tables}

Mandatory filters (MUST all appear verbatim in SQL):
{mandatory_filter_lines}

Executed plan steps and their findings:
{plan_steps_block}

Deterministic findings already collected:
{findings_block}

Generated SQL:
{sql}

Return your verdict."""

    try:
        verdict_llm = get_llm_lite().with_structured_output(
            PlanAdherenceVerdict, method="function_calling"
        )
        verdict: PlanAdherenceVerdict = await verdict_llm.ainvoke([
            {"role": "system", "content": VALIDATOR_PROMPT},
            {"role": "user", "content": user_message},
        ])
    except Exception as e:
        _log.warning(f"[validator] LLM adherence call failed: {e} — defaulting to pass")
        return PlanAdherenceVerdict(verdict="pass", reason=f"LLM validator unavailable: {e}")
    return verdict


# ---------------------------------------------------------------------------
# Read-only enforcement + execution + DB-error classification
# ---------------------------------------------------------------------------

def _strip_sql_comments(sql: str) -> str:
    sql = _SQL_BLOCK_COMMENT.sub("", sql)
    sql = _SQL_LINE_COMMENT.sub("", sql)
    return sql.strip()


def _strip_string_literals(sql: str) -> str:
    """Replace single-quoted string values with empty placeholders.

    Prevents keywords like DROP/CREATE that appear inside IN ('drop ship only')
    from triggering the dangerous-mutation regex.
    """
    return _SQL_STRING_LITERAL.sub("''", sql)


def _is_read_only_sql(sql: str) -> bool:
    """Positive check — first non-comment SQL token must be SELECT or WITH.

    Belt-and-suspenders alongside the `\\b(INSERT|UPDATE|...)\\b` regex check:
    catches multi-statement payloads and obfuscated leading content where the
    keyword regex might still flag something but the first executable
    statement is a mutation.
    """
    return bool(validate_read_only_sql(sql).get("valid"))


def _classify_db_error(error_text: str) -> tuple[str, str]:
    """Map a raw DB exception string to (category, repair_hint).

    Hints are MySQL-flavoured because that is the most common runtime; they
    apply harmlessly to PostgreSQL retries because the sql_generator prompt
    is dialect-aware and will translate as needed.
    """
    lo = error_text.lower()

    if "illegal mix of collations" in lo or "collation" in lo and "mix" in lo:
        return (
            "collation_mismatch",
            "The JOIN/comparison crosses two columns with different MySQL collations. "
            "Add `COLLATE utf8mb4_unicode_ci` (or `utf8mb4_general_ci`) to the offending "
            "string column reference, or wrap one side in `CONVERT(col USING utf8mb4)`. "
            "Apply the COLLATE clause directly on the column expression in the ON or "
            "WHERE clause, e.g. `a.code = b.code COLLATE utf8mb4_unicode_ci`.",
        )
    if "unknown column" in lo:
        return (
            "missing_column",
            "A referenced column does not exist on the target table. Verify column names "
            "against the SCHEMA / COLUMN INTELLIGENCE sections of the assembled context "
            "and use only columns that are listed there.",
        )
    if "doesn't exist" in lo or "no such table" in lo or "relation" in lo and "does not exist" in lo:
        return (
            "missing_table",
            "A referenced table does not exist or is not accessible. Use only tables from "
            "the grounded_tables list. If a table was referenced via wrong schema/qualifier, "
            "drop the qualifier or use the canonical name from SCHEMA.",
        )
    if "ambiguous" in lo and "column" in lo:
        return (
            "ambiguous_column",
            "A column name is referenced without table qualification and exists in multiple "
            "joined tables. Qualify every column with its table alias (e.g. `t.column_name`).",
        )
    if "syntax error" in lo or "you have an error in your sql syntax" in lo:
        return (
            "syntax_error",
            "The generated SQL has a syntax error. Re-check brackets, missing commas, "
            "reserved-word usage, and dialect-specific keywords.",
        )
    if "data too long" in lo or "incorrect" in lo and "value" in lo or "truncated" in lo:
        return (
            "type_error",
            "A value did not match the target column's type. Cast literals explicitly "
            "(`CAST('2024-01-01' AS DATE)`, `CAST(x AS DECIMAL(10,2))`) and avoid string "
            "comparisons against numeric or date columns without conversion.",
        )
    if "division by zero" in lo:
        return (
            "division_by_zero",
            "Guard divisions with `NULLIF(denominator, 0)` or a CASE expression so the "
            "query returns NULL instead of erroring on zero denominators.",
        )
    if "timeout" in lo or "lock wait timeout" in lo:
        return (
            "timeout",
            "The query timed out. Add an explicit LIMIT, replace `SELECT *` with the "
            "specific columns required, or push filters earlier in the WHERE clause.",
        )
    return ("execution_error", "Re-examine the SQL against the assembled context and grounded tables.")


def _execute_sql(state: SQLAgentState) -> tuple[list[dict[str, Any]], str | None]:
    """Run the generated SQL against the analytics destination.

    Read-only by contract: the caller has already verified _is_read_only_sql()
    and the rule-3 dangerous-keyword regex. Returns (rows, error_text). On
    any DB-side error, returns ([], <stringified exception>).
    """
    sql = state["generated_sql"]
    connection_id = state["connection_id"]
    db_type = str(state.get("db_type", "") or "").lower()

    if db_type in {"excel", "gsheet"}:
        file_source = state.get("file_source")
        if not file_source:
            return [], "File source metadata is unavailable for this connection"
        try:
            rows = execute_file_query(sql, file_source)
            return [convert_decimals_for_json(r) for r in rows], None
        except Exception as exc:
            return [], str(exc)

    if connection_id not in connection_pool.pools:
        return [], "Database connection pool not available"

    try:
        timeout_s = estimate_query_timeout_seconds(sql)
        with connection_pool.pools[connection_id]["pool"].connect() as pool_conn:
            apply_statement_timeout(pool_conn, timeout_s)
            result = pool_conn.execute(text(sql))
            rows = [dict(row) for row in result.mappings().all()]
            return [convert_decimals_for_json(r) for r in rows], None
    except Exception as exc:
        return [], str(exc)


async def _execute_sql_async(state: SQLAgentState) -> tuple[list[dict[str, Any]], str | None]:
    """Off-thread wrapper so the graph event loop is never blocked on DB I/O."""
    return await asyncio.to_thread(_execute_sql, state)


async def _execute_and_route(
    state: SQLAgentState,
    sql: str,
    attempts: int,
    deterministic_findings: list[str],
) -> Command:
    """Execute the validated SQL; on DB error, classify and retry the generator.

    On success: forwards to response_synthesizer with query_result populated and
    sql_executed=True so the synthesiser does not re-run the query.

    On execution failure within budget: routes back to sql_generator with a
    targeted repair hint appended to eval_errors. Increments
    execution_retry_count, which is independent of the static-check
    retry_count budget.

    On execution failure with budget exhausted: forwards to response_synthesizer
    so the user gets a synthesised error response rather than a hung pipeline.
    """
    rows, exec_error = await _execute_sql_async(state)

    if exec_error is None:
        await adispatch_custom_event("validation_decision", {
            "verdict": "pass",
            "reason": f"SQL executed successfully ({len(rows)} row(s))",
            "critical_issues": [],
        })
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": [],
                "plan_adherence_issues": [],
                "query_result": rows,
                "sql_executed": True,
            },
            goto="response_synthesizer",
        )

    category, repair_hint = _classify_db_error(exec_error)
    exec_retry = state.get("execution_retry_count", 0)

    _log.warning(
        f"[validator] SQL execution failed (attempt {exec_retry + 1}/{MAX_EXECUTION_RETRIES}): "
        f"category={category} error={exec_error[:200]!r}"
    )

    if exec_retry + 1 >= MAX_EXECUTION_RETRIES:
        # Budget exhausted — surface a useful error instead of looping.
        terminal_msg = (
            f"SQL execution failed after {exec_retry + 1} attempts ({category}): "
            f"{exec_error[:300]}"
        )
        await adispatch_custom_event("validation_decision", {
            "verdict": "hard_fail",
            "reason": f"Execution retry budget exhausted ({category})",
            "critical_issues": [terminal_msg],
        })
        await stream_reasoning("validator", "validator",
            f"The SQL still fails to execute after {exec_retry + 1} repair attempts ({category}). "
            "I'll surface the database error so you can see what went wrong rather than retrying indefinitely."
        )
        return Command(
            update={
                "validation_attempts": attempts,
                "execution_retry_count": exec_retry + 1,
                "eval_errors": state.get("eval_errors", []) + [terminal_msg],
                "plan_adherence_issues": deterministic_findings + [terminal_msg],
                "query_result": [],
                "sql_executed": True,
            },
            goto="response_synthesizer",
        )

    retry_msg = (
        f"SQL execution error ({category}): {exec_error[:300]}\n"
        f"REPAIR HINT: {repair_hint}"
    )
    await adispatch_custom_event("validation_decision", {
        "verdict": "retry",
        "reason": f"Execution failed ({category}) — regenerating SQL",
        "critical_issues": [retry_msg],
    })
    await stream_reasoning("validator", "validator",
        f"Execution failed with a {category.replace('_', ' ')}. "
        "I'm sending the error back to the SQL generator with a targeted fix instruction."
    )
    return Command(
        update={
            "validation_attempts": attempts,
            "execution_retry_count": exec_retry + 1,
            "eval_errors": state.get("eval_errors", []) + [retry_msg],
            "plan_adherence_issues": [retry_msg],
        },
        goto="sql_generator",
    )


# ---------------------------------------------------------------------------
# Main node
# ---------------------------------------------------------------------------

async def validator_node(state: SQLAgentState) -> Command:
    """Validate generated SQL: rule checks first, then plan adherence (deterministic + LLM)."""
    sql = state.get("generated_sql", "") or ""
    attempts = state.get("validation_attempts", 0) + 1
    assembled_context: str = state.get("assembled_context", "") or ""
    dynamic_plan: list = state.get("dynamic_plan") or []
    await adispatch_custom_event("validation_start", {"attempt": attempts})

    # ── Rule check 0: No tables grounded ───────────────────────────────────
    if not state.get("grounded_tables"):
        await stream_reasoning("validator", "validator",
            "Hit a blocker: no tables were identified for this query. "
            "This usually means the query terms don't match any accessible table in the schema, "
            "or the table selection step came up empty. "
            "I'll return a descriptive error message so you know what happened and can try rephrasing."
        )
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": state.get("eval_errors", []) + [
                    "No relevant tables could be identified for this query. "
                    "Please check your table selection settings or rephrase your query."
                ],
            },
            goto="response_synthesizer",
        )

    # ── Rule check 1: Empty SQL ────────────────────────────────────────────
    if not sql.strip():
        await stream_reasoning("validator", "validator",
            "Something unexpected happened — the SQL generator returned an empty string. "
            "This shouldn't occur in normal operation and is likely an edge case in how "
            "the model interpreted the context. "
            "I'll surface an error message so you know what happened."
        )
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": state.get("eval_errors", []) + ["Generated SQL is empty"],
            },
            goto="response_synthesizer",
        )

    # ── Rule check 2: UNABLE_TO_GENERATE replan signal ─────────────────────
    if sql.strip().startswith("UNABLE_TO_GENERATE:"):
        reason = sql.strip().replace("UNABLE_TO_GENERATE:", "").strip()
        replan_count = state.get("replan_count", 0)

        if replan_count >= MAX_REPLAN_FROM_UNABLE:
            unable_error = f"Unable to generate SQL: required tables are not available in the schema. {reason[:300]}"
            await stream_reasoning("validator", "validator",
                "After multiple attempts, the SQL generator still can't produce a valid query. "
                "The most likely cause is that the data your question requires either isn't "
                "in an accessible table, or the schema doesn't expose those columns. "
                "I'll return an explanation so you can refine your question or check the schema."
            )
            return Command(
                update={
                    "validation_attempts": attempts,
                    "eval_errors": state.get("eval_errors", []) + [unable_error],
                },
                goto="response_synthesizer",
            )

        # Extract table hints from the reason text
        effective_lower = {t.lower() for t in state["effective_tables"]}
        all_words = re.findall(r'\b([a-z][a-z0-9_]{3,})\b', reason.lower())
        matched_tables = [w for w in all_words if w in effective_lower]
        candidate_tables = re.findall(r'\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b', reason.lower())
        focused_hints_list = list(dict.fromkeys(matched_tables + candidate_tables))
        search_query = " ".join(focused_hints_list) if focused_hints_list else reason[:200]

        await stream_reasoning("validator", "validator",
            "The SQL model flagged that it can't generate a query with the current context — "
            "the required data might be in a different table than what was found. "
            "I'm going to add a targeted table search step and try rebuilding "
            "the context with more focused hints. This kind of retry usually does the trick."
        )

        dynamic_plan = list(state.get("dynamic_plan", []))
        current_index = len(dynamic_plan)
        new_step: PlanStep = {
            "step_id": current_index,
            "tool_name": "kb_table_search",
            "description": f"Re-search for tables with focused hints: {search_query[:80]}",
            "search_query": search_query,
            "reasoning": f"SQL generator was unable to generate: {reason[:200]}",
            "status": "pending",
            "result_summary": "",
        }
        dynamic_plan.append(new_step)

        return Command(
            update={
                "validation_attempts": attempts,
                "dynamic_plan": dynamic_plan,
                "current_step_index": current_index,
                "replan_count": replan_count + 1,
                "retry_count": 0,
                "generated_sql": "",
                "assembled_context": "",
            },
            goto="dynamic_executor",
        )

    # ── Rule check 3: Dangerous mutations + positive read-only ─────────────
    # Two layered guards: keyword regex (catches anywhere in the SQL) AND a
    # positive first-token check (must be SELECT or WITH after stripping
    # comments). Multi-statement payloads or obfuscated leading content can't
    # slip through both.
    dangerous_pattern = r'\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|CREATE|REPLACE|GRANT|REVOKE)\b'
    # Strip string literals before the keyword scan so values like 'drop ship only'
    # or 'create' inside IN (...) clauses don't trigger false positives.
    sql_no_literals = _strip_string_literals(sql)
    read_only_check = validate_read_only_sql(sql, dialect=state.get("db_type") or "postgresql")
    if re.search(dangerous_pattern, sql_no_literals, re.IGNORECASE) or not read_only_check.get("valid"):
        blocked_reason = (
            "Dangerous or non-read-only SQL blocked: "
            f"{read_only_check.get('error') or 'SQL is not read-only'}"
        )
        await stream_reasoning("validator", "validator",
            "Blocked — the generated SQL is not a pure read query. "
            "This endpoint is read-only for your safety, so I'm stopping here "
            "and returning an error rather than executing the query."
        )
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": state.get("eval_errors", []) + [
                    blocked_reason
                ],
                "blocked_reason": blocked_reason,
                "sql_executed": True,  # prevent response_synthesizer from re-executing
                "query_result": [],
            },
            goto="response_synthesizer",
        )

    # ── Rule check 4: Ungrounded columns → retry sql_generator ─────────────
    column_map = state.get("column_map") or {}
    retry_count = state.get("retry_count", 0)
    if column_map and retry_count < MAX_SQL_RETRIES:
        ungrounded = _find_ungrounded_columns(sql, column_map)
        if ungrounded:
            error_msg = f"SQL references columns not found in schema: {ungrounded[:5]}"
            await stream_reasoning("validator", "validator",
                "I spotted some column names in the generated SQL that don't match the schema — "
                "this usually means the model hallucinated a column name. "
                "I'm feeding the error back to the SQL generator so it can correct itself."
            )
            return Command(
                update={
                    "validation_attempts": attempts,
                    "eval_errors": state.get("eval_errors", []) + [error_msg],
                    "retry_count": retry_count + 1,
                    "plan_adherence_issues": [error_msg],
                },
                goto="sql_generator",
            )

    # ── Plan adherence: deterministic probes ───────────────────────────────
    deterministic_findings = _collect_adherence_findings(sql, state, assembled_context, dynamic_plan)
    mandatory_filter_findings = validate_mandatory_filters(
        sql,
        state.get("mandatory_filters") or [],
        dialect=state.get("db_type") or "postgresql",
    )
    deterministic_findings = [
        finding
        for finding in deterministic_findings
        if not finding.lower().startswith("missing mandatory filter:")
    ] + mandatory_filter_findings

    join_policy_findings = _validate_approved_joins(
        sql,
        state.get("kb_joins") or [],
        str(state.get("db_type") or "postgresql").lower(),
    )
    deterministic_findings.extend(join_policy_findings)

    hard_policy_findings = mandatory_filter_findings + join_policy_findings
    if hard_policy_findings and retry_count < MAX_SQL_RETRIES:
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": state.get("eval_errors", []) + hard_policy_findings,
                "plan_adherence_issues": hard_policy_findings,
                "retry_count": retry_count + 1,
            },
            goto="sql_generator",
        )

    if hard_policy_findings:
        blocked_reason = "; ".join(hard_policy_findings[:3])
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": state.get("eval_errors", []) + hard_policy_findings,
                "plan_adherence_issues": hard_policy_findings,
                "blocked_reason": blocked_reason,
                "sql_executed": True,
                "query_result": [],
            },
            goto="response_synthesizer",
        )

    # If we've already retried the max number of times, stop gating on adherence
    # and just pass through — better to ship a "good enough" SQL than loop.
    # Exception: if SQL contains zero grounded tables, shipping it would silently
    # return wrong data. Return a descriptive error instead.
    if retry_count >= MAX_SQL_RETRIES:
        no_grounded_tables = any(
            "none of the grounded tables" in f.lower() for f in deterministic_findings
        )
        if no_grounded_tables:
            _log.warning(
                f"[validator] Retry budget exhausted but SQL references no grounded tables — "
                f"returning error. Findings: {deterministic_findings}"
            )
            await adispatch_custom_event("validation_decision", {
                "verdict": "hard_fail",
                "reason": "SQL does not reference any grounded table after retries",
                "critical_issues": deterministic_findings,
            })
            await stream_reasoning("validator", "validator",
                "After multiple retries the SQL still doesn't reference any of the grounded tables. "
                "Shipping this would return meaningless results, so I'm returning an error instead."
            )
            return Command(
                update={
                    "validation_attempts": attempts,
                    "eval_errors": state.get("eval_errors", []) + [
                        "SQL does not reference any grounded table after retries. "
                        f"Issues: {'; '.join(deterministic_findings[:3])}"
                    ],
                    "plan_adherence_issues": deterministic_findings,
                },
                goto="response_synthesizer",
            )
        _log.info(
            f"[validator] Retry budget exhausted (retry_count={retry_count}); "
            f"skipping LLM adherence. Findings: {deterministic_findings}"
        )
        await adispatch_custom_event("validation_decision", {
            "verdict": "pass",
            "reason": "Retry budget exhausted — shipping best-effort SQL",
            "critical_issues": deterministic_findings,
        })
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": [],
                "plan_adherence_issues": deterministic_findings,
            },
            goto="response_synthesizer",
        )

    # ── Plan adherence: LLM verdict ────────────────────────────────────────
    verdict = await _run_llm_adherence_check(sql, state, deterministic_findings, dynamic_plan)
    _log.info(
        f"[validator] LLM verdict={verdict.verdict} reason={verdict.reason!r} "
        f"critical_issues={verdict.critical_issues}"
    )

    await adispatch_custom_event("validation_decision", {
        "verdict": verdict.verdict,
        "reason": verdict.reason,
        "critical_issues": verdict.critical_issues,
    })

    if verdict.verdict == "pass":
        await stream_reasoning("validator", "validator",
            "Validation passed — the SQL satisfies the intent, applies mandatory filters, "
            "and uses the grounded tables correctly. Executing it now to confirm it runs."
        )
        return await _execute_and_route(state, sql, attempts, deterministic_findings)

    if verdict.verdict == "hard_fail":
        await stream_reasoning("validator", "validator",
            f"Validation hard-failed: {verdict.reason[:200]}. "
            "I'll return the error rather than executing an SQL that won't answer your question."
        )
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": state.get("eval_errors", []) + [
                    f"SQL does not satisfy the query intent: {verdict.reason[:300]}"
                ],
                "plan_adherence_issues": verdict.critical_issues,
            },
            goto="response_synthesizer",
        )

    # verdict == "retry"
    # If adherence retry budget is exhausted, stop looping and ship.
    if retry_count >= MAX_ADHERENCE_RETRIES:
        _log.info(
            f"[validator] Adherence retry budget exhausted (retry_count={retry_count}); "
            f"shipping best-effort SQL. Issues: {verdict.critical_issues}"
        )
        return Command(
            update={
                "validation_attempts": attempts,
                "eval_errors": [],
                "plan_adherence_issues": verdict.critical_issues,
            },
            goto="response_synthesizer",
        )

    issue_msg = "Plan-adherence retry: " + "; ".join(verdict.critical_issues[:3]) if verdict.critical_issues else f"Plan-adherence retry: {verdict.reason}"
    await stream_reasoning("validator", "validator",
        f"The SQL needs a fix: {verdict.reason[:200]}. "
        "Sending it back to the SQL generator with specific corrections."
    )
    return Command(
        update={
            "validation_attempts": attempts,
            "eval_errors": state.get("eval_errors", []) + [issue_msg],
            "retry_count": retry_count + 1,
            "plan_adherence_issues": verdict.critical_issues,
        },
        goto="sql_generator",
    )


# Backwards-compat alias — old graph code or tests may still import this name.
self_evaluator_node = validator_node
