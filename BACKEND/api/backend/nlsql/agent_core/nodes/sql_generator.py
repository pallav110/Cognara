import logging
import re

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.prompts import SQL_GENERATION_PROMPT, SQL_RETRY_PROMPT
from nlsql.agent_core.reasoning import stream_reasoning
from services.llm_provider import get_llm
from services.sql_postprocess import postprocess_sql

_log = logging.getLogger("nlsql.agent_core.nodes.sql_generator")


def _apply_postgres_casts(sql: str) -> str:
    """Add ::timestamptz casts to date/time function arguments that are quoted column refs.

    Text-stored timestamp columns (common in MongoDB-migrated schemas) cause
    date_trunc/DATE_PART/EXTRACT to fail without an explicit cast.
    Only patches cases that don't already have a :: cast.
    """
    # date_trunc('period', "col") → date_trunc('period', "col"::timestamptz)
    sql = re.sub(
        r'(date_trunc\s*\(\s*\'[^\']+\'\s*,\s*)("[\w]+")\s*(?!:)',
        r'\1\2::timestamptz',
        sql, flags=re.IGNORECASE
    )
    # DATE_PART('part', "col") → DATE_PART('part', "col"::timestamptz)
    sql = re.sub(
        r'(DATE_PART\s*\(\s*\'[^\']+\'\s*,\s*)("[\w]+")\s*(?!:)',
        r'\1\2::timestamptz',
        sql, flags=re.IGNORECASE
    )
    # EXTRACT(PART FROM "col") → EXTRACT(PART FROM "col"::timestamptz)
    sql = re.sub(
        r'(EXTRACT\s*\(\s*\w+\s+FROM\s+)("[\w]+")\s*(?!:)',
        r'\1\2::timestamptz',
        sql, flags=re.IGNORECASE
    )
    return sql


async def sql_generator_node(state: SQLAgentState) -> dict:
    """Generate SQL query using pre-assembled assembled_context from context_builder."""
    _log.info(f"[SQL_GENERATOR] Received grounded_tables: {state['grounded_tables']}")

    # Use assembled_context if available, fallback to minimal context
    context = state.get("assembled_context", "")

    if not context:
        # Fallback if context_builder wasn't run
        context = f"Query: {state['query']}\nDatabase: {state['db_type']}"

    # Choose prompt based on retry count. On retries, the SQL_RETRY_PROMPT
    # already embeds previous_sql + error_context — don't duplicate them in the
    # user message.
    if state["retry_count"] > 0:
        formatted_prompt = SQL_RETRY_PROMPT.format(
            previous_sql=state.get('generated_sql', ''),
            error_context='\n'.join(state.get('eval_errors', []))
        )
        system_message = {"role": "system", "content": formatted_prompt}
    else:
        system_message = {"role": "system", "content": SQL_GENERATION_PROMPT}
    
    user_message = {"role": "user", "content": context}
    
    # Call LLM
    response = await get_llm().ainvoke([system_message, user_message])
    sql = response.content.strip()
    
    # Strip markdown fences if present
    if sql.startswith("```"):
        sql = sql.split("```")[1]
        if sql.startswith("sql"):
            sql = sql[3:]
        sql = sql.strip()

    # Don't modify UNABLE_TO_GENERATE sentinels — return them as-is so
    # the self_evaluator can detect and route them correctly.
    if sql.upper().startswith("UNABLE_TO_GENERATE"):
        return {
            "generated_sql": sql,
            "retry_count": state["retry_count"] + 1,
        }

    # Strip trailing semicolons before LIMIT enforcement — LLMs often append them,
    # and appending " LIMIT 1000" after ";" produces invalid MySQL syntax.
    sql = sql.rstrip('; \t\n\r')

    # For PostgreSQL, add ::timestamptz casts to date function args that are
    # quoted text columns — text-stored timestamps fail without explicit cast.
    if state.get("db_type", "").lower() == "postgresql":
        # Deterministic safety net behind the prompt's MANDATORY QUOTING rule:
        # the data was migrated from MongoDB and kept mixed-case column names,
        # which PostgreSQL folds to lower-case unless double-quoted. Quote any
        # camelCase column the model left bare BEFORE casts so the cast regex
        # (which looks for "col") can also match the newly-quoted columns.
        # Idempotent + PostgreSQL-only: skips already-quoted names and never
        # runs for MySQL (where "x" is a string literal, not an identifier).
        sql = postprocess_sql(sql, column_context=state.get("column_map"))
        sql = _apply_postgres_casts(sql)

    # DESCRIBE/DESC don't support LIMIT — skip enforcement
    if not re.match(r'^\s*(describe|desc)\b', sql, re.IGNORECASE):
        sql_upper = sql.upper()
        limit_pattern = r'\bLIMIT\s+\d+'
        has_valid_limit = bool(re.search(limit_pattern, sql_upper))

        if not has_valid_limit:
            sql = re.sub(r'\bLIMIT\s+\d*', '', sql, flags=re.IGNORECASE).strip()
            sql += " LIMIT 1000"

    # Stream reasoning describing what kind of SQL was produced
    has_join  = "JOIN" in sql.upper()
    has_group = "GROUP BY" in sql.upper()
    qtype_parts = []
    if has_join:  qtype_parts.append("multi-table JOIN")
    if has_group: qtype_parts.append("GROUP BY aggregation")
    qtype_str = " with ".join(qtype_parts) if qtype_parts else "single-table SELECT"

    if state["retry_count"] > 0:
        reasoning_msg = (
            f"Second attempt done — {qtype_str} query written. "
            f"I've adjusted the approach based on the validation feedback from the previous attempt "
            f"and tried to correct whatever was causing the issue. "
            f"Sending it back to the validator to check before we run it."
        )
    else:
        join_note = (
            "The query spans multiple tables using the join paths we mapped out in the context step. "
            if has_join else ""
        )
        agg_note = (
            "Results are grouped and aggregated as your question requires. "
            if has_group else ""
        )
        reasoning_msg = (
            f"Query written — it's a {qtype_str}. "
            + join_note
            + agg_note
            + "Handing it off to the validator before running."
        )
    await stream_reasoning("sql_generator", "sql_generator", reasoning_msg)

    return {
        "generated_sql": sql,
        "retry_count": state["retry_count"] + 1,
    }
