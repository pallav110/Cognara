import asyncio
from sqlalchemy import text
from typing import List, Dict, Any

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.prompts import SYNTHESIS_PROMPT
from core.connection_pool import connection_pool
from services.duckdb_source_executor import execute_query as execute_file_query
from services.llm_provider import get_llm_lite
from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
from utils.report_helpers import convert_decimals_for_json


async def response_synthesizer_node(state: SQLAgentState) -> dict:
    """Generate final response to user based on query results and context."""
    if state.get("blocked_reason"):
        return {
            "query_result": [],
            "final_response": (
                "I could not run this query because it failed a required data-safety policy: "
                f"{state['blocked_reason']}"
            ),
        }
    # If fatal error before SQL was even generated
    if state.get("error_message") and not state.get("generated_sql"):
        return {"final_response": state["error_message"]}

    # Pass-through: upstream node (e.g. meta_responder) already composed the response
    if state.get("final_response") and state.get("sql_executed") and not state.get("generated_sql"):
        return {
            "query_result": state.get("query_result") or [],
            "final_response": state["final_response"],
        }

    query_result: List[Dict[str, Any]] = list(state.get("query_result") or [])
    error_note = None

    if state.get("sql_only", False):
        generated_sql = state.get("generated_sql", "") or ""
        if not generated_sql:
            eval_errors = state.get("eval_errors", [])
            error_msg = (
                state.get("error_message")
                or (eval_errors[-1] if eval_errors else None)
                or "Unable to generate SQL for this query."
            )
            return {"query_result": [], "final_response": error_msg}
        return {
            "query_result": [],
            "final_response": generated_sql,
        }

    # Validator now executes the SQL itself when verdict==pass and uses an
    # execution-error retry hop on failures. When it has executed, the result
    # (success or terminal failure) is already in state — do not re-execute.
    already_executed = bool(state.get("sql_executed"))

    if (
        not already_executed
        and state["generated_sql"]
        and not state["generated_sql"].strip().upper().startswith("UNABLE_TO_GENERATE")
    ):
        try:
            db_type = str(state.get("db_type", "") or "").lower()
            if db_type in {"excel", "gsheet"}:
                file_source = state.get("file_source")
                if not file_source:
                    error_note = "File source metadata is unavailable for this connection"
                else:
                    rows = await asyncio.to_thread(
                        execute_file_query,
                        state["generated_sql"],
                        file_source,
                    )
                    query_result = [convert_decimals_for_json(row) for row in rows]
            else:
                # Ensure connection pool exists
                if state["connection_id"] not in connection_pool.pools:
                    error_note = "Database connection pool not available"
                else:
                    # Execute SQL using the same pattern as ai_engine.py
                    def execute_query_sync() -> List[Dict[str, Any]]:
                        sql = state["generated_sql"]
                        timeout_s = estimate_query_timeout_seconds(sql)
                        with connection_pool.pools[state["connection_id"]]["pool"].connect() as pool_conn:
                            apply_statement_timeout(pool_conn, timeout_s)
                            # Handle PostgreSQL schema if needed
                            if state.get("db_type", "").lower() == "postgresql":
                                # Note: schema handling would go here if needed
                                pass

                            result = pool_conn.execute(text(sql))
                            # Use mappings().all() to get dict rows like ai_engine.py
                            return [dict(row) for row in result.mappings().all()]

                    rows = await asyncio.to_thread(execute_query_sync)
                    # Convert decimals for JSON serialization
                    query_result = [convert_decimals_for_json(row) for row in rows]

        except Exception as exc:
            # Soft failure — surface in answer, don't crash the pipeline
            error_note = str(exc)

    # Build synthesis prompt context
    synthesis_context = f"""
    Original Query: {state.get('query', '')}

    Generated SQL: {state.get('generated_sql', '')}

    Query Results ({len(query_result)} rows): {query_result[:50]}

    Evaluation Errors: {state.get('eval_errors', [])}
    """

    if error_note:
        synthesis_context += f"\nSQL Execution Error: {error_note}"

    synthesis_prompt = [
        {"role": "system", "content": SYNTHESIS_PROMPT},
        {"role": "user", "content": synthesis_context},
    ]

    # Stream tokens so the streaming layer can emit `token` SSE events live.
    chunks: list[str] = []
    async for chunk in get_llm_lite().astream(synthesis_prompt):
        content = getattr(chunk, "content", "") or ""
        if content:
            chunks.append(content)
    final_response = "".join(chunks).strip()

    return {
        "query_result": query_result,
        "final_response": final_response,
    }
