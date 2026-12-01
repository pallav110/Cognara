import logging
from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.prompts_v2 import SQL_MODIFIER_SYSTEM_PROMPT
from nlsql.state import NLSQLState
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.nodes.sql_modifier")


def _schema_block_for_modifier(state: NLSQLState) -> str:
    column_context = state.get("column_context") or {}
    if not column_context:
        return ""
    lines = ["Schema — use only these column names (do not invent columns):"]
    for table, cols in sorted(column_context.items()):
        if not cols:
            continue
        sample = list(cols)[:48]
        suffix = " …" if len(cols) > 48 else ""
        lines.append(f"- {table}: {', '.join(sample)}{suffix}")
    if len(lines) <= 1:
        return ""
    lines.append(
        "For year filters use YEAR(<date_column>) = <year> or a date range on a listed date column."
    )
    return "\n" + "\n".join(lines) + "\n"


async def sql_modifier_node(state: NLSQLState) -> dict:
    query = state.get("query", "")
    follow_up_type = state.get("follow_up_type", "new")
    chat_history = state.get("chat_history") or []

    # Build numbered turn history with SQL (oldest → newest)
    turn_lines = []
    turn_num = 0
    any_sql_found = False
    i = 0
    while i < len(chat_history):
        msg = chat_history[i]
        if msg.get("role") == "user":
            turn_num += 1
            user_text = (msg.get("content") or "").strip()
            sql_text = ""
            if i + 1 < len(chat_history) and chat_history[i + 1].get("role") == "assistant":
                sql_text = (chat_history[i + 1].get("_sql") or "").strip()
                i += 1
            if sql_text:
                any_sql_found = True
            turn_lines.append(f"Turn {turn_num}")
            turn_lines.append(f"User: {user_text}")
            turn_lines.append(f"SQL: {sql_text or '(no SQL — conversational answer)'}")
            turn_lines.append("")
        i += 1

    history_block = "\n".join(turn_lines).strip()

    # Log to memory_logs.txt
    try:
        from nlsql.agent_core.memory import log_memory_action
        log_memory_action(
            action_type="USE_BY_SQL_MODIFIER",
            session_id=state.get("db_session_id") or 0,
            details={
                "query": query,
                "follow_up_type": follow_up_type,
                "turns_in_history": turn_num,
            }
        )
    except Exception as e:
        _log.warning(f"memory_action_failed: {e}")

    await adispatch_custom_event("sql_modifier_start", {"follow_up_type": follow_up_type})

    if not any_sql_found:
        prior_sql = (state.get("prior_sql") or "").strip()
        if prior_sql and prior_sql.upper().startswith("SELECT"):
            turn_lines = [
                "Turn 1",
                f"User: {query}",
                f"SQL: {prior_sql}",
                "",
            ]
            history_block = "\n".join(turn_lines).strip()
            any_sql_found = True
        else:
            _log.info("no_prior_sql: new query")
            return {"follow_up_type": "new", "modification_type": "structural"}

    if follow_up_type == "repeat":
        # For repeat, still use most recent SQL directly
        prior_sql = ""
        for turn in reversed(chat_history):
            if turn.get("role") == "assistant":
                sql = turn.get("_sql")
                if sql and sql.strip().upper().startswith("SELECT"):
                    prior_sql = sql
                    break
        await adispatch_custom_event("sql_modifier_complete", {"type": "repeat"})
        return {
            "generated_sql": prior_sql,
            "prior_sql": prior_sql,
            "modification_type": "cosmetic",
            "sql_explanation": "Repeating previous query.",
        }

    # Determine target database dialect for SQL generation
    db_dialect = "mysql"
    connection_id = state.get("connection_id")
    if connection_id:
        try:
            from nlsql.agent_core.tools import get_langchain_db
            db_tool = get_langchain_db(int(connection_id))
            raw_dialect = (getattr(db_tool, "dialect", "mysql") or "mysql").lower().strip()
            dialect_mapping = {
                "postgresql": "postgres",
                "postgres": "postgres",
                "mysql": "mysql",
                "sqlite": "sqlite",
                "oracle": "oracle",
                "mssql": "tsql",
            }
            db_dialect = dialect_mapping.get(raw_dialect, raw_dialect)
            _log.info(f"sql_modifier_dialect: connection_id={connection_id} dialect={db_dialect}")
        except Exception as e:
            _log.warning(f"sql_modifier_dialect_lookup_failed: {e}, using default mysql")

    # Inject dialect-specific guidance into prompt
    dialect_note = f"\nIMPORTANT: Generate SQL for {db_dialect.upper()} database."
    if db_dialect == "mysql":
        dialect_note += "\n  - For date arithmetic: use DATE_SUB(date, INTERVAL N DAY) not INTERVAL '7 days'"
        dialect_note += "\n  - INTERVAL syntax: INTERVAL 7 DAY (not '7 days')"
    elif db_dialect == "postgresql":
        dialect_note += "\n  - For date arithmetic: use CURRENT_DATE - INTERVAL '7 days' (with quotes on literal)"
        dialect_note += "\n  - EXTRACT/date functions work as-is"

    schema_block = _schema_block_for_modifier(state)
    llm = get_llm()
    llm_input = [
        {"role": "system", "content": SQL_MODIFIER_SYSTEM_PROMPT + dialect_note},
        {"role": "user", "content": (
            f"Conversation history (oldest → newest):\n\n{history_block}\n\n"
            f"Current request: {query}\n"
            f"{schema_block}\nModify:"
        )},
    ]
    response = await llm.ainvoke(llm_input)

    modified = (response.content or "").strip()

    for fence in ("```sql", "```SQL", "```"):
        modified = modified.replace(fence, "").strip()

    if modified.upper().startswith("STRUCTURAL_CHANGE"):
        reason = modified.split(":", 1)[1].strip() if ":" in modified else ""
        _log.info(f"structural_change: {reason}")
        dash_mod = state.get("is_dashboard_modification") or state.get("is_report_modification")
        prior_sql = (state.get("prior_sql") or "").strip()
        if dash_mod and prior_sql:
            _log.info("dashboard/report modification: retrying sql_modifier after STRUCTURAL_CHANGE")
            retry_input = [
                {"role": "system", "content": SQL_MODIFIER_SYSTEM_PROMPT + dialect_note},
                {"role": "user", "content": (
                    f"Prior SQL:\n{prior_sql}\n\n"
                    f"User request: {query}\n"
                    f"{schema_block}\n"
                    "Return ONLY the complete modified read-only SQL (SELECT or WITH ... SELECT). "
                    "Never respond STRUCTURAL_CHANGE."
                )},
            ]
            retry_resp = await llm.ainvoke(retry_input)
            modified_retry = (retry_resp.content or "").strip()
            for fence in ("```sql", "```SQL", "```"):
                modified_retry = modified_retry.replace(fence, "").strip()
            if modified_retry.upper().startswith(("SELECT", "WITH")):
                await adispatch_custom_event("sql_modifier_complete", {"type": "refine"})
                return {
                    "generated_sql": modified_retry,
                    "prior_sql": prior_sql,
                    "modification_type": "cosmetic",
                    "follow_up_type": "refine",
                    "sql_explanation": f"Modified query for: {query}",
                }
        return {"follow_up_type": "new", "modification_type": "structural"}

    _log.info(f"sql_modified: len={len(modified)}, type={follow_up_type}")
    await adispatch_custom_event("sql_modifier_complete", {"type": follow_up_type})
    return {
        "generated_sql": modified,
        "prior_sql": modified,
        "modification_type": "cosmetic",
        "sql_explanation": f"Modified query for: {query}",
    }
