import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig
from nlsql.prompts_v2 import (
    GREETING_SYSTEM_PROMPT,
    META_AGENT_LEARNING_CONFIRMATION_SYSTEM_PROMPT,
    META_EXPLAIN_SYSTEM_PROMPT,
)
from nlsql.state import TimezoneExtraction
from prompts.spxbi_platform_guide import get_platform_help_system_prompt
from nlsql.state import NLSQLState
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.nodes.meta_agent")

# Routes that need data context (prior SQL/results) — use generate_conversational_answer
_META_ROUTES = {
    "meta_explain", "meta_summary", "meta_compare", "meta_followup", "meta_refine",
    "meta_sql", "meta_chart", "meta_tables", "meta_metric"
}

# Routes that are pure conversation with no data context needed
_CONV_ROUTES = {"simple_greeting", "outofscope", "incontext", "conversational"}


from nlsql.inline_instruction_retrieval import fetch_inline_instructions_traced


async def _compute_target_location_time(
    query: str, source_dt: datetime, user_tz: str, conv_ctx: str = ""
) -> tuple[str | None, str | None]:
    """If query asks about time in a specific location, compute it server-side.

    Always calls structured LLM with conv_ctx to detect timezone queries
    (including follow-ups like "in london?" or "and tokyo?") and conversation
    history for disambiguation.
    """
    try:
        extractor = get_llm_lite().with_structured_output(TimezoneExtraction, method="function_calling")
        result = await extractor.ainvoke([
            {
                "role": "system",
                "content": (
                    "Determine if the user is asking about the current time or date "
                    "in a specific location. Consider conversation context for "
                    "follow-ups like 'in London?' or 'and Tokyo?'.\n"
                    "If not a timezone query, set is_timezone_query to false."
                ),
            },
            {"role": "user", "content": f"Context: {conv_ctx}\nQuery: {query}"},
        ])
        if not result.is_timezone_query:
            return None, None
        target_dt = source_dt.astimezone(ZoneInfo(result.iana_timezone))
        try:
            target_time = target_dt.strftime("%-I:%M %p, %A %d %b %Y") + f" ({result.location_name})"
        except ValueError:
            target_time = target_dt.strftime("%I:%M %p, %A %d %b %Y") + f" ({result.location_name})"
        return target_time, result.location_name
    except Exception as exc:
        _log.warning("[meta_agent] target time computation failed: %s", exc)
        return None, None


async def _conversational_response(
    query: str,
    response_style: str,
    user_tone: str,
    user_name: str = "",
    conv_ctx: str = "",
    company_code: str = "",
    connection_id=None,
    user_localtime: str = "",
    user_tz: str = "UTC",
) -> str:
    """Direct LLM response for greetings and general conversation — no data context needed."""
    dt = None
    if user_localtime:
        try:
            dt = datetime.fromisoformat(user_localtime)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            if user_tz:
                try:
                    dt = dt.astimezone(ZoneInfo(user_tz))
                except Exception:
                    pass
            try:
                exact_time = dt.strftime("%-I:%M %p, %A %d %b %Y") + f" ({user_tz})"
            except ValueError:
                exact_time = dt.strftime("%I:%M %p, %A %d %b %Y") + f" ({user_tz})"
        except Exception:
            exact_time = user_localtime
            dt = None
    else:
        dt = datetime.now(ZoneInfo("UTC"))
        try:
            exact_time = dt.strftime("%-I:%M %p, %A %d %b %Y") + " (UTC)"
        except ValueError:
            exact_time = dt.strftime("%I:%M %p, %A %d %b %Y") + " (UTC)"

    if dt is not None:
        hour = dt.hour
        if 5 <= hour < 12:
            time_of_day = "morning"
        elif 12 <= hour < 17:
            time_of_day = "afternoon"
        elif 17 <= hour < 21:
            time_of_day = "evening"
        else:
            time_of_day = "night"
    else:
        try:
            temp_dt = datetime.fromisoformat(user_localtime)
            hour = temp_dt.hour
            if 5 <= hour < 12:
                time_of_day = "morning"
            elif 12 <= hour < 17:
                time_of_day = "afternoon"
            elif 17 <= hour < 21:
                time_of_day = "evening"
            else:
                time_of_day = "night"
        except Exception:
            time_of_day = "day"

    target_time_str = None
    if dt is not None and query:
        target_time_str, _ = await _compute_target_location_time(query, dt, user_tz, conv_ctx)

    is_first = not conv_ctx or not conv_ctx.strip()
    inline_result = await fetch_inline_instructions_traced(query, company_code, connection_id)
    inline_rules = inline_result.get("formatted_block") or ""

    prompt_parts = [
        f"User name: {user_name or '(unknown)'}",
        f"CURRENT TIME OF DAY: {time_of_day} [authoritative — use this exact salutation]",
        f"Exact user local time: {exact_time}",
    ]
    if target_time_str:
        prompt_parts.append(f"Target location time: {target_time_str}")
    prompt_parts.extend([
        f"Is first interaction: {is_first}",
        f"User tone preference: {user_tone}",
        "",
        f"Recent conversation context (oldest → newest):\n{conv_ctx or '[none]'}",
        "",
        f"User said: {query}",
    ])
    prompt = "\n".join(prompt_parts) + inline_rules
    try:
        response = await get_llm_lite().ainvoke([
            {"role": "system", "content": GREETING_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ])
        return getattr(response, "content", "") or (
            f"Good {time_of_day}. Should I help you with order counts, comparing periods, "
            "or finding top contributors? You could try:\n"
            "- **How many orders do we have?**\n"
            "- **Show unpaid balance by customer.**"
        )
    except Exception as e:
        _log.warning("[meta_agent] greeting LLM failed: %s", e)
        return (
            f"Good {time_of_day}. Should I help you with order counts, comparing periods, "
            "or finding top contributors? You could try:\n"
            "- **How many orders do we have?**\n"
            "- **Show unpaid balance by customer.**"
        )


async def _simple_llm_response(system: str, user_msg: str, fallback: str) -> str:
    try:
        response = await get_llm_lite().ainvoke([
            {"role": "system", "content": system},
            {"role": "user", "content": user_msg},
        ])
        return (getattr(response, "content", "") or "").strip() or fallback
    except Exception as e:
        _log.warning("[meta_agent] LLM call failed: %s", e)
        return fallback


async def _company_response(query: str, company_code: str, db, user_name: str = "", conv_ctx: str = "", connection_id=None, user_localtime: str = "", user_tz: str = "UTC") -> str:
    """Answer questions about the user's organization using stored profile data.

    Reuses nlsql.agent_core's generate_company_info_response, which needs a db
    session (passed via config). Falls back to a generic conversational reply
    when no db is available.
    """
    inline_result = await fetch_inline_instructions_traced(query, company_code, connection_id)
    _log.info(
        "[meta_agent] branch=company inline_rules=%d skipped=%r",
        inline_result.get("count", 0), inline_result.get("skipped_reason") or "",
    )
    inline_rules = inline_result.get("formatted_block") or ""
    if db is None:
        return await _conversational_response(
            query=query,
            response_style="normal",
            user_tone="professional",
            user_name=user_name,
            conv_ctx=conv_ctx,
            company_code=company_code,
            connection_id=connection_id,
            user_localtime=user_localtime,
            user_tz=user_tz,
        )
    try:
        from nlsql.agent_core.nodes.company_info_responder import generate_company_info_response
        return await generate_company_info_response(db, company_code=company_code, query=query + inline_rules)
    except Exception as e:
        _log.warning("[meta_agent] company info failed: %s", e)
        return "I don't have detailed company information available right now."


async def _meta_explain_from_full_history(
    *,
    user_question: str,
    chat_history: list[dict],
    response_style: str = "normal",
    user_tone: str = "professional",
) -> str:
    if not chat_history:
        return (
            "I don't have any prior conversation history in this session yet. "
            "Ask a data question first, and then I can walk you through how I got it."
        )

    # Build a clean numbered turn list (oldest → newest)
    turn_lines = []
    turn_num = 0
    i = 0
    while i < len(chat_history):
        msg = chat_history[i]
        if msg.get("role") == "user":
            turn_num += 1
            user_text = (msg.get("content") or "").strip()
            assistant_text = ""
            if i + 1 < len(chat_history) and chat_history[i + 1].get("role") == "assistant":
                assistant_text = (chat_history[i + 1].get("content") or "").strip()
                i += 1
            turn_lines.append(f"Turn {turn_num}")
            turn_lines.append(f"User: {user_text}")
            turn_lines.append(f"Assistant: {assistant_text}")
            turn_lines.append("")
        i += 1

    history_block = "\n".join(turn_lines).strip()

    user_prompt = (
        f"Conversation history (oldest → newest):\n\n{history_block}\n\n"
        f"User's current question: {user_question}"
    )

    _log.info(
        "[meta_agent] _meta_explain_from_full_history: turns=%d user_question=%r",
        turn_num, user_question[:80],
    )

    try:
        response = await get_llm_lite().ainvoke([
            {"role": "system", "content": META_EXPLAIN_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ])
        return (getattr(response, "content", "") or "").strip()
    except Exception as exc:
        _log.warning("[meta_agent] _meta_explain_from_full_history LLM failed: %s", exc)
        return "I had trouble generating the explanation. Please try again."


async def meta_agent_node(state: NLSQLState, config: RunnableConfig = None) -> dict:
    query = state.get("query", "")
    chat_history = state.get("chat_history") or []
    user_name = state.get("user_name", "") or ""
    meta_route = state.get("meta_route") or ""
    response_style = state.get("response_style") or "normal"
    user_tone = state.get("user_tone") or "professional"
    company_code = state.get("company_code", "")
    ic = state.get("intent_classification") or {}
    intent = ic.get("intent", "conversational")

    # Build conversation context for prompt awareness
    conv_lines = []
    for t in chat_history:
        role = t.get("role", "?")
        content = t.get("content", "")
        conv_lines.append(f"{role}: {content}")
    conv_ctx = "\n".join(conv_lines)

    user_localtime = state.get("user_localtime", "") or ""
    user_tz = state.get("user_tz", "UTC") or "UTC"

    # db and is_admin are non-serializable/role-sensitive → passed via config, not state.
    configurable = (config.get("configurable") or {}) if isinstance(config, dict) else {}
    db = configurable.get("db")
    is_admin = bool(configurable.get("is_admin", False))
    connection_id = state.get("connection_id")

    await adispatch_custom_event("meta_agent_start", {"meta_route": meta_route, "intent": intent})

    # ── #12/#16: explicit intent branches (arch's 6 classifier intents) ───────
    try:
        if ic.get("is_learning"):
            # Learning: acknowledge the taught rule (no data lookup) + queue for admin review.
            extracted_rule = state.get("extracted_rule", "") or query
            _log.info(
                "[meta_agent] learning capture is_admin=%s extracted_rule=%r learning_type=%r db=%s",
                is_admin, (extracted_rule or "")[:120],
                state.get("learning_type", "none"), db is not None,
            )
            try:
                from nlsql.learning_intent_capture import capture_pending_learning_intent

                await capture_pending_learning_intent(
                    db,
                    company_code=company_code,
                    connection_id=state.get("connection_id"),
                    user_id=state.get("user_id"),
                    original_query=query,
                    extracted_rule=state.get("extracted_rule", ""),
                    learning_type=state.get("learning_type", "none"),
                    session_id=state.get("db_session_id"),
                    is_admin=is_admin,
                )
            except Exception as exc:  # noqa: BLE001
                _log.warning("[meta_agent] learning intent capture failed: %s", exc)
            if is_admin:
                learning_prompt = (
                    f"Original message: {query}\nRule understood: {extracted_rule}\n"
                    "Note: This rule is now live immediately."
                )
                learning_fallback = "Got it — I've noted that rule and it's now active for future queries."
            else:
                learning_prompt = f"Original message: {query}\nRule understood: {extracted_rule}"
                learning_fallback = (
                    "Got it — I've noted that rule and it's pending admin review "
                    "before I apply it to future queries."
                )
            response_text = await _simple_llm_response(
                META_AGENT_LEARNING_CONFIRMATION_SYSTEM_PROMPT,
                learning_prompt,
                learning_fallback,
            )
        elif ic.get("is_platform_query"):
            response_text = await _simple_llm_response(
                get_platform_help_system_prompt(),
                f"User asked: {query}",
                "You can ask natural-language questions about your connected database and I'll generate the SQL, run it, and explain the results.",
            )
        elif ic.get("is_company_query"):
            response_text = await _company_response(
                query=query,
                company_code=company_code,
                db=db,
                user_name=user_name,
                conv_ctx=conv_ctx,
                connection_id=connection_id,
                user_localtime=user_localtime,
                user_tz=user_tz,
            )
        elif (
            meta_route in _CONV_ROUTES
            or intent == "conversational"
            or (meta_route not in _META_ROUTES and intent != "meta")
        ):
            # Pure conversation / greeting.
            response_text = await _conversational_response(
                query=query,
                response_style=response_style,
                user_tone=user_tone,
                user_name=user_name,
                conv_ctx=conv_ctx,
                company_code=company_code,
                connection_id=connection_id,
                user_localtime=user_localtime,
                user_tz=user_tz,
            )
        else:
            # Meta question about a prior turn — needs data context.
            response_text = await _meta_explain_from_full_history(
                user_question=query,
                chat_history=chat_history,
                response_style=response_style,
                user_tone=user_tone,
            )
    except Exception as e:
        _log.error("[meta_agent] failed: %s", e)
        response_text = "I couldn't process that request. Please try rephrasing."

    for chunk in (response_text or "").split(" "):
        if chunk:
            await adispatch_custom_event("token", {"content": chunk + " "})

    await adispatch_custom_event("meta_agent_complete", {})
    result = {
        "final_response": response_text,
        "response_mode": "meta",
        "response_type": "answer",
        "generated_sql": "",
        "query_result": [],
    }
    if ic.get("is_learning") or intent == "learning":
        result["extracted_rule"] = state.get("extracted_rule", "") or query
        result["learning_type"] = state.get("learning_type", "none") or "none"
    return result
