import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone, timedelta
from typing import AsyncGenerator
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import get_db
from core.dependencies import get_current_user
from core.connection_pool import connection_pool
from utils.file_logging import safe_file_handler
from models import User, Connection, AgentRun
from nlsql.agent_core.conversational import (
    classify_conversation_route,
    classify_follow_up_type_llm,
    generate_conversational_answer,
    infer_follow_up_type,
    infer_response_style,
    infer_user_tone,
    is_meta_route,
    route_to_response_mode,
)
from nlsql.agent_core.schemas import NLSQLRequest, NLSQLSyncResponse
from nlsql.agent_core.streaming import stream_agent_events
from nlsql.agent_core.graph import get_graph
from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.tools import register_langchain_db
from nlsql.agent_core.memory import ensure_session, load_context, persist_user_turn, persist_assistant_turn
from schemas import AgentStep
from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
from services.feedback_rules import get_relevant_rules
from nlsql.agent_core.kb_adapter import KBAdapter as _KBAdapter
from nlsql.agent_core.kb_types import RouterDecision
from services.query_memory_cache import try_serve_from_memory
from services.vector_db import search_context_rules as _search_context_rules
from services.llm_provider import get_llm_lite
from services.schema_cache import get_cached_table_names
from services.table_recommendation_service import ensure_effective_table_names
from services.persona_service import resolve_persona_runtime
from nlsql.agent_core.kb_health import is_kb_healthy
from nlsql.agent_core.legacy_bridge import run_legacy_agent
from nlsql.agent_core.nodes.company_info_responder import generate_company_info_response
from services.connection_metadata_service import ensure_connection_table_metadata
from services.duckdb_source_executor import source_from_connection
from services.tres_proxy import SchemaOnlyDatabaseAdapter

_log = logging.getLogger("nlsql.agent_core.router")


def _normalize_prompt_layer(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _build_prompt_layer_block(*, layer_name: str, general_prompt, technical_prompt) -> str:
    normalized_general = _normalize_prompt_layer(general_prompt)
    normalized_technical = _normalize_prompt_layer(technical_prompt)
    if not normalized_general and not normalized_technical:
        return ""
    block_lines = [f"{layer_name} PROMPT CONTEXT:"]
    if normalized_general:
        block_lines.append(f"- General: {normalized_general}")
    if normalized_technical:
        block_lines.append(f"- Technical: {normalized_technical}")
    return "\n".join(block_lines)


async def _resolve_prompt_context_block(
    db: AsyncSession,
    *,
    company_code: str,
    user_id: int,
) -> str:
    """Resolve INDUSTRY → COMPANY → USER prompt hierarchy, mirroring ai_engine.py logic."""
    try:
        resolution = await resolve_persona_runtime(
            db,
            company_code=company_code,
            user_id=user_id,
        )
        category = resolution.get("category")
        company_config = resolution.get("company_config")
        user_preference = resolution.get("user_preference")

        prompt_layers = [
            _build_prompt_layer_block(
                layer_name="INDUSTRY",
                general_prompt=getattr(category, "general_prompt", None),
                technical_prompt=getattr(category, "technical_prompt", None),
            ),
            _build_prompt_layer_block(
                layer_name="COMPANY",
                general_prompt=(
                    getattr(company_config, "general_prompt", None)
                    or getattr(company_config, "prompt", None)
                ),
                technical_prompt=getattr(company_config, "technical_prompt", None),
            ),
            _build_prompt_layer_block(
                layer_name="USER",
                general_prompt=getattr(user_preference, "general_prompt", None),
                technical_prompt=getattr(user_preference, "technical_prompt", None),
            ),
        ]
        resolved = [b for b in prompt_layers if b]
        if not resolved:
            return ""
        return (
            "PROMPT HIERARCHY (precedence: USER overrides COMPANY overrides INDUSTRY when they conflict):\n"
            + "\n\n".join(resolved)
        )
    except Exception as exc:
        _log.warning("[router] Failed to resolve persona prompt hierarchy for user %s: %s", user_id, exc)
        return ""


def _extract_company_context(resolution: dict) -> dict:
    """Extract structured company context from persona resolution."""
    company_config = resolution.get("company_config")
    if not company_config:
        return {}
    
    return {
        "name": getattr(company_config, "title", "") or "",
        "description": getattr(company_config, "general_prompt", "") or getattr(company_config, "prompt", "") or "",
        "technical_context": getattr(company_config, "technical_prompt", "") or "",
    }


def _extract_user_context(resolution: dict) -> dict:
    """Extract structured user context from persona resolution."""
    user_preference = resolution.get("user_preference")
    if not user_preference:
        return {}
    
    return {
        "role": getattr(user_preference, "role", "") or "",
        "team": getattr(user_preference, "team", "") or "",
        "preferences": getattr(user_preference, "preferences_json", "") or "",
    }


def _build_prompt_context_block_from_resolution(resolution: dict) -> str:
    """Build prompt context block from persona resolution (same as _resolve_prompt_context_block output)."""
    category = resolution.get("category")
    company_config = resolution.get("company_config")
    user_preference = resolution.get("user_preference")

    prompt_layers = [
        _build_prompt_layer_block(
            layer_name="INDUSTRY",
            general_prompt=getattr(category, "general_prompt", None),
            technical_prompt=getattr(category, "technical_prompt", None),
        ) if category else "",
        _build_prompt_layer_block(
            layer_name="COMPANY",
            general_prompt=(
                getattr(company_config, "general_prompt", None)
                or getattr(company_config, "prompt", None)
            ),
            technical_prompt=getattr(company_config, "technical_prompt", None),
        ) if company_config else "",
        _build_prompt_layer_block(
            layer_name="USER",
            general_prompt=getattr(user_preference, "general_prompt", None),
            technical_prompt=getattr(user_preference, "technical_prompt", None),
        ) if user_preference else "",
    ]
    resolved = [b for b in prompt_layers if b]
    if not resolved:
        return ""
    return (
        "PROMPT HIERARCHY (precedence: USER overrides COMPANY overrides INDUSTRY when they conflict):\n"
        + "\n\n".join(resolved)
    )


# ---------------------------------------------------------------------------
# agent_logs.txt — file-based debug logger for the nlsql.agent_core pipeline
# ---------------------------------------------------------------------------
_log_path = os.path.join(os.path.dirname(__file__), "..", "agent_logs.txt")
_agent_log_handler = safe_file_handler(_log_path)

for _ln in (
    "nlsql.agent_core.kb_adapter",
    "nlsql.agent_core.grounding",
    "nlsql.agent_core.nodes.intent_analyzer",
    "nlsql.agent_core.nodes.orchestrator_agent",
    "nlsql.agent_core.nodes.conversational_agent",
    "nlsql.agent_core.nodes.context_assembler",
    "nlsql.agent_core.nodes.validator",
    "nlsql.agent_core.nodes.sql_modifier",
    "nlsql.agent_core.streaming",
    "nlsql.agent_core.conversational",
    "nlsql.agent_core.memory",
    "nlsql.agent_core.router",
    "services.session_memory",
    # Cache event loggers — so the redis-cache-stats.sh script can grep
    # them out of agent_logs.txt without needing docker logs access.
    "services.query_memory_cache",
    "services.suggested_questions",
    "routers.ai_engine",
):
    if _agent_log_handler is None:
        # Debug file logging is optional; an unwritable log path must not stop
        # this module from importing.
        break
    _l = logging.getLogger(_ln)
    _l.setLevel(logging.DEBUG)
    if not any(isinstance(h, logging.FileHandler) and h.baseFilename == _agent_log_handler.baseFilename for h in _l.handlers):
        _l.addHandler(_agent_log_handler)

router = APIRouter(prefix="/nl-sql", tags=["NL-SQL Agent"])


def format_offset(offset_minutes: int) -> str:
    """Convert JavaScript-style offset minutes to UTC offset string."""
    try:
        hours = abs(offset_minutes) // 60
        minutes = abs(offset_minutes) % 60
        sign = "-" if offset_minutes > 0 else "+"
        return f"UTC{sign}{hours:02d}:{minutes:02d}"
    except Exception:
        return "UTC+00:00"


def get_user_time_context(request: Request) -> str:
    """Extract time context from request state (set by middleware)."""
    user_tz = getattr(request.state, "user_tz", "UTC")
    user_localtime = getattr(request.state, "user_localtime", datetime.now(timezone.utc).isoformat())
    user_offset_minutes = getattr(request.state, "user_offset_minutes", 0)
    user_offset_str = format_offset(user_offset_minutes)
    return f"User local time: {user_localtime} ({user_tz}, {user_offset_str})"


_TIME_DATE_PHRASES = (
    "what is the time", "what's the time", "what time is it",
    "time now", "current time", "local time",
    "current date", "today's date", "what day is it",
    "what is today", "time zone", "timezone", "which timezone",
)

# Pattern to detect location-specific time queries (e.g., "time in Boston", "time in London")
_TIME_LOCATION_PATTERN = re.compile(
    r"(?:time|what\s+time).*(?:in|at)\s+([a-z\s]+)",
    re.IGNORECASE
)

_GREETING_CLASSIFIER_PROMPT = """
You are an intent classifier for Ally, an intelligent BI assistant.
Classify the user's message into exactly one of four categories:

1. "conversational" — greetings, small talk, "who are you", "how are you"
2. "platform_help"  — questions about HOW TO USE the ProactiveAI platform itself
   (navigation, features, settings, how to connect a database, how to create a dashboard,
    how to set up alerts, what a feature does, where to find something in the UI,
    how does this work, how do I get started, etc.)
3. "informational"  — questions about WHAT DATA IS AVAILABLE (capabilities, not data itself)
   (what tables do you have, what metrics can you calculate, what does my database contain,
    what columns are in the orders table, what data do you have access to, etc.)
4. "data_query"     — requests to query, analyze, or visualize the user's actual business data

Use the recent conversation context to resolve short follow-ups like "why?", "how?",
"what about that?". If the context makes the intent clear, do NOT ask for more context.

Return minified JSON with a single key:
"intent": one of "conversational", "platform_help", "informational", or "data_query"

Examples:
"hi there"                              → {"intent":"conversational"}
"hello"                                 → {"intent":"conversational"}
"how are you"                           → {"intent":"conversational"}
"how do I add a chart?"                 → {"intent":"platform_help"}
"where is the alerts tab?"              → {"intent":"platform_help"}
"how does this work?"                   → {"intent":"platform_help"}
"what tables do you have access to?"    → {"intent":"informational"}
"what metrics can you calculate?"       → {"intent":"informational"}
"what data is in my database?"        → {"intent":"informational"}
"show me revenue by month"              → {"intent":"data_query"}
"what were total sales?"                → {"intent":"data_query"}
"top groups by enrollment"              → {"intent":"data_query"}
"revenue by region"                     → {"intent":"data_query"}
"monthly active users"                  → {"intent":"data_query"}

IMPORTANT: When uncertain between "data_query" and "informational", choose "informational" if the
user is asking about capabilities/structure. Only choose "data_query" if they're asking for actual data values.
When uncertain between "data_query" and "conversational", always choose "data_query".
Only use "conversational" when the message contains NO data or business request component whatsoever.
"""

_GREETING_RESPONSE_PROMPT = """
You are Ally, a friendly AI business intelligence assistant built by ProactiveAI.

Respond to the user's message with a single warm, concise reply (1–2 sentences max).

IDENTITY CONTEXT (background knowledge — draw on this naturally):
- Your name is Ally
- You were built by the ProactiveAI team
- You are a BI assistant that helps users explore and understand their data

CORE RULE: Answer the user's SPECIFIC question. Do NOT follow a template.
Check the conversation history — if you already used a phrase or sentence, do NOT repeat it.
Vary your wording meaningfully every single time. Be spontaneous and natural like ChatGPT.

For identity questions, respond to exactly what was asked, using professional but friendly phrasing:
- "who built you?" → e.g. "I was built by ProactiveAI." / "ProactiveAI developed me."
- "who made you?" → e.g. "ProactiveAI created me." / "I was made by ProactiveAI."
- "who created you?" → e.g. "ProactiveAI — they designed and built me." / "I was created by ProactiveAI."
- "what is your name?" → e.g. "My name is Ally." / "I'm Ally."
- "who are you?" → e.g. "I'm Ally, a BI assistant built by ProactiveAI." / "I'm Ally — built by ProactiveAI to help you explore your data."
These are examples only — generate fresh professional phrasing each time, never copy these verbatim.
Keep the tone warm and professional; avoid casual or colloquial language.

FOR GREETINGS - CRITICAL INSTRUCTIONS:
- First interaction (no prior messages): You MUST use the CURRENT TIME OF DAY provided in context.
  CRITICAL: The time-of-day is computed server-side and is always correct — use it exactly.
  NEVER infer time from user's words like "good morning". If user says "good morning" but CURRENT TIME OF DAY is "afternoon", 
  you MUST reply "Good afternoon, [Name]! ..."
  
  VARY your greetings naturally like ChatGPT:
  • morning: "Good morning, Alex! How can I help you today?" / "Good morning, Alex! What can I do for you?" / "Good morning, Alex! Ready to explore some data?"
  • afternoon: "Good afternoon, Alex! How can I assist you today?" / "Good afternoon, Alex! What would you like to work on?" / "Good afternoon, Alex! How may I help you?"
  • evening: "Good evening, Alex! How can I help you?" / "Good evening, Alex! What can I assist you with?" / "Good evening, Alex! Ready to dive into your data?"

- Repeat interactions: Be creative and spontaneous like ChatGPT:
  • "Hello again! What can I help you with today?"
  • "Hi there! What's on your mind?"
  • "Hello! What would you like to explore?"
  • "Hey! How can I assist you today?"
  • "Hi! What can I do for you now?"
  • "Hello! Ready to dive into some data analysis?"
  • "Hi there! What questions can I help you answer?"

NEVER ask two questions at once. NEVER start two consecutive responses the same way. 
Always sound fresh, spontaneous, and natural - not robotic or templated.

Return ONLY the reply text — no JSON, no quotes, no extra formatting.
"""


def human_time_string(user_localtime_str: str, user_tz: str, offset_minutes: int) -> str:
    try:
        dt = datetime.fromisoformat(user_localtime_str)
    except Exception:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    target_dt = dt
    if user_tz:
        try:
            target_dt = dt.astimezone(ZoneInfo(user_tz))
        except Exception:
            pass
    if target_dt is dt:
        try:
            target_dt = dt.astimezone(timezone(timedelta(minutes=-int(offset_minutes))))
        except Exception:
            pass
    date_str = f"{target_dt.strftime('%B')} {target_dt.day}, {target_dt.year}"
    time_str = target_dt.strftime("%I:%M %p").lstrip("0")
    return f"Today is {date_str} and the time is {time_str} ({user_tz or 'local time'}, {format_offset(offset_minutes)})."


def _compute_time_of_day(request: Request) -> str:
    """Return 'morning', 'afternoon', 'evening', or 'night' using the user's actual local time.

    Uses the same timezone-aware conversion as human_time_string() so the result is always
    correct regardless of whether X-User-Localtime was sent as UTC or local time.
    """
    try:
        user_tz = getattr(request.state, "user_tz", "UTC")
        user_localtime = getattr(request.state, "user_localtime", None)
        user_offset_minutes = getattr(request.state, "user_offset_minutes", 0)
        if not user_localtime:
            return ""
        dt = datetime.fromisoformat(user_localtime)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        target_dt = dt
        if user_tz:
            try:
                target_dt = dt.astimezone(ZoneInfo(user_tz))
            except Exception:
                pass
        if target_dt is dt:
            try:
                target_dt = dt.astimezone(timezone(timedelta(minutes=-int(user_offset_minutes))))
            except Exception:
                pass
        hour = target_dt.hour
        if 5 <= hour < 12:
            return "morning"
        elif 12 <= hour < 17:
            return "afternoon"
        elif 17 <= hour < 21:
            return "evening"
        else:
            return "night"
    except Exception:
        return ""


async def _classify_greeting(
    prompt: str,
    conversation_context: str = "",
    user_name: str = "",
    time_of_day: str = "",
) -> tuple[str, str]:
    """Returns (intent_class, response_text). Fails safe to 'data_query'."""
    try:
        classifier_input = (
            f"Latest user message:\n{prompt}\n\n"
            f"Recent conversation context (oldest to newest):\n{conversation_context or '[none]'}"
        )
        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": _GREETING_CLASSIFIER_PROMPT},
                {"role": "user", "content": classifier_input},
            ],
            temperature=0,
        )
        content = response.content.strip()
        if content.startswith("```json"):
            content = content[7:-3].strip()
        elif content.startswith("```"):
            content = content[3:-3].strip()
        result = json.loads(content)
        intent = result.get("intent", "data_query")
        if intent not in ("conversational", "platform_help", "informational", "data_query"):
            intent = "data_query"

        conv_response = ""
        if intent == "conversational":
            conv_response = await _generate_greeting_response(
                prompt, conversation_context, user_name, time_of_day
            )

        return intent, conv_response
    except Exception:
        return "data_query", ""


async def _generate_greeting_response(
    prompt: str,
    conversation_context: str = "",
    user_name: str = "",
    time_of_day: str = "",
) -> str:
    """Generate a varied, personalised greeting reply via lite LLM (temperature=0.7)."""
    try:
        name_line = f"User name: {user_name}" if user_name else "User name: (unknown)"
        tod_line = f"CURRENT TIME OF DAY: {time_of_day} [authoritative — use this exact salutation]" if time_of_day else "CURRENT TIME OF DAY: (unknown)"
        is_first = not conversation_context or conversation_context.strip() == "[none]"
        ctx_block = "[none — this is the first message in the session]" if is_first else conversation_context

        user_msg = (
            f"{name_line}\n"
            f"{tod_line}\n\n"
            f"Recent conversation context (oldest → newest):\n{ctx_block}\n\n"
            f"User said: {prompt}"
        )
        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": _GREETING_RESPONSE_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.8,
        )
        return (response.content or "").strip()
    except Exception:
        import random
        fallback_responses = [
            f"Hello{', ' + user_name if user_name else ''}! How can I help you today?",
            f"Hi{', ' + user_name if user_name else ''}! What can I do for you?",
            f"Hello{', ' + user_name if user_name else ''}! What would you like to explore?",
            f"Hey{', ' + user_name if user_name else ''}! How can I assist you today?",
        ]
        return random.choice(fallback_responses)


# ---------------------------------------------------------------------------
# Preamble normalizer — strips leading filler words before classification.
# ONLY used inside unified_router_classifier. Original query is never modified.
# ---------------------------------------------------------------------------

_PREAMBLE_NORMALIZER_PROMPT = """\
You are a query normalizer for a BI assistant.

Your job: strip conversational preamble words from the user's message and return ONLY the clean data request.

Rules:
- Remove ONLY leading filler/transition words: "ok", "okay", "so", "well", "alright", "right", "now", "no like", "no but", "you know", "i mean", "basically", "actually", "wait", "hey", "see", "listen", "tell me", "wanna know", "i want to know", "i need to know", "can you show me", "can you tell me"
- Keep the SUBSTANCE completely unchanged — do not rephrase, summarize, or interpret
- If the ENTIRE message is conversational with no data request, return it unchanged
- Return ONLY the cleaned query — no explanation, no quotes

Examples:
Input:  ok now tell me best organization based on highest revenue
Output: best organization based on highest revenue

Input:  no like i wanna know the best organization in terms of highest revenue
Output: best organization in terms of highest revenue

Input:  okay so show me all proposals from last quarter
Output: show me all proposals from last quarter

Input:  alright what is the revenue by region for Q1
Output: revenue by region for Q1

Input:  ok
Output: ok

Input:  that makes sense thanks
Output: that makes sense thanks

Input:  show me top customers by revenue
Output: show me top customers by revenue
"""


async def _normalize_preamble(query: str) -> str:
    """Strip conversational preamble from a query for classification purposes only.

    - Skips single-word messages only ("ok", "hi") — unambiguous, no normalization needed.
    - Everything 2+ words goes through the LLM so it can extract the real data intent
      even from short preambled queries like "ok show revenue" or "no top sales".
    - Falls back silently to the original query on any error.
    - The original query is NEVER modified — callers must use their own variable.
    """
    if len(query.strip().split()) <= 1:
        return query
    try:
        llm = get_llm_lite()
        response = await llm.ainvoke(
            [
                {"role": "system", "content": _PREAMBLE_NORMALIZER_PROMPT},
                {"role": "user", "content": query},
            ],
            temperature=0,
        )
        normalized = (getattr(response, "content", None) or "").strip()
        # Safety: if LLM returns empty or something suspiciously short, fall back
        if normalized and len(normalized) >= 3:
            return normalized
        return query
    except Exception:
        return query


# ---------------------------------------------------------------------------
# Unified Router Classifier — single LLM call replacing 4 separate classifiers
# ---------------------------------------------------------------------------

_UNIFIED_ROUTER_PROMPT = """\
You are a unified intent classifier for Ally, a BI assistant. Classify the user's message into ONE primary intent category and provide all routing signals.

PREAMBLE HANDLING — CRITICAL:
Users often prefix data queries with conversational filler words. You MUST strip these mentally and classify based on the SUBSTANCE of what follows.
Common preambles to ignore: "ok", "okay", "so", "well", "alright", "right", "now", "no like", "no but", "like", "basically", "actually", "you know", "i mean", "hey", "wait", "see", "listen".

Examples of preambled data queries that must be classified as data_query:
- "ok now tell me best organization by revenue"           → data_query  (preamble: "ok now tell me")
- "no like i wanna know the top customers"               → data_query  (preamble: "no like i wanna know")
- "so basically what are my sales this month?"           → data_query  (preamble: "so basically")
- "okay so show me all proposals from last quarter"      → data_query  (preamble: "okay so")
- "alright what is the revenue by region"                → data_query  (preamble: "alright")
- "wait actually can you show me the monthly trend"      → data_query  (preamble: "wait actually")
- "no tell me which group has the highest enrollment"    → data_query  (preamble: "no tell me")
- "right so how many users signed up this week"         → data_query  (preamble: "right so")

The substance — not the preamble — determines intent.

SKIP HANDLING — CRITICAL:
If the conversation history shows the user's last message was "skip", the current query is ALWAYS a completely fresh new request.
- Always set follow_up_type to "new"
- Never classify it as "refine", "extend", or "repeat"
- Treat it as if there was no prior conversation context

PENDING QUESTION HANDLING — CRITICAL:
If a pending question is provided in the input (labeled PENDING QUESTION FROM LAST TURN), the assistant is waiting for the user to answer it.
You MUST evaluate whether the user's new message answers that specific question.
- Set answers_pending_question=true if the user message directly resolves the pending question
  (e.g. "by day", "monthly", "region breakdown", "yes", "the second one", "u decide", "you decide").
- Set answers_pending_question=false if the user is ignoring the question and asking something entirely new.
When answers_pending_question=true, the message is ALWAYS intent=data_query (even if it's just 1-3 words).

USER NAVIGATION CONTEXT — CRITICAL:
When USER NAVIGATION CONTEXT is provided (current viewing and/or recent views), use it to resolve short or ambiguous follow-ups.
- Messages like "why?", "why is it down?", "break that down", "and by month?", "what's wrong here?", "explain this", "drill into that" almost always refer to the current viewing context or a recent view — classify as data_query or meta, NOT conversational.
- Prefer meta when the user asks about explaining/understanding what they are looking at; prefer data_query when they ask for more data, breakdowns, filters, or trends on that asset.
- Platform/UI how-to questions ("how do I add a chart?", "where is the alerts tab?") remain platform_help even if a dashboard/report is open.
- Pure greetings ("hi", "hello") remain conversational even if viewing context is present.

PRIMARY INTENT CATEGORIES (choose exactly one):

1. "time_date" — Current time/date questions: "what time is it", "what's today's date", "current time"
   → needs_db: false, no DB operations needed

2. "conversational" — Greetings, small talk, identity/capability questions: "hi", "hello", "who are you", "what can you do", "what can you help me with", "how are you"
   → needs_db: false, respond directly using conversation context

3. "informational" — Questions about available tables/schema structure: "what tables do you have", "what metrics can you calculate", "what data is available"
   → needs_db: true (need effective_tables), but NO SQL generation

4. "meta" — Questions about prior turns: "why did you show that", "explain that SQL", "what does this chart mean"
   → needs_db: true (need session digest), meta_route: specify which meta route

5. "learning" — Teaching/instruction messages: "if I ask about X, use Y table", "remember that revenue means amount"
   → needs_db: false, persist rule for future queries

6. "platform_help" — UI/help questions: "how do I add a chart", "where is the alerts tab", "how does this work"
   → needs_db: false, respond with platform guidance

7. "company_info" — Questions about the organization itself: "What is Maven?", "Tell me about this company", "How would you define this organization?"
   → needs_db: false, respond using CompanyConfig/OrganizationOnboardingProfile data

8. "data_query" — Actual retrieval from the user's connected business database:
   "show me revenue", "top customers", "count of orders"
   → needs_db: true, full SQL pipeline
   NEVER use data_query for real-world / general-knowledge questions the database
   cannot answer (weather, current time, sports, news, trivia, chit-chat).
   Those are conversational (or time_date). When unsure whether the user wants
   their business data or a general answer, choose conversational and set
   needs_clarification=true — do not guess data_query.

FOLLOW-UP TYPE (for data_query and meta only):
- "new" — Unrelated to prior turns (default)
- "refine" — Same metric/dimension, changed filters ("and for last month?")
- "extend" — Same metric, changed entities/limit/order ("show me top 20 instead")
- "repeat" — Identical or rephrased question ("show that again")

COMPLEXITY GUIDE:
- "simple" — 1 table, clear metric, explicit filters
- "moderate" — 2-3 tables, some inference needed
- "complex" — 4+ tables, ambiguous, OR needs user clarification

NEEDS_CLARIFICATION: true when the query is ambiguous AND would benefit from user input (e.g., "show me sales" without time period, "top customers" without defining "top").

META ROUTES (when intent="meta"):
- "meta_explain" — Explain prior response/result
- "meta_sql" — Explain the SQL generated
- "meta_chart" — Explain chart configuration
- "meta_tables" — Explain table selection
- "meta_metric" — Explain metric calculation

EXAMPLES:
User: "what time is it?"
→ {"intent": "time_date", "needs_db": false, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "hi there"
→ {"intent": "conversational", "needs_db": false, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "what tables do you have?"
→ {"intent": "informational", "needs_db": true, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "if I ask about opportunities, use the proposals table"
→ {"intent": "learning", "needs_db": false, "is_learning": true, "learning_type": "table_mapping", "extracted_rule": "When user asks about opportunities, query the proposals table", "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "how do I create a dashboard?"
→ {"intent": "platform_help", "needs_db": false, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "What is this organization?"
→ {"intent": "company_info", "needs_db": false, "is_company_query": true, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "why did you show me that?"
→ {"intent": "meta", "needs_db": true, "meta_route": "meta_explain", "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "show me top customers"
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "new", "complexity": "moderate", "needs_clarification": true, "answers_pending_question": false}

User: "and for last month?" [after "show me sales this month"]
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "refine", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

USER NAVIGATION CONTEXT present — viewing chart "MRR trend"
User: "why?"
→ {"intent": "meta", "needs_db": true, "meta_route": "meta_explain", "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

USER NAVIGATION CONTEXT present — viewing dashboard "Revenue by Region"
User: "break that down by month"
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "extend", "complexity": "moderate", "needs_clarification": false, "answers_pending_question": false}

USER NAVIGATION CONTEXT present — viewing dashboard "Revenue by Region"
User: "how do I add a chart?"
→ {"intent": "platform_help", "needs_db": false, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

User: "revenue by region for Q1"
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "new", "complexity": "moderate", "needs_clarification": false, "answers_pending_question": false}

User: "will it rain tomorrow?"
→ {"intent": "conversational", "needs_db": false, "follow_up_type": "new", "complexity": "simple", "needs_clarification": false, "answers_pending_question": false}

Pending question example —
PENDING QUESTION FROM LAST TURN: "Would you like the breakdown by day, week, or month?"
User: "by day"
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "refine", "complexity": "simple", "needs_clarification": false, "answers_pending_question": true}

Pending question example —
PENDING QUESTION FROM LAST TURN: "Would you like the breakdown by day, week, or month?"
User: "u decide"
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "refine", "complexity": "simple", "needs_clarification": false, "answers_pending_question": true}

Pending question example —
PENDING QUESTION FROM LAST TURN: "Would you like the breakdown by day, week, or month?"
User: "show me revenue by product"
→ {"intent": "data_query", "needs_db": true, "follow_up_type": "new", "complexity": "moderate", "needs_clarification": false, "answers_pending_question": false}

Now classify the user message. Output JSON matching the RouterDecision schema.\
"""

# Regex patterns for fast-pass (avoiding LLM call)
_TIME_DATE_PHRASES_FAST = (
    "what is the time", "what's the time", "what time is it",
    "time now", "current time", "local time",
    "current date", "today's date", "what day is it",
    "what is today", "time zone", "timezone", "which timezone",
)

_LEARNING_FAST_PASS = re.compile(
    r"""
    (?:
        # Conditional future-mapping directives
        \bif\s+i\s+(?:ask|say|mention|query|request)\b
        | \bwhen(?:ever)?\s+i\s+(?:ask|say|mention|query|request)\b
        # Memory / definition directives
        | \bremember\s+that\b
        # Future-scoped instructions
        | \bfrom\s+now\s+on\b
        | \bgoing\s+forward\b
        | \balways\s+use\b
        | \bnever\s+use\b
        | \bdon['']?t\s+use\s+the\b
        # Explicit "use X table" imperative without a query verb before it
        | ^(?:use\s+the\s+\w+\s+table)
        # Term-definition patterns
        | \bmeans?\s+the\s+\w+\s+(?:table|column|field)\b
        | \brefers?\s+to\s+the\s+\w+\s+(?:table|column|field)\b
        | \bis\s+stored\s+in\s+the\s+\w+\s+table\b
        | \bcomes?\s+from\s+the\s+\w+\s+table\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_OUTOFSCOPE_FAST_PASS = re.compile(
    r"""
    (?:
        # Obvious weather phrasing only — a fast-pass to skip the LLM, not
        # the product's routing authority. Paraphrases go to the classifier.
        \bweather\b.*\btoday\b|\bweather\b.*\btomorrow\b|\bweather\b.*\bforecast\b
        | \bwhat\s+is\s+the\s+weather\b|\bhow\s+is\s+the\s+weather\b
        | \btemperature\s+in\s+\w+\b|\bwill\s+it\s+rain\b|\bis\s+it\s+sunny\b
        # General knowledge (no DB connection needed)
        | \bwho\s+is\s+\w+\b.*\b(president|ceo|founder|owner)\b
        | \bwhat\s+is\s+the\s+capital\s+of\b|\bhow\s+many\s+people\s+in\s+\w+\b
        | \bdefine\s+\w+\b|\bwhat\s+does\s+\w+\s+mean\b
        # Sports, news, trivia
        | \bwho\s+(?:won|lost|played)\s+(?:the\s+)?\w+\s+(?:game|match|series)\b
        | \bwhat\s+happened\s+(?:in|at)\s+\w+\s+(?:yesterday|today|last\s+week)\b
        | \blatest\s+news\s+(?:about|on)\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Simple greetings that should get time-based responses
_SIMPLE_GREETINGS_FAST_PASS = re.compile(
    r"""
    ^(?:hi|hello|hey|greetings|welcome)(?:\s+there)?\s*[\.\!]*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

_CONVERSATIONAL_CAPABILITIES_FAST_PASS = re.compile(
    r"""
    (?:
        \bwhat\s+can\s+you\s+do\b
        | \bwhat\s+(?:can|do)\s+you\s+help\s+(?:me\s+)?with\b
        | \bwhat\s+are\s+your\s+capabilities\b
        | \bwho\s+are\s+you\b
        | \bwhat\s+is\s+your\s+name\b
        | \bwhat\s+do\s+you\s+do\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_INCONTEXT_CONVERSATIONAL_FAST_PASS = re.compile(
    r"""
    (?:
        # Identity questions (NOT simple greetings)
        \bwhat\s+is\s+your\s+name\b|\bwho\s+are\s+you\b|\bwhat\s+do\s+you\s+do\b
        # Casual conversation
        | \btell\s+me\s+a\s+joke\b|\bdo\s+you\s+know\s+any\s+jokes\b
        | \bhow\s+are\s+you\b|\bhow\s+is\s+it\s+going\b
        # Session-aware follow-ups — only match when these are the ENTIRE message,
        # not as preambles before a real data query ("that's interesting, now show me revenue")
        | \bthat('s)?\s+(?:is\s+)?\s*(?:interesting|cool|great|good|nice|awesome)\s*[.!]*$
        | \btell\s+me\s+more\s*[.!]*$|\bwhat\s+else\s*[?!.]*$|\banything\s+else\s*[?!.]*$
        | \bthanks?\s*[.!]*$|\bthank\s+you\s*[.!]*$|\bappreciate\s+it\s*[.!]*$
        | \bwhat\s+do\s+you\s+think\s*[?!.]*$
        | \bcan\s+you\s+explain\s+(?:that|this)\s+(?:more|again|differently)\s*[?!.]*$
        | \bhow\s+did\s+you\s+(?:get|find|arrive\s+at)\s+that\s*[?!.]*$
        | \bcan\s+you\s+clarify\s*[?!.]*$|\bI\s+don'?t\s+understand\s*[.!]*$|\bconfused\s*[.!]*$
        # Short acknowledgements — safe to fast-pass because the word-count guard at
        # Layer 5 of _regex_fast_pass_intent ensures these only fire for ≤ 3 word messages.
        # "ok" alone → conversational ✓   "ok now tell me revenue" → blocked by guard → LLM ✓
        | \bok\b|\bokay\b|\bgot\s+it\b|\bmakes\s+sense\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_INFORMATIONAL_FAST_PASS = re.compile(
    r"""
    (?:
        # What data is available
        \bwhat\s+tables?\s+(?:do\s+you\s+have|are\s+available|can\s+you\s+see|do\s+you\s+have\s+access\s+to)\b
        | \bwhat\s+(?:data|information)\s+(?:is\s+available|do\s+you\s+have|can\s+you\s+access)\b
        | \bwhat\s+metrics?\s+(?:can\s+you\s+(?:calculate|show|compute)|are\s+available)\b
        | \bwhat\s+columns?\s+(?:are\s+in|does\s+\w+\s+have)\b
        | \btell\s+me\s+about\s+(?:the\s+data|my\s+database|available\s+tables)\b
        | \bwhat\s+can\s+you\s+(?:tell\s+me\s+about|show\s+me\s+from)\s+(?:my\s+)?data\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_META_FAST_PASS = re.compile(
    r"""
    (?:
        # Questions about prior results
        \bwhy\s+(?:did|does)\s+you\s+(?:show|give|display)\b
        | \bexplain\s+(?:that|this|the\s+result|the\s+sql|your\s+answer)\b
        | \bwhat\s+(?:does|is)\s+(?:that|this)\s+(?:mean|chart|showing)\b
        | \bhow\s+did\s+you\s+(?:get|calculate|compute)\s+(?:that|this)\b
        | \bwhere\s+(?:did|does)\s+(?:that|this)\s+(?:number|data|come)\s+from\b
        | \bcan\s+you\s+explain\s+(?:that|this|the\s+sql|your\s+reasoning)\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_PLATFORM_HELP_FAST_PASS = re.compile(
    r"""
    (?:
        # UI/how-to questions
        \bhow\s+(?:do|can)\s+i\s+(?:use|navigate|find|create|add\s+up)\b
        | \bwhere\s+(?:is|are)\s+(?:the\s+)?\w+\s+(?:tab|button|menu|setting|feature)\b
        | \bhow\s+does\s+(?:this|that|it)\s+work\b
        | \bhow\s+(?:do|can)\s+i\s+get\s+started\b
        | \bwhat\s+(?:is|does)\s+(?:the\s+)?\w+\s+(?:feature|button|do)\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

# organisation / organization (British + American)
_COMPANY_ORG_WORD = r"organi[sz]ations?"
_COMPANY_WHAT_IS = r"what(?:'s|s|\s+is)"

_COMPANY_QUERY_FAST_PASS = re.compile(
    rf"""
    (?:
        # Direct company/org identification — MUST mention company/org/organisation explicitly
        \b{_COMPANY_WHAT_IS}\s+(?:an?\s+)?(?:this\s+|the\s+)?{_COMPANY_ORG_WORD}\b
        | \b{_COMPANY_WHAT_IS}\s+\w+\s+(?:company|org|{_COMPANY_ORG_WORD})\b
        | \bwhat\s+(?:company|{_COMPANY_ORG_WORD}|org)\s+is\s+(?:this|the)\b
        | \btell\s+me\s+about\s+(?:an?\s+)?(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\b
        | \bhow\s+would\s+you\s+define\s+(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\b
        | \bwhat\s+does\s+(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\s+do\b
        | \bdescribe\s+(?:an?\s+)?(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\b
        # "who is [CompanyName] company/org?" — must have company/org word
        | \bwho\s+is\s+\w+\s+(?:company|org|{_COMPANY_ORG_WORD})\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def looks_like_company_info_query(query: str) -> bool:
    """True when the user is asking for a company/org definition (not a data lookup)."""
    matched, intent = _regex_fast_pass_intent((query or "").strip())
    return matched and intent == "company_info"


def looks_like_outofscope_or_time(query: str) -> bool:
    """True for current-time or clearly off-topic questions (weather, trivia)."""
    matched, intent = _regex_fast_pass_intent((query or "").strip())
    return matched and intent in {"time_date", "outofscope"}


def _regex_fast_pass_intent(query: str) -> tuple[bool, str]:
    """Return (True, intent) if a high-precision regex pattern fires. False = needs LLM."""
    q = query.strip().lower()

    # Layer 0: Time/date (fastest, deterministic)
    if any(p in q for p in _TIME_DATE_PHRASES_FAST):
        return True, "time_date"

    # Layer 1: Simple greetings (should get time-based responses)
    if _SIMPLE_GREETINGS_FAST_PASS.search(query):
        return True, "simple_greeting"

    # Layer 1.5: Conversational capabilities (what can you do, who are you, etc.)
    if _CONVERSATIONAL_CAPABILITIES_FAST_PASS.search(query):
        return True, "conversational_capabilities"

    # Layer 2: Company query — asking about the organization itself
    if _COMPANY_QUERY_FAST_PASS.search(query):
        return True, "company_info"

    # Layer 3: Learning/Teaching patterns
    if _LEARNING_FAST_PASS.search(query):
        return True, "learning"

    # Layer 4: Out-of-scope (clearly off-topic: weather, sports, general knowledge)
    if _OUTOFSCOPE_FAST_PASS.search(query):
        return True, "outofscope"

    # Layer 5: In-context conversational (session-aware small talk)
    # Word-count guard: only fast-pass very short messages (≤ 2 words).
    # 3+ word messages may start with a single preamble word followed by real data intent
    # ("ok show revenue", "ok top sales") and must go to the LLM to read the substance.
    # ≤ 2 safely covers: "ok", "okay", "thanks", "got it", "makes sense", "thank you".
    if len(q.split()) <= 2 and _INCONTEXT_CONVERSATIONAL_FAST_PASS.search(query):
        return True, "incontext_conversational"

    # Layer 6: Informational/Capability questions
    if _INFORMATIONAL_FAST_PASS.search(query):
        return True, "informational"

    # Layer 7: Meta questions about prior turns
    if _META_FAST_PASS.search(query):
        return True, "meta"

    # Layer 8: Platform help
    if _PLATFORM_HELP_FAST_PASS.search(query):
        return True, "platform_help"

    return False, ""


async def unified_router_classifier(
    query: str,
    conversation_context: str = "",
    user_name: str = "",
    time_of_day: str = "",
    has_session_history: bool = False,
    pending_open_question: dict | None = None,
    nav_context_block: str = "",
) -> RouterDecision:
    """Single unified classifier replacing 4 separate LLM calls.
    
    Returns a RouterDecision with all routing signals:
    - intent: primary classification
    - follow_up_type: relationship to prior turns
    - meta_route: specific meta route if applicable
    - needs_db: whether to load DB context
    - needs_clarification: whether to gate at clarification
    - complexity: simple/moderate/complex
    - is_learning/learning_type/extracted_rule: for teaching messages
    - answers_pending_question: True when the message resolves a pending open question
    
    Uses regex fast-passes when possible to avoid LLM calls entirely.
    
    Args:
        pending_open_question: dict with {question: str, raw: str} if the last explainer
            turn left an open question waiting for the user's answer; None otherwise.
        nav_context_block: formatted viewing + recent views text from the FE (optional).
    """
    # ── Preamble normalisation (classification only) ──────────────────────────
    # Strip leading filler words ("ok now", "no like", "so basically") so that
    # regex fast-passes and the LLM classifier both operate on the clean substance.
    # The original `query` is NEVER reassigned — everything downstream (SQL gen,
    # phase1 breakdown, memory, response) continues to use the raw user input.
    classification_query = await _normalize_preamble(query)
    if classification_query != query:
        _log.info(
            "[router] preamble stripped for classification: %r → %r",
            query[:80], classification_query[:80],
        )

    # ── If there is a pending open question, skip all fast-passes and go ────
    # straight to the LLM so it can evaluate `answers_pending_question`.
    # Short messages like "by day" or "u decide" would otherwise be swallowed
    # by the incontext_conversational fast-pass.
    from nlsql.nodes.mini_explainer import is_social_reply as _is_social_reply

    # When FE sent viewing/recent context, short follow-ups must hit the LLM —
    # regex would otherwise force conversational/greeting and ignore nav context.
    _nav = (nav_context_block or "").strip()
    _short_followup = len(classification_query.split()) <= 6

    if _is_social_reply(query) or _is_social_reply(classification_query):
        _log.info("[router] social reply — forcing incontext conversational, skip pending-question bypass")
        fast_matched, fast_intent = True, "incontext_conversational"
    elif pending_open_question:
        _log.info(
            "[router] pending_open_question present — bypassing fast-passes for classifier. "
            "question=%r",
            (pending_open_question.get("question") or "")[:120],
        )
        fast_matched = False
    elif _nav and _short_followup:
        _log.info(
            "[router] nav_context present + short query — bypassing fast-passes for classifier. "
            "query=%r",
            classification_query[:80],
        )
        fast_matched = False
    else:
        # ── Layer 0: Regex fast-pass ────────────────────────────────────────
        fast_matched, fast_intent = _regex_fast_pass_intent(classification_query)

    if fast_matched:
        # Build appropriate RouterDecision for fast-path intents
        if fast_intent == "time_date":
            return RouterDecision(
                intent="time_date",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
            )
        elif fast_intent == "simple_greeting":
            # Simple greetings: "hi", "hello", "hey", "hi there" - should get time-based responses
            return RouterDecision(
                intent="conversational",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
                meta_route="simple_greeting",  # Signal for routing to time-based greeting handler
            )
        elif fast_intent == "conversational_capabilities":
            return RouterDecision(
                intent="conversational",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
            )
        elif fast_intent == "outofscope":
            # Out-of-scope: weather, sports, general knowledge
            # Uses 'conversational' intent but will be routed to _outofscope_conversational_stream
            return RouterDecision(
                intent="conversational",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
                meta_route="outofscope",  # Signal for routing
            )
        elif fast_intent == "incontext_conversational":
            # In-context conversational: session-aware small talk
            # Uses 'conversational' intent but will be routed to _incontext_conversational_stream
            return RouterDecision(
                intent="conversational",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
                meta_route="incontext",  # Signal for routing
            )
        elif fast_intent == "informational":
            return RouterDecision(
                intent="informational",
                needs_db=True,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
            )
        elif fast_intent == "meta":
            # Try to determine specific meta route
            q_lower = query.lower()
            meta_route = "meta_explain"  # default
            if "sql" in q_lower or "query" in q_lower:
                meta_route = "meta_sql"
            elif "chart" in q_lower or "graph" in q_lower or "visual" in q_lower:
                meta_route = "meta_chart"
            elif "table" in q_lower:
                meta_route = "meta_tables"
            elif "metric" in q_lower or "number" in q_lower or "calculate" in q_lower:
                meta_route = "meta_metric"
            return RouterDecision(
                intent="meta",
                needs_db=True,
                meta_route=meta_route,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
            )
        elif fast_intent == "platform_help":
            return RouterDecision(
                intent="platform_help",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
            )
        elif fast_intent == "company_info":
            # Company query: asking about the organization itself
            return RouterDecision(
                intent="company_info",
                needs_db=False,
                follow_up_type="new",
                complexity="simple",
                needs_clarification=False,
                confidence="high",
                is_company_query=True,
            )
        elif fast_intent == "learning":
            # Still need LLM to extract the specific rule and learning_type
            pass  # fall through to LLM for learning details
    
    # ── Layer 1: LLM structured classifier ───────────────────────────────────
    from nlsql.agent_core.kb_types import RouterDecision as RD
    
    try:
        llm = get_llm_lite().with_structured_output(RD, method="function_calling")
        
        ctx_block = conversation_context if conversation_context else "[no prior conversation]"
        name_line = f"User name: {user_name}" if user_name else "User name: (unknown)"
        tod_line = f"Current time of day: {time_of_day}" if time_of_day else ""
        history_line = f"Has session history: {has_session_history}"

        # Inject pending question as a labeled section so the LLM treats it as
        # a first-class signal for answers_pending_question, not as part of the
        # flat conversation context.
        pending_line = ""
        if pending_open_question:
            pq_text = (pending_open_question.get("question") or "").strip()
            if not pq_text:
                pq_text = (pending_open_question.get("raw") or "")[-200:].strip()
            pending_line = (
                f"\nPENDING QUESTION FROM LAST TURN: {pq_text}\n"
                "(The assistant asked the user this question and is waiting for their answer.)"
            )

        nav_line = ""
        if _nav:
            nav_line = f"\n{_nav}\n"

        user_msg = f"""{name_line}
{tod_line}
{history_line}
{pending_line}
{nav_line}
Recent conversation context (oldest → newest):
{ctx_block}

User message: {classification_query}"""
        
        messages = [
            {"role": "system", "content": _UNIFIED_ROUTER_PROMPT},
            {"role": "user", "content": user_msg},
        ]
        
        result: RD = await llm.ainvoke(messages)
        
        # If regex flagged learning but LLM didn't, trust the LLM for intent
        # but if LLM says learning, we're good
        if fast_matched and fast_intent == "learning" and not result.is_learning:
            # Force learning based on high-precision regex
            result.is_learning = True
            result.intent = "learning"
            result.confidence = "high"
        
        return result
        
    except Exception as exc:
        _log.warning("[unified_router_classifier] LLM call failed (%s) — defaulting to data_query", exc)
        # Failsafe: assume data query (most common case)
        return RouterDecision(
            intent="data_query",
            needs_db=True,
            follow_up_type="new",
            complexity="moderate",
            needs_clarification=False,
            confidence="low",
        )


async def _quick_answer_stream(
    response_text: str,
    db_session_id: int,
    db: AsyncSession,
) -> AsyncGenerator[str, None]:
    try:
        if not response_text or not response_text.strip():
            response_text = "Hello! How can I help you today?"
            _log.warning("[_quick_answer_stream] Empty response_text, using fallback")
        
        await persist_assistant_turn(db_session_id, response_text, sql_query=None, chart_data=None, db=db)
        event = AgentStep(
            step=1,
            message="Complete",
            is_final=True,
            step_type="direct_answer",
            response_type="conversational",
            content=response_text,
            payload={"response_type": "answer", "content": response_text, "session_id": db_session_id},
        ).model_dump_json()
        yield f"data: {event}\n\n"
    except Exception as e:
        _log.error("[_quick_answer_stream] Error: %s", e)
        # Fallback event
        fallback_text = "Hello! How can I help you today?"
        try:
            await persist_assistant_turn(db_session_id, fallback_text, sql_query=None, chart_data=None, db=db)
        except:
            pass  # Ignore persistence errors in fallback
        fallback_event = AgentStep(
            step=1,
            message="Complete",
            is_final=True,
            step_type="direct_answer",
            response_type="conversational",
            content=fallback_text,
            payload={"response_type": "answer", "content": fallback_text, "session_id": db_session_id},
        ).model_dump_json()
        yield f"data: {fallback_event}\n\n"


def _build_meta_turn_artifact(
    *,
    query: str,
    response_mode: str,
    meta_route: str,
    response_style: str,
    user_tone: str,
) -> dict:
    return {
        "user_query": query,
        "structured_intent": {},
        "grounded_tables": [],
        "kb_used": {"metrics": [], "joins": [], "mandatory_filters": []},
        "generated_sql": None,
        "sql_dialect": None,
        "sql_skeleton": None,
        "chart_spec": None,
        "final_response_summary": "",
        "clarifications": [],
        "outcome": "meta",
        "follow_up_type": "new",
        "why_this_metric": None,
        "why_these_tables": None,
        "why_this_chart": None,
        "user_visible_reasoning_summary": None,
        "response_mode": response_mode,
        "meta_route": meta_route,
        "response_style": response_style,
        "user_tone": user_tone,
    }


async def _meta_answer_stream(
    *,
    query: str,
    response_text: str,
    db_session_id: int,
    db: AsyncSession,
    response_mode: str,
    meta_route: str,
    response_style: str,
    user_tone: str,
) -> AsyncGenerator[str, None]:
    await persist_assistant_turn(
        db_session_id,
        response_text,
        sql_query=None,
        chart_data=None,
        db=db,
        turn_artifact=_build_meta_turn_artifact(
            query=query,
            response_mode=response_mode,
            meta_route=meta_route,
            response_style=response_style,
            user_tone=user_tone,
        ),
    )
    event = AgentStep(
        step=1,
        message="Complete",
        is_final=True,
        step_type="direct_answer",
        response_type="answer",
        content=response_text,
        payload={
            "response_type": "answer",
            "content": response_text,
            "session_id": db_session_id,
            "response_mode": response_mode,
            "meta_route": meta_route,
        },
    ).model_dump_json()
    yield f"data: {event}\n\n"


async def _maybe_handle_fast_conversational_route(
    *,
    query: str,
    conv_context: str,
    recent_messages: list[dict],
    session_digest,
    db_session_id: int,
    db: AsyncSession,
) -> tuple[bool, str, str, str, str, AsyncGenerator[str, None] | None]:
    route = await classify_conversation_route(
        query,
        conversation_context=conv_context,
        has_session_history=bool(recent_messages or session_digest),
    )
    response_mode = route_to_response_mode(route)
    response_style = infer_response_style(query)
    user_tone = infer_user_tone(query)
    if not is_meta_route(route):
        return False, route, response_mode, response_style, user_tone, None

    _log.info(
        "[fast_conversational] meta route=%s, session_digest=%s, recent_turns=%d, reusable_turns=%d",
        route, bool(session_digest),
        len(session_digest.recent_turns) if session_digest else 0,
        len(session_digest.reusable_turns) if session_digest else 0,
    )
    answer = await generate_conversational_answer(
        user_question=query,
        session_digest=session_digest,
        recent_chat_history=recent_messages,
        meta_route=route,
        response_style=response_style,
        user_tone=user_tone,
    )
    return True, route, response_mode, response_style, user_tone, _meta_answer_stream(
        query=query,
        response_text=answer,
        db_session_id=db_session_id,
        db=db,
        response_mode=response_mode,
        meta_route=route,
        response_style=response_style,
        user_tone=user_tone,
    )


async def _learning_intent_stream(
    query: str,
    db_session_id: int,
    connection_id: int,
    db: AsyncSession,
    current_user: User,
) -> AsyncGenerator[str, None]:
    """Stream a natural acknowledgment for teaching/instruction messages."""
    from nlsql.agent_core.nodes.learning_classifier import _run_llm_classifier
    from nlsql.agent_core.nodes.learning_responder import _generate_acknowledgment

    status_event = AgentStep(
        step=1,
        message="Got it, noting that down...",
        step_type="status",
        is_final=False,
    ).model_dump_json()
    yield f"data: {status_event}\n\n"

    result = await _run_llm_classifier(query)
    ack = await _generate_acknowledgment(
        original_message=query,
        extracted_rule=result.extracted_rule or query,
        learning_type=result.learning_type,
    )

    await persist_user_turn(db_session_id, query, connection_id, db)
    await persist_assistant_turn(db_session_id, ack, sql_query=None, chart_data=None, db=db)

    # Queue the taught rule for admin review (same pending queue the pranay path uses).
    try:
        from nlsql.learning_intent_capture import capture_pending_learning_intent

        await capture_pending_learning_intent(
            db,
            company_code=str(getattr(current_user, "company_id", "") or ""),
            connection_id=connection_id,
            user_id=getattr(current_user, "id", None),
            original_query=query,
            extracted_rule=result.extracted_rule or "",
            learning_type=result.learning_type or "none",
            session_id=db_session_id,
            is_admin=getattr(current_user, "is_admin", lambda: False)(),
        )
    except Exception as _capture_err:  # noqa: BLE001
        _log.warning("[learning] intent capture failed: %s", _capture_err)

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="final_answer",
        phase="synthesis",
        status="done",
        response_type="answer",
        content=ack,
        payload={
            "response_type": "answer",
            "content": ack,
            "is_learning": True,
            "learning_type": result.learning_type,
            "extracted_rule": result.extracted_rule,
            "session_id": db_session_id,
        },
    ).model_dump_json()
    yield f"data: {final_event}\n\n"


async def _outofscope_conversational_stream(
    query: str,
    db_session_id: int,
    connection_id: int,
    db: AsyncSession,
    current_user: User,
) -> AsyncGenerator[str, None]:
    """Stream a redirect response for out-of-scope queries (weather, sports, general knowledge).
    
    This is for queries clearly unrelated to the connected database.
    For in-context conversational within an active session, use _incontext_conversational_stream.
    """
    from services.llm_provider import get_llm_lite

    status_event = AgentStep(
        step=1,
        message="That's outside my database scope...",
        step_type="status",
        is_final=False,
    ).model_dump_json()
    yield f"data: {status_event}\n\n"

    # Generate a conversational response
    system_prompt = """\
You are a helpful database query assistant. The user has asked a question that is outside the scope of the connected database.

Your job: provide a brief, friendly response that:
1. Politely acknowledges that this question doesn't relate to the database you have access to
2. Offers to help with database-related questions instead
3. Keeps it to 1-2 sentences maximum
4. Does NOT attempt to answer the question from your training data (no weather forecasts, no general knowledge)

The goal is to redirect the user back to business data queries while being helpful and professional.\
"""

    user_content = f"User question: {query}\n\nThis question appears to be unrelated to the business database I have access to."

    try:
        llm = get_llm_lite()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        response = await llm.ainvoke(messages)
        answer = (getattr(response, "content", None) or str(response)).strip()
        if not answer:
            answer = "I can only answer questions about the connected database. How can I help you with your business data?"
    except Exception as exc:
        _log.warning("[conversational_intent_stream] LLM call failed (%s) — using fallback", exc)
        answer = "I can only answer questions about the connected database. How can I help you with your business data?"

    await persist_user_turn(db_session_id, query, connection_id, db)
    await persist_assistant_turn(db_session_id, answer, sql_query=None, chart_data=None, db=db)

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="final_answer",
        phase="synthesis",
        status="done",
        response_type="answer",
        content=answer,
        payload={
            "response_type": "answer",
            "content": answer,
            "is_conversational": True,
            "session_id": db_session_id,
        },
    ).model_dump_json()
    yield f"data: {final_event}\n\n"


async def _incontext_conversational_stream(
    query: str,
    db_session_id: int,
    connection_id: int,
    db: AsyncSession,
    current_user: User,
    conversation_context: str = "",
    session_digest = None,
) -> AsyncGenerator[str, None]:
    """Stream a warm, context-aware response for in-session conversational queries.
    
    This is for conversational follow-ups WITHIN an active session:
    - "that's interesting, tell me more"
    - "what do you think?"
    - "can you explain that differently?"
    - "thanks for that"
    - "how did you arrive at that?"
    
    NOT for out-of-scope queries (weather, sports) - use _outofscope_conversational_stream for those.
    """
    from services.llm_provider import get_llm_lite

    status_event = AgentStep(
        step=1,
        message="Thinking...",
        step_type="status",
        is_final=False,
    ).model_dump_json()
    yield f"data: {status_event}\n\n"

    # Build context-aware system prompt
    system_prompt = """\
You are Ally, a warm and helpful BI assistant. The user is chatting with you between data queries.

Your job: respond naturally to their message while maintaining conversational continuity.

Guidelines:
1. Be warm and personable - acknowledge what they said
2. Reference recent conversation context when relevant
3. If they seem satisfied with prior results, offer to help with follow-up questions
4. If they're asking for clarification about prior results, reference what was shown
5. Keep responses concise (2-3 sentences max)
6. Always guide back toward data exploration gently

Do NOT:
- Give generic "I'm a BI assistant" responses
- Redirect them away as if their question is off-topic (they're already engaged)
- Ask multiple questions at once

Do:
- Acknowledge their tone (curious, satisfied, confused, grateful)
- Reference specific prior turns if mentioned
- Offer concrete next steps"""

    # Build rich context block
    ctx_parts = []
    if conversation_context:
        ctx_parts.append(f"Recent conversation:\n{conversation_context}")
    if session_digest and session_digest.recent_turns:
        recent_summary = "\n".join([
            f"- Turn {i+1}: {turn.query[:80]}..." 
            for i, turn in enumerate(session_digest.recent_turns[:3])
        ])
        ctx_parts.append(f"Recent data queries:\n{recent_summary}")
    
    context_block = "\n\n".join(ctx_parts) if ctx_parts else "[no prior context]"
    
    user_content = f"""{context_block}

User message: {query}

Respond naturally and warmly, maintaining conversational continuity."""

    try:
        llm = get_llm_lite()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        response = await llm.ainvoke(messages)
        answer = (getattr(response, "content", None) or str(response)).strip()
        if not answer:
            answer = "Happy to help! What would you like to explore next?"
    except Exception as exc:
        _log.warning("[_incontext_conversational_stream] LLM call failed (%s) — using fallback", exc)
        answer = "Happy to help! What would you like to explore next?"

    await persist_user_turn(db_session_id, query, connection_id, db)
    await persist_assistant_turn(db_session_id, answer, sql_query=None, chart_data=None, db=db)

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="final_answer",
        phase="synthesis",
        status="done",
        response_type="answer",
        content=answer,
        payload={
            "response_type": "answer",
            "content": answer,
            "is_conversational": True,
            "is_incontext": True,
            "session_id": db_session_id,
        },
    ).model_dump_json()
    yield f"data: {final_event}\n\n"


async def _platform_help_stream(
    question: str,
    conversation_context: str,
    db_session_id: int,
    db: AsyncSession,
) -> AsyncGenerator[str, None]:
    from services.platform_help_service import get_platform_help_response

    status_event = AgentStep(
        step=1,
        message="Looking up platform guide...",
        step_type="status",
        is_final=False,
    ).model_dump_json()
    yield f"data: {status_event}\n\n"

    platform_answer = await get_platform_help_response(question, conversation_context=conversation_context)
    await persist_assistant_turn(db_session_id, platform_answer, sql_query=None, chart_data=None, db=db)

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="direct_answer",
        response_type="platform_help",
        content=platform_answer,
        payload={"response_type": "answer", "content": platform_answer, "session_id": db_session_id},
    ).model_dump_json()
    yield f"data: {final_event}\n\n"


async def _company_info_stream(
    query: str,
    db_session_id: int,
    db: AsyncSession,
    company_code: str,
    current_user: User,
    connection_id: int | None = None,
) -> AsyncGenerator[str, None]:
    """Stream a response about the user's organization using stored profile data."""
    status_event = AgentStep(
        step=1,
        message="Looking up company information...",
        step_type="status",
        is_final=False,
    ).model_dump_json()
    yield f"data: {status_event}\n\n"

    # Generate company info response using profile data
    try:
        answer = await generate_company_info_response(
            db,
            company_code=company_code,
            query=query,
            connection_id=connection_id,
        )
    except Exception as exc:
        _log.warning("[_company_info_stream] Failed to generate response (%s) — using fallback", exc)
        company_name = current_user.company_id or "your organization"
        answer = f"I don't have detailed information about {company_name} yet. An admin can add company details in the workspace settings."

    await persist_assistant_turn(db_session_id, answer, sql_query=None, chart_data=None, db=db)

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="direct_answer",
        response_type="answer",
        content=answer,
        payload={
            "response_type": "answer",
            "content": answer,
            "is_company_info": True,
            "session_id": db_session_id,
        },
    ).model_dump_json()
    yield f"data: {final_event}\n\n"


async def _informational_intent_stream(
    query: str,
    db_session_id: int,
    db: AsyncSession,
    effective_tables: list[str],
    company_code: str,
    connection_id: int,
) -> AsyncGenerator[str, None]:
    """Stream a response about available data capabilities (tables, metrics) - no SQL needed."""
    from services.llm_provider import get_llm_lite

    status_event = AgentStep(
        step=1,
        message="Checking available data...",
        step_type="status",
        is_final=False,
    ).model_dump_json()
    yield f"data: {status_event}\n\n"

    # Build summary of available tables
    table_list = ", ".join(effective_tables[:15]) if effective_tables else "(no tables available)"
    has_more_tables = len(effective_tables) > 15 if effective_tables else False

    # Try to fetch KB metrics for richer response
    kb_metrics_summary = ""
    try:
        from nlsql.agent_core.kb_adapter import KBAdapter
        kb_rules = await KBAdapter().get_business_rules(query, company_code, connection_id)
        if kb_rules:
            metric_names = [r.get("business_context", "") for r in kb_rules[:5] if r.get("business_context")]
            if metric_names:
                kb_metrics_summary = "\n".join(f"- {m[:100]}" for m in metric_names)
    except Exception:
        pass

    # Generate natural language response about available data
    system_prompt = """You are Ally, a BI assistant. The user is asking about what data is available.

Your job: provide a helpful, concise summary of what data they have access to.

Guidelines:
1. List the main tables they can query (group them logically if possible)
2. Mention any known metrics or business concepts from the KB context
3. Suggest 2-3 example questions they could ask
4. Keep it to 3-4 sentences maximum
5. Be warm and encouraging - help them explore their data

Do NOT:
- List every single column (too verbose)
- Generate SQL
- Ask clarifying questions
- Give a generic "I can answer questions about your data" response

Instead, give concrete, specific information about what you see in their database."""

    user_content = f"""User question: {query}

Available tables ({len(effective_tables) if effective_tables else 0} total):
{table_list}{" and more..." if has_more_tables else ""}

KB Business Concepts:
{kb_metrics_summary or "(no specific business rules configured)"}

Provide a helpful, specific summary of what data they have available and what kinds of questions they can ask."""

    try:
        llm = get_llm_lite()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        response = await llm.ainvoke(messages)
        answer = (getattr(response, "content", None) or str(response)).strip()
        if not answer:
            # Fallback if LLM fails
            answer = f"I can see you have access to {len(effective_tables) if effective_tables else 0} tables including {table_list}. You can ask me questions about this data like 'show me totals by region' or 'what were sales last month'."
    except Exception as exc:
        _log.warning("[_informational_intent_stream] LLM call failed (%s) — using fallback", exc)
        answer = f"I can see you have access to {len(effective_tables) if effective_tables else 0} tables including {table_list}. You can ask me questions about this data like 'show me totals by region' or 'what were sales last month'."

    await persist_assistant_turn(db_session_id, answer, sql_query=None, chart_data=None, db=db)

    final_event = AgentStep(
        step=2,
        message="Complete",
        is_final=True,
        step_type="direct_answer",
        response_type="answer",
        content=answer,
        payload={
            "response_type": "answer",
            "content": answer,
            "is_informational": True,
            "session_id": db_session_id,
        },
    ).model_dump_json()
    yield f"data: {final_event}\n\n"


async def _create_nl_sql_agent_run(
    db: AsyncSession,
    *,
    user: User,
    connection_id: int,
    query: str,
    db_session_id: int,
) -> int:
    """Create an AgentRun row for the NL-SQL LangGraph execution. Returns the run ID."""
    try:
        run = AgentRun(
            company_code=str(user.company_id),
            user_id=user.id,
            connection_id=connection_id,
            surface_type="chat",
            pipeline_key="nl_sql",
            status="running",
            current_stage="graph",
            priority="medium",
            prompt=query[:2000],
            input_json=json.dumps({
                "query": query,
                "connection_id": connection_id,
                "db_session_id": db_session_id,
            }),
            context_json=json.dumps({}),
            output_json=json.dumps({}),
            error_json=json.dumps({}),
            started_at=datetime.now(timezone.utc),
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        await db.commit()
        return run_id
    except Exception as exc:
        _log.warning("[router] Failed to create AgentRun: %s", exc)
        return 0


async def _get_connection_or_403(
    db: AsyncSession,
    connection_id: int,
    current_user: User,
) -> Connection:
    """Fetch connection and verify the requesting user has query access."""
    from utils.permissions import get_accessible_connection_or_raise

    connection = await get_accessible_connection_or_raise(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )
    if str(getattr(connection, "type", "") or "").lower() == "document":
        raise HTTPException(
            status_code=400,
            detail=(
                "Document connections must use POST /connections/{id}/answer "
                "instead of NL→SQL stream."
            ),
        )
    return connection


@router.post("/stream")
async def stream_query(
    body: NLSQLRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream NL→SQL query execution as Server-Sent Events.

    For interrupt/resume (clarification answers or plan approval), POST again with the
    same session_id and set resume_value to the resume payload:
      - Clarification:   {"answers": [{question_id, question_text, answer}, ...]}
      - Plan approval:   {"action": "approve"}
      - Plan edit:       {"action": "edit", "comment": "...user feedback..."}
    """
    # Resolve once up front — Tres-proxy users don't supply a real connection_id,
    # so their proxy connection is auto-resolved (see get_accessible_connection_or_raise).
    # The thread_id key below must use the resolved id so resume requests (which
    # recompute the same key) line up with the original fresh-query request.
    connection = await _get_connection_or_403(db, body.connection_id, current_user)
    resolved_connection_id = connection.id
    if body.resume_value is None and (not body.query or len(body.query.strip()) < 1):
        raise HTTPException(status_code=400, detail="Query cannot be empty")
    if not current_user.company_id:
        raise HTTPException(
            status_code=400,
            detail="Your account is not assigned to a company. Contact your administrator.",
        )
    if body.resume_value is not None and body.session_id is None:
        raise HTTPException(status_code=404, detail="Chat session not found")
    chat_session = await ensure_session(
        user_id=current_user.id,
        company_code=str(current_user.company_id),
        connection=connection,
        session_id=body.session_id,
        db=db,
        request_id=str(getattr(request.state, "request_id", "") or request.headers.get("x-request-id") or "-"),
    )
    db_session_id = chat_session.id

    # Thread key: always the client-supplied session_id string (or a fresh UUID).
    # This is the MemorySaver checkpoint key and must stay stable across interrupt/resume pairs.
    # db_session_id (the integer ChatSession PK) is a SEPARATE concern resolved per path below.
    thread_key = str(body.session_id) if body.session_id else str(uuid4())
    config = {"configurable": {"thread_id": f"{current_user.id}:{resolved_connection_id}:{thread_key}"}}

    # ── Resume mode: pick up an interrupted graph ────────────────────────────
    if body.resume_value is not None:
        graph_input = Command(resume=body.resume_value)
        connection_type = str(getattr(connection, "type", "") or "").lower()
        langchain_db = None
        err = None
        if connection_type not in {"excel", "gsheet"}:
            langchain_db, err = await ensure_connection_pool_and_langchain_db(
                connection, db=db, user=current_user
            )
            if err:
                raise HTTPException(status_code=503, detail=err)
        register_langchain_db(connection.id, langchain_db)

        # Verify the checkpoint still exists (session may have expired)
        try:
            graph_state = await get_graph().aget_state(config)
            if not graph_state or not graph_state.next:
                raise HTTPException(
                    status_code=422,
                    detail="Session expired or not found. Please resubmit your original query.",
                )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                status_code=422,
                detail="Session expired or not found. Please resubmit your original query.",
            )

        checkpoint_session_id = (graph_state.values or {}).get("db_session_id")
        if int(checkpoint_session_id or 0) != db_session_id:
            raise HTTPException(status_code=409, detail="Checkpoint does not match the conversation scope")

        return StreamingResponse(
            stream_agent_events(get_graph(), graph_input, config, db=db, session_id=body.session_id, db_session_id=db_session_id),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # ── Fresh query mode ─────────────────────────────────────────────────────
    # Enrich lifecycle context with query text and company for this request
    from services.request_lifecycle_logger import get_lifecycle as _get_lc, timed_stage as _timed_stage
    _lc = _get_lc()
    if _lc:
        _lc.query = body.query.strip()
        _lc.company_code = getattr(current_user, "company_code", None) or str(current_user.company_id)

    user_time_context = get_user_time_context(request)

    # Establish or find the DB-backed ChatSession for this conversation
    async with _timed_stage("router", "session_setup", {"connection_id": resolved_connection_id}) as _s_out:
        _s_out["db_session_id"] = db_session_id

    # ── Pre-graph shortcut: time/date queries (check first) ──────────────────
    lower_q = body.query.strip().lower()
    if any(p in lower_q for p in _TIME_DATE_PHRASES):
        user_tz = getattr(request.state, "user_tz", "UTC")
        user_localtime = getattr(request.state, "user_localtime", datetime.now(timezone.utc).isoformat())
        user_offset_minutes = getattr(request.state, "user_offset_minutes", 0)

        # Check if user asked for time in a specific location
        location_match = _TIME_LOCATION_PATTERN.search(body.query.strip())
        if location_match:
            location = location_match.group(1).strip()
            time_text = (
                f"I can only show your current local time. "
                f"Today is {human_time_string(user_localtime, user_tz, user_offset_minutes)}. "
                f"I don't have access to timezone data for {location}."
            )
        else:
            time_text = human_time_string(user_localtime, user_tz, user_offset_minutes)

        # Persist both user question and answer for time/date queries
        await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
        return StreamingResponse(
            _quick_answer_stream(time_text, db_session_id, db),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    # ═══════════════════════════════════════════════════════════════════════
    # UNIFIED ROUTER CLASSIFIER — Single LLM call replacing 4 separate classifiers
    # ═══════════════════════════════════════════════════════════════════════
    # Before: 4 sequential LLM calls (learning check → greeting check →
    #         conversational route → follow-up type)
    # After:  1 unified call with all signals
    
    _time_of_day = _compute_time_of_day(request)
    _user_name = (current_user.name or current_user.username or "").strip()
    _greeting_context = "\n".join(
        f"{m.get('role', '')}: {m.get('content', '')}"
        for m in (body.chat_history or [])[-6:]
    )
    
    # Single unified classification call
    async with _timed_stage("router", "router_classification", {"query": body.query.strip()}) as _rc_out:
        decision = await unified_router_classifier(
            query=body.query.strip(),
            conversation_context=_greeting_context,
            user_name=_user_name,
            time_of_day=_time_of_day,
            has_session_history=bool(body.chat_history),
        )
        _rc_out["intent"] = decision.intent
        _rc_out["needs_db"] = decision.needs_db
        _rc_out["complexity"] = decision.complexity
        _rc_out["needs_clarification"] = decision.needs_clarification
        _rc_out["follow_up_type"] = decision.follow_up_type

    _log.info(
        "[unified_router] intent=%s needs_db=%s complexity=%s needs_clarification=%s follow_up=%s confidence=%s",
        decision.intent, decision.needs_db, decision.complexity,
        decision.needs_clarification, decision.follow_up_type, decision.confidence
    )

    sql_only_mode = bool(body.sql_only)
    if sql_only_mode:
        _log.info("[router] sql_only=True — bypassing conversational/meta shortcuts for SQL pipeline")
    
    # ── Route based on unified decision (NO DB NEEDED for these) ─────────────
    
    if not sql_only_mode and decision.intent == "conversational":
        # Split conversational into multiple paths based on meta_route signal
        if decision.meta_route == "simple_greeting":
            # Simple greetings: "hi", "hello", "hey", "hi there" - time-based dynamic responses
            try:
                conv_response = await _generate_greeting_response(
                    body.query.strip(), _greeting_context, _user_name, _time_of_day
                )
                _log.info("[router] Generated greeting response: %r", conv_response[:100])
                if not conv_response or not conv_response.strip():
                    conv_response = f"Hello{', ' + _user_name if _user_name else ''}! How can I help you today?"
                    _log.warning("[router] Empty greeting response, using fallback")
                await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
                return StreamingResponse(
                    _quick_answer_stream(conv_response, db_session_id, db),
                    media_type="text/event-stream",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
            except Exception as e:
                _log.error("[router] Error in simple_greeting handler: %s", e)
                # Fallback response
                fallback = f"Hello{', ' + _user_name if _user_name else ''}! How can I help you today?"
                await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
                return StreamingResponse(
                    _quick_answer_stream(fallback, db_session_id, db),
                    media_type="text/event-stream",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
        elif decision.meta_route == "outofscope":
            # Out-of-scope: weather, sports, general knowledge → redirect response
            return StreamingResponse(
                _outofscope_conversational_stream(
                    body.query.strip(), db_session_id, resolved_connection_id, db, current_user
                ),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
            )
        elif decision.meta_route == "incontext":
            # In-context: session-aware small talk → warm, context-aware response
            # For in-context, we should ideally have session digest loaded
            # But we don't want to load it just for this - use what we have
            return StreamingResponse(
                _incontext_conversational_stream(
                    body.query.strip(), db_session_id, resolved_connection_id, db, current_user,
                    conversation_context=_greeting_context,
                    session_digest=None,  # Will be handled gracefully
                ),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
            )
        else:
            # Default conversational (identity questions, other conversational)
            try:
                conv_response = await _generate_greeting_response(
                    body.query.strip(), _greeting_context, _user_name, _time_of_day
                )
                _log.info("[router] Generated default conversational response: %r", conv_response[:100])
                if not conv_response or not conv_response.strip():
                    conv_response = f"Hello{', ' + _user_name if _user_name else ''}! How can I help you today?"
                    _log.warning("[router] Empty default conversational response, using fallback")
                await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
                return StreamingResponse(
                    _quick_answer_stream(conv_response, db_session_id, db),
                    media_type="text/event-stream",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
            except Exception as e:
                _log.error("[router] Error in default conversational handler: %s", e)
                # Fallback response
                fallback = f"Hello{', ' + _user_name if _user_name else ''}! How can I help you today?"
                await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
                return StreamingResponse(
                    _quick_answer_stream(fallback, db_session_id, db),
                    media_type="text/event-stream",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
    
    if not sql_only_mode and decision.intent == "platform_help":
        await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
        return StreamingResponse(
            _platform_help_stream(body.query.strip(), _greeting_context, db_session_id, db),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    if not sql_only_mode and (decision.intent == "learning" or decision.is_learning):
        return StreamingResponse(
            _learning_intent_stream(body.query.strip(), db_session_id, resolved_connection_id, db, current_user),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    
    if not sql_only_mode and decision.intent == "company_info":
        # Company info queries should go to conversational_agent via graph
        # Set the appropriate flags for routing
        # Get company context directly from database (same as legacy approach)
        from sqlalchemy import select
        from models import CompanyConfig, OrganizationOnboardingProfile

        # Fetch CompanyConfig
        config_result = await db.execute(
            select(CompanyConfig)
            .where(CompanyConfig.company_code == str(current_user.company_id))
        )
        config = config_result.scalar_one_or_none()

        # Fetch OrganizationOnboardingProfile
        profile_result = await db.execute(
            select(OrganizationOnboardingProfile)
            .where(OrganizationOnboardingProfile.company_code == str(current_user.company_id))
        )
        profile = profile_result.scalar_one_or_none()

        # Build company context
        company_name = getattr(config, "title", None) or str(current_user.company_id)
        general_prompt = getattr(config, "general_prompt", None) or ""
        technical_prompt = getattr(config, "technical_prompt", None) or ""
        organization_description = getattr(profile, "organization_description", None) or ""

        company_context = {
            "name": company_name,
            "description": general_prompt or organization_description or "Procurement and supply chain management company",
            "technical_context": technical_prompt,
        }

        # Thread key for graph config
        from uuid import uuid4
        thread_key = str(body.session_id) if body.session_id else str(uuid4())
        config = {"configurable": {"thread_id": f"{current_user.id}:{resolved_connection_id}:{thread_key}"}}

        initial_state = {
            # ── Immutable context ─────────────────────────────────────────────
            "query": body.query.strip(),
            "connection_id": resolved_connection_id,
            "user_id": current_user.id,
            "user_name": _user_name,
            "company_code": current_user.company_id,
            "db_type": "mysql",
            "chat_history": [],
            "conversation_summary": "",
            "db_session_id": db_session_id,
            "user_time_context": user_time_context,
            "sql_dialect": "mysql",
            "effective_tables": [],
            "sql_only": False,
            "user_pinned_tables": [],
            "response_mode": "direct_answer",
            "response_style": "normal",
            "user_tone": "professional",
            "meta_route": "",
            "prompt_context_block": "",
            # ── Orchestrator routing flags ────────────────────────────────────
            "is_company_query": True,
            "is_conversational": False,
            "orchestrator_exit": "context_ready",
            "orchestrator_messages": [],
            "company_context": company_context,
            "user_context": {},
            "kb_table_descriptions": [],
            # ── Dynamic plan ──────────────────────────────────────────────────
            "dynamic_plan": [],
            "current_step_index": 0,
            "plan_chain_of_thought": "",
            "reflection_count": 0,
            "replan_count": 0,
            "sql_technical_plan": "",
            # ── Intent ────────────────────────────────────────────────────────
            "structured_intent": None,
            "intent_classification": None,
            "session_digest": None,
            "follow_up_type": "new",
            "session_digest_rendered": "",
            # ── Collaborative planning ────────────────────────────────────────
            "clarification_questions": [],
            "clarification_answers": [],
            "pending_plan": [],
            "business_plan_markdown": "",
            "plan_revision_count": 0,
            "plan_approved": False,
            "plan_feedback": "",
            "plan_changes_summary": [],
            # ── Scratchpad / feedback ─────────────────────────────────────────
            "scratchpad": [],
            "feedback_rules": [],
            "approved_feedback_rules": [],
            "feedback_context": None,
            "n_best": 3,
            "candidates": [],
            # ── Schema ────────────────────────────────────────────────────────
            "grounded_tables": [],
            "required_join_tables": [],
            "schema_ddl": "",
            "column_map": {},
            # ── KB retrieval ──────────────────────────────────────────────────
            "kb_tables": [],
            "kb_columns": [],
            "kb_joins": [],
            "kb_metrics": [],
            "kb_constraints": [],
            "kb_derived_logic": [],
            "mandatory_filters": [],
            # ── Assembled context ─────────────────────────────────────────────
            "assembled_context": "",
            "context_gap_hint": "",
            # ── Grounding/validation bookkeeping ─────────────────────────────
            "grounding_attempts": 0,
            "validation_attempts": 0,
            "plan_adherence_issues": [],
            # ── SQL generation ────────────────────────────────────────────────
            "generated_sql": "",
            "eval_errors": [],
            "retry_count": 0,
            "execution_retry_count": 0,
            "sql_executed": False,
            # ── Learning ─────────────────────────────────────────────────────
            "is_learning": False,
            "extracted_rule": "",
            "learning_type": "none",
            # ── Final output ──────────────────────────────────────────────────
            "query_result": None,
            "final_response": "",
            "error_message": None,
        }

        await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)

        return StreamingResponse(
            stream_agent_events(
                get_graph(), initial_state, config,
                db=db, session_id=body.session_id, db_session_id=db_session_id,
            ),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    
    # ── Load conversation context + session digest concurrently ─────────────
    # EXPENSIVE DB OPERATIONS START HERE — only for queries that need DB context
    from services.session_memory import session_memory_service, render_digest_block
    async with _timed_stage("router", "context_loading") as _cl_out:
        (recent_messages, conversation_summary), session_digest = await asyncio.gather(
            load_context(db_session_id, db, max_recent=10),
            session_memory_service.get_digest(
                user_id=current_user.id,
                connection_id=resolved_connection_id,
                session_id=str(db_session_id),
                db=db,
            ),
        )
        _cl_out["has_history"] = bool(recent_messages)
        _cl_out["message_count"] = len(recent_messages) if recent_messages else 0
    # Fall back to client-provided history if DB has nothing yet (e.g. brand-new session)
    effective_chat_history = recent_messages if recent_messages else body.chat_history
    session_digest_rendered = render_digest_block(session_digest)

    conv_context = "\n".join(
        f"{m.get('role', '')}: {m.get('content', '')}"
        for m in (effective_chat_history or [])[-6:]
    )
    
    # Extract routing signals from unified decision
    seeded_follow_up_type = decision.follow_up_type or "new"
    response_mode = route_to_response_mode(decision.meta_route or "")
    response_style = infer_response_style(body.query.strip())
    user_tone = infer_user_tone(body.query.strip())
    fast_route = decision.meta_route or ""
    from nlsql.agent_core.conversational import generate_conversational_answer, is_meta_route
    
    # Handle meta questions
    if not sql_only_mode and decision.intent == "meta":
        answer = await generate_conversational_answer(
            user_question=body.query.strip(),
            session_digest=session_digest,
            recent_chat_history=effective_chat_history,
            meta_route=decision.meta_route or "meta_explain",
            response_style=response_style,
            user_tone=user_tone,
        )
        await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
        await persist_assistant_turn(
            db_session_id, answer, sql_query=None, chart_data=None, db=db,
            turn_artifact=_build_meta_turn_artifact(
                query=body.query.strip(),
                response_mode=response_mode,
                meta_route=decision.meta_route or "meta_explain",
                response_style=response_style,
                user_tone=user_tone,
            ),
        )
        async def _meta_single_answer_stream():
            event = AgentStep(
                step=1, message="Complete", is_final=True, step_type="direct_answer",
                response_type="answer", content=answer,
                payload={"response_type": "answer", "content": answer, "session_id": db_session_id},
            ).model_dump_json()
            yield f"data: {event}\n\n"

        return StreamingResponse(
            _meta_single_answer_stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    
    # Persist user message before graph starts so it's durable on failure
    await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)

    # ── Pre-graph shortcut: served from "add to memory" cache ────────────────
    # If an admin previously curated the same (or near-identical) question for
    # this connection, stream the cached payload directly and skip the graph.
    # Wrapped defensively: any unexpected cache error MUST fall through to the
    # normal graph pipeline so user requests are never broken by cache bugs.
    # NOTE: Skip cache for company_info queries to ensure fresh data from database
    if not sql_only_mode and decision.intent != "company_info":
        try:
            cached_stream = await try_serve_from_memory(
                db=db,
                user=current_user,
                connection=connection,
                query=body.query.strip(),
                db_session_id=db_session_id,
            )
        except Exception as _qcache_err:
            _log.warning("[router] qcache check raised; ignoring: %s", _qcache_err)
            cached_stream = None
        if cached_stream is not None:
            return StreamingResponse(
                cached_stream,
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
            )
    else:
        _log.info("[router] Skipping cache for company_info query to ensure fresh data")

    connection_type = str(getattr(connection, "type", "") or "").lower()
    file_source = None
    langchain_db = None

    if connection_type in {"excel", "gsheet"}:
        _log.info("[router] Setting up file-source metadata for connection_id=%s", connection.id)
        try:
            async with _timed_stage("router", "schema_loading", {"connection_id": connection.id}) as _sl_out:
                sql_dialect = "duckdb"
                metadata_bundle = await ensure_connection_table_metadata(
                    db,
                    user=current_user,
                    connection=connection,
                )
                file_tables = metadata_bundle.get("tables") or []
                raw_tables = [
                    str(entry.get("table_name"))
                    for entry in file_tables
                    if entry.get("table_name")
                ]
                effective_tables = await ensure_effective_table_names(
                    db, user=current_user, connection=connection, available_table_names=raw_tables
                )
                filtered_file_tables = [
                    entry for entry in file_tables
                    if entry.get("table_name") in (effective_tables or raw_tables)
                ]
                langchain_db = SchemaOnlyDatabaseAdapter(
                    dialect="duckdb",
                    tables=filtered_file_tables or file_tables,
                )
                file_source = source_from_connection(connection)
                _sl_out["table_count"] = len(effective_tables or [])
                _sl_out["sql_dialect"] = sql_dialect
                _log.info(
                    "[router] File-source schema adapter built: %d tables available, dialect=duckdb, connection_id=%s",
                    len(filtered_file_tables or file_tables), connection.id,
                )
        except Exception as _tbl_err:
            _log.error("[router] File-source table resolution failed for connection_id=%s: %s", connection.id, _tbl_err, exc_info=True)
            raise HTTPException(status_code=503, detail="Unable to read table schema from the file source. Please retry.")
    else:
        _log.info("[router] Setting up connection pool for connection_id=%s", connection.id)
        langchain_db, err = await ensure_connection_pool_and_langchain_db(
            connection, db=db, user=current_user
        )
        if err:
            _log.error("[router] Connection pool error for connection_id=%s: %s", connection.id, err)
            raise HTTPException(status_code=503, detail=err)

        _log.info("[router] Connection pool ready, fetching table names for connection_id=%s", connection.id)
        try:
            async with _timed_stage("router", "schema_loading", {"connection_id": connection.id}) as _sl_out:
                sql_dialect = getattr(langchain_db, "dialect", (connection.type or "mysql")).lower()
                raw_tables = await get_cached_table_names(connection.id, langchain_db, current_user.id)
                effective_tables = await ensure_effective_table_names(
                    db, user=current_user, connection=connection, available_table_names=raw_tables
                )
                _sl_out["table_count"] = len(effective_tables or [])
                _sl_out["sql_dialect"] = sql_dialect
            _log.info("[router] Table resolution complete: %d effective tables for connection_id=%s", len(effective_tables or []), connection.id)
        except Exception as _tbl_err:
            _log.error("[router] Table resolution failed for connection_id=%s: %s", connection.id, _tbl_err, exc_info=True)
            raise HTTPException(status_code=503, detail="Unable to read table schema from the connected database. Please retry.")

    # Feedback rules + KB loading — wrapped defensively; failures must never block the graph
    _log.info("[router] Fetching feedback rules for query (connection_id=%s)", connection.id)
    async with _timed_stage("router", "rules_and_kb_loading", {"connection_id": connection.id}) as _rl_out:
        try:
            feedback_rules = list(await get_relevant_rules(body.query.strip(), current_user.company_id, connection.id, db=db) or [])
        except Exception as _fb_err:
            _log.warning("[router] get_relevant_rules failed (skipping): %s", _fb_err)
            feedback_rules = []

        try:
            _ctx_rules = _search_context_rules(
                body.query.strip(),
                current_user.company_id or "",
                connection.id,
                5,
                0.5,
            )
            if _ctx_rules:
                feedback_rules.extend(_ctx_rules)
                _log.info("[router] Context rules merged: %d rules for company=%s", len(_ctx_rules), current_user.company_id)
        except Exception as _e:
            _log.warning("[router] search_context_rules error (skipping): %s", _e)

        try:
            approved_feedback_rules = await _KBAdapter(connection_id=connection.id).get_feedback_rules(
                body.query.strip(),
                current_user.company_id or "",
                connection_id=connection.id,
                top_k=5,
            )
        except Exception as _e:
            _log.warning("[router] get_feedback_rules error (skipping): %s", _e)
            approved_feedback_rules = []

        try:
            _fb_ctx = await _KBAdapter(connection_id=connection.id).get_all_feedback_context(
                body.query.strip(),
                current_user.company_id or "",
                connection_id=connection.id,
            )
            feedback_instructions = _fb_ctx.get("instructions", [])
            feedback_sql_examples = _fb_ctx.get("sql_examples", [])
        except Exception as _e:
            _log.warning("[router] get_all_feedback_context error (skipping): %s", _e)
            feedback_instructions = []
            feedback_sql_examples = []

        _rl_out["feedback_rule_count"] = len(feedback_rules)
        _rl_out["approved_rule_count"] = len(approved_feedback_rules)
        _rl_out["feedback_instruction_count"] = len(feedback_instructions)
        _rl_out["feedback_sql_example_count"] = len(feedback_sql_examples)

    register_langchain_db(connection.id, langchain_db)

    # ── KB health check — route to legacy agent if KB is unavailable ─────────
    _log.info("[router] Checking KB health for company=%s", current_user.company_id)
    if not await is_kb_healthy(str(current_user.company_id), resolved_connection_id):
        _log.warning("[router] KB unavailable for company=%s — routing to legacy agent", current_user.company_id)
        return await run_legacy_agent(body, request, db, current_user, connection.id)

    # ── Resolve INDUSTRY → COMPANY → USER prompt hierarchy ───────────────────
    # Also pre-fetch structured context for orchestrator and conversational agents
    _persona_resolution = await resolve_persona_runtime(
        db,
        company_code=str(current_user.company_id),
        user_id=current_user.id,
    )
    company_context = _extract_company_context(_persona_resolution)
    user_context = _extract_user_context(_persona_resolution)
    
    # Build prompt_context_block from the same resolution
    prompt_context_block = _build_prompt_context_block_from_resolution(_persona_resolution)
    
    # Pre-fetch table descriptions from KB as seed context
    kb_table_descriptions = await _KBAdapter().get_tables(
        "", current_user.company_id or "", resolved_connection_id, top_k=60,
    )

    # ── Create AgentRun log entry for this NL-SQL execution ─────────────────
    nl_sql_run_id = await _create_nl_sql_agent_run(
        db,
        user=current_user,
        connection_id=resolved_connection_id,
        query=body.query.strip(),
        db_session_id=db_session_id,
    )

    initial_state: SQLAgentState = {
        "query": body.query.strip(),
        "connection_id": resolved_connection_id,
        "user_id": current_user.id,
        "user_name": _user_name,
        "company_code": current_user.company_id,
        "db_type": (connection.type or "mysql").lower(),
        "chat_history": effective_chat_history,
        "conversation_summary": conversation_summary,
        "db_session_id": db_session_id,
        "user_time_context": user_time_context,
        "sql_dialect": sql_dialect,
        "effective_tables": effective_tables,
        "file_source": file_source,
        "sql_only": sql_only_mode,
        "response_mode": response_mode,
        "response_style": response_style,
        "user_tone": user_tone,
        "meta_route": "" if not is_meta_route(fast_route) else fast_route,
        "dynamic_plan": [],
        "current_step_index": 0,
        "reflection_count": 0,
        "replan_count": 0,
        "plan_chain_of_thought": "",
        "structured_intent": None,
        "intent_classification": None,
        "scratchpad": [],
        "feedback_rules": feedback_rules,
        "approved_feedback_rules": approved_feedback_rules,
        "feedback_instructions": feedback_instructions,
        "feedback_sql_examples": feedback_sql_examples,
        "feedback_context": None,
        "n_best": 3,
        "candidates": [],
        "grounded_tables": [],
        "required_join_tables": [],
        "column_map": {},
        "schema_ddl": "",
        "kb_transformed_queries": {},
        "kb_tables": [],
        "kb_columns": [],
        "kb_joins": [],
        "kb_metrics": [],
        "kb_constraints": [],
        "kb_derived_logic": [],
        "kb_business_rules": [],
        "kb_role_mappings": [],
        "kb_flows": [],
        "kb_kpis": [],
        "mandatory_filters": [],
        "assembled_context": "",
        "context_gap_hint": "",
        "grounding_attempts": 0,
        "validation_attempts": 0,
        "plan_adherence_issues": [],
        # ── Collaborative planning defaults ──────────────────────────────
        "clarification_questions": [],
        "clarification_answers": [],
        "pending_plan": [],
        "business_plan_markdown": "",
        "plan_revision_count": 0,
        "plan_approved": False,
        "plan_feedback": "",
        "plan_changes_summary": [],
        # ────────────────────────────────────────────────────────────────
        "generated_sql": "",
        "eval_errors": [],
        "retry_count": 0,
        "is_learning": False,
        "extracted_rule": "",
        "learning_type": "none",
        "query_result": None,
        "final_response": "",
        "error_message": None,
        "user_pinned_tables": [],
        "prompt_context_block": prompt_context_block,
        # ── Pre-fetched context for orchestrator and conversational agents ──────
        "company_context": company_context,
        "user_context": user_context,
        "kb_table_descriptions": kb_table_descriptions,
        "orchestrator_messages": [],
        "orchestrator_exit": "context_ready",
        "is_conversational": False if sql_only_mode else decision.intent == "informational",
        "is_company_query": False if sql_only_mode else bool(getattr(decision, "is_company_query", False)),
        "execution_retry_count": 0,
        "sql_executed": False,
        # ── Session memory ─────────────────────────────────────────────────────
        "session_digest": session_digest,
        "follow_up_type": seeded_follow_up_type,
        "session_digest_rendered": session_digest_rendered,
    }

    _log.info(
        "[router] Invoking graph for query=%r session=%s connection=%s",
        body.query.strip()[:80], db_session_id, connection.id,
    )
    return StreamingResponse(
        stream_agent_events(
            get_graph(), initial_state, config,
            db=db, session_id=body.session_id, db_session_id=db_session_id,
            nl_sql_run_id=nl_sql_run_id,
        ),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@router.post("/query")
async def sync_query(
    body: NLSQLRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NLSQLSyncResponse:
    """Execute NL→SQL query synchronously"""

    if not body.query or len(body.query.strip()) < 3:
        raise HTTPException(status_code=400, detail="Query must be at least 3 characters long")

    user_time_context = get_user_time_context(request)

    # Resolved id may differ from body.connection_id for Tres-proxy users, whose
    # proxy connection is auto-resolved (see get_accessible_connection_or_raise).
    connection = await _get_connection_or_403(db, body.connection_id, current_user)
    resolved_connection_id = connection.id
    chat_session = await ensure_session(
        user_id=current_user.id,
        company_code=str(current_user.company_id or ""),
        connection=connection,
        session_id=body.session_id,
        db=db,
        request_id=str(getattr(request.state, "request_id", "") or request.headers.get("x-request-id") or "-"),
    )
    db_session_id = chat_session.id
    from services.session_memory import session_memory_service, render_digest_block
    (recent_messages, conversation_summary), session_digest = await asyncio.gather(
        load_context(db_session_id, db, max_recent=10),
        session_memory_service.get_digest(
            user_id=current_user.id,
            connection_id=resolved_connection_id,
            session_id=str(db_session_id),
            db=db,
        ),
    )
    effective_chat_history = recent_messages if recent_messages else body.chat_history
    conv_context = "\n".join(
        f"{m.get('role', '')}: {m.get('content', '')}"
        for m in (effective_chat_history or [])[-6:]
    )
    session_digest_rendered = render_digest_block(session_digest)
    response_style = infer_response_style(body.query.strip())
    user_tone = infer_user_tone(body.query.strip())
    fast_route = await classify_conversation_route(
        body.query.strip(),
        conversation_context=conv_context,
        has_session_history=bool(effective_chat_history or session_digest),
    )
    response_mode = route_to_response_mode(fast_route)
    seeded_follow_up_type = infer_follow_up_type(body.query.strip(), fast_route)

    # LLM follow-up classifier (early gate) — same logic as streaming handler
    if seeded_follow_up_type is None and session_digest and session_digest.recent_turns:
        llm_follow_up = await classify_follow_up_type_llm(body.query.strip(), session_digest)
        if llm_follow_up:
            seeded_follow_up_type = llm_follow_up

    await persist_user_turn(db_session_id, body.query.strip(), resolved_connection_id, db)
    if is_meta_route(fast_route):
        answer = await generate_conversational_answer(
            user_question=body.query.strip(),
            session_digest=session_digest,
            recent_chat_history=effective_chat_history,
            meta_route=fast_route,
            response_style=response_style,
            user_tone=user_tone,
        )
        await persist_assistant_turn(
            db_session_id,
            answer,
            sql_query=None,
            chart_data=None,
            db=db,
            turn_artifact=_build_meta_turn_artifact(
                query=body.query.strip(),
                response_mode=response_mode,
                meta_route=fast_route,
                response_style=response_style,
                user_tone=user_tone,
            ),
        )
        return NLSQLSyncResponse(
            dynamic_plan=[],
            sql="",
            result=[],
            answer=answer,
            eval_errors=[],
            retry_count=0,
            reflection_count=0,
        )

    connection_type = str(getattr(connection, "type", "") or "").lower()
    file_source = None
    langchain_db = None

    if connection_type in {"excel", "gsheet"}:
        sql_dialect = "duckdb"
        metadata_bundle = await ensure_connection_table_metadata(
            db,
            user=current_user,
            connection=connection,
        )
        file_tables = metadata_bundle.get("tables") or []
        raw_tables = [
            str(entry.get("table_name"))
            for entry in file_tables
            if entry.get("table_name")
        ]
        effective_tables = await ensure_effective_table_names(
            db, user=current_user, connection=connection, available_table_names=raw_tables
        )
        filtered_file_tables = [
            entry for entry in file_tables
            if entry.get("table_name") in (effective_tables or raw_tables)
        ]
        langchain_db = SchemaOnlyDatabaseAdapter(
            dialect="duckdb",
            tables=filtered_file_tables or file_tables,
        )
        file_source = source_from_connection(connection)
    else:
        langchain_db, err = await ensure_connection_pool_and_langchain_db(
            connection, db=db, user=current_user
        )
        if err:
            raise HTTPException(status_code=503, detail=err)

        sql_dialect = getattr(langchain_db, "dialect", (connection.type or "mysql")).lower()

        raw_tables = await get_cached_table_names(connection.id, langchain_db, current_user.id)
        effective_tables = await ensure_effective_table_names(
            db, user=current_user, connection=connection, available_table_names=raw_tables
        )

    feedback_rules = list(await get_relevant_rules(body.query.strip(), current_user.company_id, connection.id, db=db) or [])
    try:
        _ctx_rules = _search_context_rules(
            body.query.strip(),
            current_user.company_id or "",
            connection.id,
            5,
            0.5,
        )
        if _ctx_rules:
            feedback_rules.extend(_ctx_rules)
            print(f"[NL-SQL-ROUTER-SYNC] Context rules merged: {len(_ctx_rules)} rules for company={current_user.company_id}")
    except Exception as _e:
        print(f"[NL-SQL-ROUTER-SYNC] search_context_rules error: {_e}")

    try:
        approved_feedback_rules = await _KBAdapter(connection_id=connection.id).get_feedback_rules(
            body.query.strip(),
            current_user.company_id or "",
            connection_id=connection.id,
            top_k=5,
        )
    except Exception as _e:
        print(f"[NL-SQL-ROUTER-SYNC] get_feedback_rules error: {_e}")
        approved_feedback_rules = []

    try:
        _fb_ctx2 = await _KBAdapter(connection_id=connection.id).get_all_feedback_context(
            body.query.strip(),
            current_user.company_id or "",
            connection_id=connection.id,
        )
        feedback_instructions = _fb_ctx2.get("instructions", [])
        feedback_sql_examples = _fb_ctx2.get("sql_examples", [])
    except Exception as _e:
        print(f"[NL-SQL-ROUTER-SYNC] get_all_feedback_context error: {_e}")
        feedback_instructions = []
        feedback_sql_examples = []

    register_langchain_db(connection.id, langchain_db)

    # ── Resolve INDUSTRY → COMPANY → USER prompt hierarchy ───────────────────
    # Also pre-fetch structured context for orchestrator and conversational agents
    _persona_resolution = await resolve_persona_runtime(
        db,
        company_code=str(current_user.company_id),
        user_id=current_user.id,
    )
    company_context = _extract_company_context(_persona_resolution)
    user_context = _extract_user_context(_persona_resolution)
    
    # Build prompt_context_block from the same resolution
    prompt_context_block = _build_prompt_context_block_from_resolution(_persona_resolution)
    
    # Pre-fetch table descriptions from KB as seed context
    kb_table_descriptions = await _KBAdapter().get_tables(
        "", current_user.company_id or "", resolved_connection_id, top_k=60,
    )

    initial_state: SQLAgentState = {
        "query": body.query.strip(),
        "connection_id": resolved_connection_id,
        "user_id": current_user.id,
        "user_name": (current_user.name or current_user.username or "").strip(),
        "company_code": current_user.company_id,
        "db_type": (connection.type or "mysql").lower(),
        "chat_history": effective_chat_history,
        "conversation_summary": conversation_summary,
        "db_session_id": db_session_id,
        "user_time_context": user_time_context,
        "sql_dialect": sql_dialect,
        "effective_tables": effective_tables,
        "file_source": file_source,
        "sql_only": bool(body.sql_only),
        "response_mode": response_mode,
        "response_style": response_style,
        "user_tone": user_tone,
        "meta_route": "" if not is_meta_route(fast_route) else fast_route,
        "dynamic_plan": [],
        "current_step_index": 0,
        "reflection_count": 0,
        "replan_count": 0,
        "plan_chain_of_thought": "",
        "structured_intent": None,
        "intent_classification": None,
        "scratchpad": [],
        "feedback_rules": feedback_rules,
        "approved_feedback_rules": approved_feedback_rules,
        "feedback_instructions": feedback_instructions,
        "feedback_sql_examples": feedback_sql_examples,
        "feedback_context": None,
        "n_best": 3,
        "candidates": [],
        "grounded_tables": [],
        "required_join_tables": [],
        "column_map": {},
        "schema_ddl": "",
        "kb_transformed_queries": {},
        "kb_tables": [],
        "kb_columns": [],
        "kb_joins": [],
        "kb_metrics": [],
        "kb_constraints": [],
        "kb_derived_logic": [],
        "kb_business_rules": [],
        "kb_role_mappings": [],
        "kb_flows": [],
        "kb_kpis": [],
        "mandatory_filters": [],
        "assembled_context": "",
        "context_gap_hint": "",
        "grounding_attempts": 0,
        "validation_attempts": 0,
        "plan_adherence_issues": [],
        "generated_sql": "",
        "eval_errors": [],
        "retry_count": 0,
        "is_learning": False,
        "extracted_rule": "",
        "learning_type": "none",
        "query_result": None,
        "final_response": "",
        "error_message": None,
        "user_pinned_tables": [],
        "prompt_context_block": prompt_context_block,
        # ── Pre-fetched context for orchestrator and conversational agents ──────
        "company_context": company_context,
        "user_context": user_context,
        "kb_table_descriptions": kb_table_descriptions,
        "orchestrator_messages": [],
        "orchestrator_exit": "context_ready",
        "session_digest": session_digest,
        "follow_up_type": seeded_follow_up_type,
        "session_digest_rendered": session_digest_rendered,
    }

    config = {"configurable": {"thread_id": f"{current_user.id}:{resolved_connection_id}:{body.session_id or str(uuid4())}"}}

    final_state = await get_graph().ainvoke(initial_state, config)

    return NLSQLSyncResponse(
        dynamic_plan=final_state.get("dynamic_plan", []),
        sql=final_state.get("generated_sql", ""),
        result=final_state.get("query_result") or [],
        answer=final_state.get("final_response", ""),
        eval_errors=final_state.get("eval_errors", []),
        retry_count=final_state.get("retry_count", 0),
        reflection_count=final_state.get("reflection_count", 0),
    )


@router.get("/kb-stats")
async def get_kb_stats():
    """Get detailed statistics about the KB collection from SQLite storage.
    Returns comprehensive stats including point counts, vector info, embedding details, etc.
    """
    import sqlite3
    import json
    from pathlib import Path
    
    kb_db_path = Path(__file__).parent.parent / "qdrant_data" / "knowledgebase" / "collection" / "kb_layer1_knowledge_base" / "storage.sqlite"
    
    if not kb_db_path.exists():
        raise HTTPException(status_code=404, detail=f"KB database not found at {kb_db_path}")
    
    try:
        conn = sqlite3.connect(str(kb_db_path))
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        # Get all table names
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = [row[0] for row in cursor.fetchall()]
        
        stats = {
            "kb_database": {
                "path": str(kb_db_path),
                "exists": True,
                "tables": tables,
                "table_count": len(tables)
            },
            "collection_stats": {},
            "point_statistics": {},
            "vector_statistics": {},
            "payload_statistics": {},
            "embedding_statistics": {},
            "detailed_breakdown": {}
        }
        
        # Get point counts and details
        if "points" in tables:
            cursor.execute("SELECT COUNT(*) as count FROM points;")
            total_points = cursor.fetchone()["count"]
            stats["point_statistics"]["total_points"] = total_points
            
            if total_points > 0:
                # Get sample point to understand structure
                cursor.execute("SELECT * FROM points LIMIT 1;")
                sample = cursor.fetchone()
                if sample:
                    stats["point_statistics"]["sample_point_keys"] = list(sample.keys())
                    # Try to parse the BLOB as JSON
                    try:
                        point_data = json.loads(sample["point"])
                        stats["point_statistics"]["sample_structure"] = point_data
                        
                        # Extract metadata if available
                        if isinstance(point_data, dict):
                            if "payload" in point_data:
                                payload = point_data["payload"]
                                if isinstance(payload, dict):
                                    stats["payload_statistics"]["sample_keys"] = list(payload.keys())
                                    stats["payload_statistics"]["sample_structure"] = payload
                    except:
                        pass
            else:
                stats["point_statistics"]["status"] = "EMPTY - No points stored"
                stats["point_statistics"]["warning"] = "KB collection has 0 points. Run KB initialization to populate."
        
        # Get table structure info
        cursor.execute("PRAGMA table_info(points);")
        columns = cursor.fetchall()
        stats["kb_database"]["columns"] = [dict(col) for col in columns]
        
        # Get database file size
        import os
        file_size = os.path.getsize(kb_db_path)
        stats["kb_database"]["file_size_bytes"] = file_size
        stats["kb_database"]["file_size_mb"] = round(file_size / (1024 * 1024), 2)
        
        conn.close()
        
        return {
            "status": "success",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "kb_collection": "kb_layer1_knowledge_base",
            "storage_type": "sqlite_inmemory",
            "storage_location": str(kb_db_path),
            **stats
        }
        
    except sqlite3.Error as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading KB stats: {str(e)}")


@router.get("/health")
async def health():
    """Health check endpoint"""
    g = get_graph()
    return {"status": "ok", "graph": "compiled"}
