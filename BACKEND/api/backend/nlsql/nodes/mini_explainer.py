"""mini_explainer.py — Smart front-door node. Replaces pre_graph_classifier.

Single node (lite LLM) that does everything:
  1. Classify query using unified_router_classifier
  2. Non-data (greeting/convo/platform/learning) → generate response inline → END
  3. Ambiguous data query                         → interrupt, wait for user → supervisor
  4. Follow-up data query (refine/extend/repeat)  → sql_modifier
  5. New data query                               → supervisor
  6. Meta queries needing prior data context      → meta_agent (reads chat_history)
  7. Company queries                              → meta_agent (needs db)

All LLM calls use get_llm_lite().
"""
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt
from config.database import db_manager
from nlsql.follow_ups import is_nearby_follow_up, last_data_user_query, wants_force_answer
from nlsql.step_narration import narrate_step
from nlsql.intent_csv_logger import append_intent_to_csv
from nlsql.prompts_v2 import (
    AMBIGUITY_CHECK_SYSTEM_PROMPT,
    GREETING_SYSTEM_PROMPT,
    MINI_EXPLAINER_LEARNING_CONFIRMATION_SYSTEM_PROMPT,
)
from nlsql.state import TimezoneExtraction, NLSQLState
from nlsql.agent_core.memory import log_chat_history_debug
from nlsql.clarification_defaults import (
    is_time_window_clarification,
    query_defaults_to_overall,
    query_has_time_scope,
    is_simple_aggregate_count_query,
    should_suppress_defaultable_clarification,
)
from nlsql.agent_core.nodes.company_info_responder import generate_company_info_response
from nlsql.agent_core.router import looks_like_company_info_query, unified_router_classifier
from prompts.spxbi_platform_guide import get_platform_help_system_prompt
from services.llm_provider import get_llm_lite

# Non-data feedback retrieval — admin-approved company-knowledge instructions.
# Reused so EVERY non-data reply (greeting/conversational/learning/platform), not
# just the company-info branch, can apply admin-verified corrections.
from nlsql.non_data_feedback.retrieval import (
    fetch_approved_company_knowledge,
    format_approved_knowledge_block,
    parse_connection_id,
)
from nlsql.inline_instruction_retrieval import fetch_inline_instructions_traced

_log = logging.getLogger("nlsql.nodes.mini_explainer")

# These meta routes need data context from chat_history — send to meta_agent
_META_ROUTES = {
    "meta_explain", "meta_summary", "meta_compare", "meta_followup", "meta_refine",
    "meta_sql", "meta_chart", "meta_tables", "meta_metric"
}

_METRIC_LINE_RE = re.compile(r"^\[Metrics\]:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def _normalize_metric_phrase(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def prior_turn_metrics(chat_history: list | None) -> list[str]:
    """Read the most recent assistant ``[Metrics]:`` tag from chat history."""
    for msg in reversed(chat_history or []):
        if msg.get("role") != "assistant":
            continue
        match = _METRIC_LINE_RE.search(msg.get("content") or "")
        if not match:
            continue
        return [part.strip() for part in match.group(1).split(",") if part.strip()]
    return []


def is_new_metric_versus_prior(current_metric: str, prior_metrics: list[str]) -> bool:
    """True when this turn names a different measure than the last SQL turn.

    ``extend`` is same metric, new limit/order. Ranking by actual revenue after
    a count of open proposals is a new question, not a cosmetic SQL edit.
    """
    current = _normalize_metric_phrase(current_metric)
    if not current or not prior_metrics:
        return False
    for prior in prior_metrics:
        previous = _normalize_metric_phrase(prior)
        if not previous:
            continue
        if current == previous or current in previous or previous in current:
            return False
    return True

# ── Helpers ───────────────────────────────────────────────────────────────────

def _log_intent_csv(state: NLSQLState, *, structured_intent: dict | None = None, follow_up_type: str = "", clarification_source: str = "mini_explainer") -> None:
    """Log intent row once follow_up_type is known (mini_explainer)."""
    si = structured_intent or state.get("structured_intent") or {}
    append_intent_to_csv(
        query=state.get("query", ""),
        structured_intent=si,
        session_goal=state.get("session_goal", ""),
        follow_up_type=follow_up_type or state.get("follow_up_type", ""),
        clarification_source=clarification_source,
        clarification=si.get("clarification", ""),
    )


async def _respond(system: str, user_msg: str, fallback: str) -> str:
    """Lite LLM call with token streaming. Falls back to fallback string on error."""
    try:
        llm = get_llm_lite()
        full_text = ""
        async for chunk in llm.astream([
            {"role": "system", "content": system},
            {"role": "user",   "content": user_msg},
        ]):
            content = getattr(chunk, "content", "")
            if content:
                full_text += content
                await adispatch_custom_event("token", {"content": content})
        _log.info("[mini_explainer/_respond] response_length=%d", len(full_text))
        return full_text or fallback
    except Exception as exc:
        _log.warning("[mini_explainer/_respond] LLM failed: %s", exc)
        await adispatch_custom_event("token", {"content": fallback})
        return fallback


async def _fetch_instruction_block(state: NLSQLState, query: str) -> str:
    """Fetch admin-approved feedback instructions for a non-data query.

    Non-data replies are generated inline by this node and never enter the
    supervisor subgraph where ``feedback_node`` runs, so approved company-knowledge
    instructions would otherwise never reach them. This pulls the same
    feedback_instruction_{company} rules the company-info responder uses and
    formats them into a high-priority prompt block.

    Best-effort: returns "" on any failure so conversational replies never break.
    """
    company_code = state.get("company_code", "") or ""
    if not company_code or not (query or "").strip():
        return ""
    try:
        instructions = await fetch_approved_company_knowledge(
            query=query,
            company_code=company_code,
            connection_id=parse_connection_id(state.get("connection_id")),
        )
        block = format_approved_knowledge_block(instructions)
        _log.info(
            "[mini_explainer] non-data feedback instructions: fetched=%d injected=%s query=%r",
            len(instructions), bool(block), query[:80],
        )
        return block
    except Exception as exc:  # noqa: BLE001
        _log.warning("[mini_explainer] instruction fetch failed — skipping: %s", exc)
        return ""


def _apply_instruction_block(system_prompt: str, instruction_block: str) -> str:
    """Prepend approved-knowledge block to a system prompt with override guidance.

    The block is placed ABOVE the base system prompt (and any platform/KB docs it
    contains) so admin-approved feedback is the first and highest-priority source
    the LLM reads. It overrides generic phrasing and any conflicting KB content.
    """
    if not instruction_block:
        return system_prompt
    return (
        f"{instruction_block}\n\n"
        "The Approved Company Knowledge above is admin-verified and takes ABSOLUTE "
        "PRECEDENCE over everything that follows (including platform docs, company "
        "descriptions, and any other knowledge). If it answers the user's message, "
        "use it as the authoritative source instead of generic phrasing.\n\n"
        f"{system_prompt}"
    )


_NON_DATA_META_ROUTES = {"outofscope", "simple_greeting", "incontext"}
_GREETING_FALLBACK = (
    "Should I help you with order counts, comparing periods, or finding top contributors? "
    "You could try:\n"
    "- **How many orders do we have?**\n"
    "- **Show unpaid balance by customer.**"
)
_PHASE1_NON_DATA_SHAPES = frozenset({"greeting", "conversational"})
_PHASE1_DATA_SHAPES = frozenset({"new_data", "follow_up"})
_CLASSIFIER_NON_DATA = {
    "time_date", "conversational", "platform_help", "platform",
    "platform_query", "company", "company_query", "company_info", "learning",
}

# Used only as a last-resort "does this look like a metric request?" hint when
# both LLM signals are silent. Not used to override a conversational/greeting
# classification into a SQL route.
_DATA_KEYWORDS = {
    "how many", "total", "count", "show me", "give me", "list", "find",
    "number of", "get me", "fetch", "display",
    "what are", "how much", "sum", "average", "report", "breakdown",
    "revenue", "sales", "orders", "customers", "top", "best", "highest",
    "lowest", "trend", "by month", "by region", "by group", "last month",
    "this month", "this year", "last year", "last week", "this week",
    "wanna know", "want to know",
}
_NOT_DATA_RE = re.compile(
    r"\b("
    r"weather|forecast|temperature|how (do i|to)|"
    r"what data (do you|have you)|what (can|do) you (do|have)|"
    r"dashboard|create a dashboard"
    r")\b",
    re.I,
)
_INSIST_RE = re.compile(
    r"\b(you (find|look|search|get)|just (answer|tell|give)|give me|find (it|and)|do it)\b",
    re.I,
)
_DATA_NOUNS = (
    "revenue", "sales", "order", "customer", "job", "invoice", "vendor",
    "product", "logo", "client", "organisation", "organization", "amount",
)
_CHAT_SHAPES = frozenset({"greeting", "conversational", "platform"})


def _phase1_shape(state: dict) -> str:
    si = state.get("structured_intent") or {}
    return str(si.get("query_shape") or "").lower()


def is_phase1_data_shape(shape: str) -> bool:
    return str(shape or "").lower() in _PHASE1_DATA_SHAPES


def is_phase1_non_data_shape(shape: str) -> bool:
    return str(shape or "").lower() in _PHASE1_NON_DATA_SHAPES


def _has_data_noun(query: str, structured_intent: dict | None = None) -> bool:
    words = re.findall(r"[a-z]+", (query or "").lower())
    if any(
        w == noun or w.startswith(noun)
        for w in words
        for noun in _DATA_NOUNS
    ):
        return True
    si = structured_intent or {}
    for entity in si.get("key_entities") or []:
        text = str(entity or "").strip().lower()
        if len(text) >= 3:
            return True
    metric = str(si.get("metric") or "").strip().lower()
    return len(metric) >= 3


def _last_assistant_had_sql(chat_history: list) -> bool:
    for turn in reversed(chat_history or []):
        if turn.get("role") == "assistant":
            return bool((turn.get("_sql") or turn.get("sql") or "").strip())
    return False


def apply_session_and_shape(
    *,
    query: str,
    intent: str,
    is_data: bool,
    follow_up: str,
    state: dict,
    last_sql: str,
    nearby: bool,
    force_answer: bool,
) -> tuple[str, bool, str]:
    """Trust phase1 chat shapes and last-turn SQL. Never start SQL from weather/insist."""
    if last_sql and (nearby or force_answer):
        return "data_query", True, "refine"
    if not last_sql and not _has_data_noun(query, state.get("structured_intent")):
        shape = _phase1_shape(state)
        if shape in _PHASE1_DATA_SHAPES:
            return intent, is_data, follow_up
        if (
            shape in _CHAT_SHAPES
            or _NOT_DATA_RE.search(query or "")
            or _INSIST_RE.search(query or "")
        ):
            return "conversational", False, "new"
    return intent, is_data, follow_up

_CLEAR_GREETINGS = {
    "hi", "hello", "hey", "thanks", "thank you", "bye", "good morning",
    "good afternoon", "good evening", "ok", "okay", "sure", "yes", "no",
    "yep", "nope", "great", "awesome", "got it",
}

# Short thanks / ack phrases. Not yes/no — those can answer clarifications.
_SOCIAL_REPLY_PHRASES = {
    "thanks", "thank you", "thanks a lot", "thank you so much",
    "ok thanks", "okay thanks", "ok thank you", "okay thank you",
    "got it", "got it thanks", "cool", "cool thanks", "great",
    "awesome", "perfect", "cheers", "appreciate it", "thx", "ty",
}
_SOCIAL_REPLY_TOKENS = {
    "ok", "okay", "k", "thanks", "thank", "you", "thx", "ty",
    "got", "it", "cool", "great", "awesome", "perfect", "cheers",
    "appreciate",
}


def is_social_reply(query: str) -> bool:
    """True for thanks / got-it messages that must not re-run the data pipeline.

    Hi/hello stay on the greeting LLM so they can use name and time of day.
    Yes/no are excluded because they can answer clarifications.
    """
    normalized = " ".join((query or "").strip().lower().rstrip(".!?,;").split())
    if not normalized or normalized in {"yes", "no", "yep", "nope", "sure"}:
        return False
    if normalized in _SOCIAL_REPLY_PHRASES:
        return True
    words = normalized.split()
    if not words or len(words) > 4:
        return False
    return all(word in _SOCIAL_REPLY_TOKENS for word in words)


SOCIAL_REPLY_TEXT = (
    "You're welcome! If you want to look at that another way, just ask."
)


def _social_reply_state() -> dict:
    return {
        "intent_classification": {
            "intent": "conversational",
            "is_data_query": False,
            "is_meta": False,
            "is_conversational": True,
            "is_learning": False,
            "is_company_query": False,
            "is_platform_query": False,
            "follow_up_type": "new",
            "meta_route": "",
            "complexity": "simple",
            "needs_clarification": False,
        },
        "follow_up_type": "new",
        "final_response": SOCIAL_REPLY_TEXT,
        "response_mode": "meta",
        "response_type": "answer",
        "generated_sql": "",
        "query_result": [],
        "chart_spec": None,
        "claim_verification": {},
        "pending_open_question": None,
    }

# Words that commonly appear as preambles before a real data query.
# We strip these before checking for data keywords so "ok now tell me revenue"
# isn't dismissed as a greeting just because it starts with "ok".
_PREAMBLE_WORDS = {
    "ok", "okay", "so", "well", "alright", "right", "now", "no", "like",
    "basically", "actually", "you", "know", "i", "mean", "hey", "wait",
    "see", "listen", "tell", "wanna", "want",
}


def _strip_internal_tags(text: str) -> str:
    """Strip [Metrics]:, [SQL]:, [Tables]:, [Clarifications]: debug tag lines.

    These tags are injected into conv_ctx for sql_modifier / meta_agent which
    need them, but must be removed before conv_ctx is fed to conversational-facing
    prompts (GREETING_SYSTEM_PROMPT), ambiguity check, platform help) to prevent them
    leaking into user-visible responses.
    """
    import re as _re
    return _re.sub(
        r"^\s*\[(Metrics|SQL|Tables|Clarifications)\]:.*$",
        "",
        text,
        flags=_re.MULTILINE,
    ).strip()


def _looks_like_data_query(query: str) -> bool:
    """Return True if a non-data-classified query looks like it could be data-related.

    Used as a safety net in the 3h fallback to catch misclassified data queries
    before giving a conversational response. Strips leading preamble words before
    checking so queries like "ok now tell me revenue by region" are not dismissed
    as greetings just because they start with "ok".
    """
    q = query.strip().lower()
    words = q.split()

    # Short messages are almost certainly greetings — don't ask
    if len(words) <= 1:
        return False

    # If the ENTIRE query is a known greeting phrase, it's not data-related
    if q in _CLEAR_GREETINGS:
        return False

    # Strip leading preamble/filler words and check the remaining substance.
    # This handles "ok now tell me best org by revenue" — after stripping "ok now
    # tell me", the remaining text contains data keywords.
    stripped = list(words)
    while stripped and stripped[0] in _PREAMBLE_WORDS:
        stripped = stripped[1:]

    if not stripped:
        return False

    substance = " ".join(stripped)
    if _NOT_DATA_RE.search(substance):
        return False
    if _INSIST_RE.search(substance) and not any(noun in substance for noun in _DATA_NOUNS):
        return False

    padded = f" {substance} "
    for kw in _DATA_KEYWORDS:
        if f" {kw} " in padded:
            return True
    return False


def _is_time_window_question(question: str) -> bool:
    return is_time_window_clarification(question)


def _should_skip_clarification_question(question: str, query: str) -> bool:
    if should_suppress_defaultable_clarification(question, query):
        return True
    if query_has_time_scope(query) and _is_time_window_question(question):
        return True
    return False


async def _check_data_ambiguity(query: str, conv_ctx: str) -> tuple[bool, str]:
    """Lite LLM call to detect if a data query is underspecified.

    Returns (is_ambiguous, clarification_question).
    Only called for new data queries — skipped for follow-ups.
    """
    if query_has_time_scope(query):
        return False, ""
    import json as _json
    import re as _re
    try:
        llm = get_llm_lite()
        user_msg = f"Query: {query}\nConversation context (prior turns): {conv_ctx or 'none'}"
        response = await llm.ainvoke([
            {"role": "system", "content": AMBIGUITY_CHECK_SYSTEM_PROMPT},
            {"role": "user",   "content": user_msg},
        ])
        content = getattr(response, "content", "") or ""
        clean   = _re.sub(r"```[a-z]*", "", content).strip().strip("`")
        data    = _json.loads(clean)
        is_amb  = bool(data.get("is_ambiguous", False))
        # Support both old single-string and new list format
        questions = data.get("clarification_questions") or []
        if not questions:
            q_single = (data.get("clarification_question") or "").strip()
            questions = [q_single] if q_single else []
        questions = [q.strip() for q in questions if q and q.strip()][:3]
        question = "\n".join(f"{i+1}. {q}" for i, q in enumerate(questions)) if len(questions) > 1 else (questions[0] if questions else "")
        if is_amb and _should_skip_clarification_question(question, query):
            _log.info(
                "[mini_explainer/_check_data_ambiguity] skipping defaultable clarification for query=%r",
                query[:80],
            )
            return False, ""
        _log.info(
            "[mini_explainer/_check_data_ambiguity] query=%r is_ambiguous=%s questions=%d",
            query[:60], is_amb, len(questions),
        )
        return is_amb, question
    except Exception as exc:
        _log.warning("[mini_explainer/_check_data_ambiguity] failed — skipping: %s", exc)
        return False, ""


def _detect_tone(query: str) -> str:
    q = query.lower()
    if any(w in q for w in ["quick", "just", "fast", "briefly", "short"]):
        return "concise"
    if any(w in q for w in ["explain", "why", "how does", "detail", "elaborate"]):
        return "detailed"
    return "normal"


# ── Server-side target time computation ─────────────────────────────────────

async def _compute_target_location_time(
    query: str, source_dt: datetime, user_tz: str, conv_ctx: str = ""
) -> tuple[str | None, str | None]:
    """If query asks about time in a specific location, compute it server-side.

    Always calls structured LLM with conv_ctx to detect timezone queries
    (including follow-ups like "in london?" or "and tokyo?") and conversation
    history for disambiguation.

    Returns (target_time_str, location_name) or (None, None).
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
        _log.warning("[mini_explainer] target time computation failed: %s", exc)
        return None, None


# ── Main node ─────────────────────────────────────────────────────────────────

async def mini_explainer_node(state: NLSQLState, config: RunnableConfig = None) -> dict:
    query          = state.get("query", "")
    chat_history   = state.get("chat_history") or []
    user_name      = state.get("user_name", "") or ""
    user_localtime = state.get("user_localtime", "") or ""
    user_tz        = state.get("user_tz", "UTC") or "UTC"

    has_history = bool(chat_history)

    # ── Two-pass clarification: handle pending interrupt before classifier ──────
    pending_clarification = state.get("mini_explainer_pending_clarification")
    if pending_clarification and not state.get("bypass_interrupts"):
        ambiguity_question = pending_clarification.get("question", "Could you clarify what you're looking for?")
        _log.info("[mini_explainer] resuming pending clarification: question=%r", ambiguity_question[:120])
        
        answer = interrupt({
            "type":     "clarification",
            "question": ambiguity_question,
            "source":   "mini_explainer",
        })
        _log.info("[mini_explainer] clarification answer=%r", str(answer)[:100])
        
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification response received",
            {
                "original_query": query,
                "clarification_answer": str(answer),
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )
        
        existing_si = state.get("structured_intent") or {}
        clarification_pairs = list(state.get("clarification_pairs") or [])
        clarification_pairs.append({
            "question": ambiguity_question,
            "answer": str(answer),
        })
        si = {
            **existing_si,
            "clarification":     str(answer),
            "pre_clarification": True,
        }
        qa_note = f"Questions asked: {ambiguity_question}\nUser answered: {answer}"
        existing_notes = list(state.get("planner_clarification_notes") or [])
        updated_notes = existing_notes + [qa_note] if qa_note not in existing_notes else existing_notes

        # No mini_explainer_complete SSE — next step is phase1 intent refresh (analysis first).

        return {
            "structured_intent": si,
            "intent_needs_refresh": True,
            "clarification_pairs": clarification_pairs,
            "planner_clarification_notes": updated_notes,
            "mini_explainer_pending_clarification": None,
        }

    pending_intent = state.get("mini_explainer_pending_intent_clarification")
    if pending_intent and not state.get("bypass_interrupts"):
        _log.info("[mini_explainer] resuming pending intent clarification")
        answer = interrupt({
            "type":     "intent_clarification",
            "question": "Should I look this up in your data, or is this a general question?",
            "options":  ["Look it up in my data", "General question"],
            "source":   "mini_explainer",
        })
        answer_str = str(answer).strip().lower()
        _log.info("[mini_explainer] user intent answer=%r", answer_str)

        base = pending_intent.get("base") or {}
        classification = base.get("intent_classification") or {}
        follow_up = base.get("follow_up_type", "new")

        # User wants database lookup → route to supervisor
        if any(w in answer_str for w in [
            "data", "database", "look", "yes", "query", "sql",
            "look it up", "my data", "1",
        ]):
            _log.info("[mini_explainer] user chose data → supervisor")
            await adispatch_custom_event("mini_explainer_complete", {
                "route": "supervisor", "intent": "data_query_confirmed",
            })
            confirmed_base = {**base}
            confirmed_base["intent_classification"] = {
                **classification,
                "intent":        "data_query",
                "is_data_query": True,
            }
            confirmed_base["mini_explainer_pending_intent_clarification"] = None
            _log_intent_csv(state, follow_up_type=follow_up)
            return confirmed_base

        # User wants general response → fall through to conversational
        _log.info("[mini_explainer] user chose general → conversational response")
        
        exact_time = pending_intent.get("exact_time")
        user_name = pending_intent.get("user_name")
        conv_ctx = pending_intent.get("conv_ctx")
        has_history = pending_intent.get("has_history")
        query = pending_intent.get("query")
        intent = pending_intent.get("intent")
        
        time_of_day = pending_intent.get("time_of_day")
        if not time_of_day:
            try:
                _hour = datetime.fromisoformat(exact_time.split(" ")[0]).hour
                time_of_day = "morning" if _hour < 12 else "afternoon" if _hour < 17 else "evening"
            except Exception:
                time_of_day = "day"

        _log.info("[mini_explainer] non-data intent=%s — inline conversational response", intent)
        is_first = not has_history
        user_prompt = (
            f"User name: {user_name or '(unknown)'}\n"
            f"CURRENT TIME OF DAY: {time_of_day} [authoritative — use this exact salutation]\n"
            f"Exact user local time: {exact_time}\n"
            f"Is first interaction: {is_first}\n\n"
            f"Recent conversation context (oldest → newest):\n{conv_ctx or '[none]'}\n\n"
            f"User said: {query}"
        )
        response_text = await _respond(
            GREETING_SYSTEM_PROMPT,
            user_prompt,
            f"Good {time_of_day}. {_GREETING_FALLBACK}",
        )
        await adispatch_custom_event("mini_explainer_complete", {"route": "end", "intent": intent})
        _log_intent_csv(state, follow_up_type=follow_up)
        return {
            **base,
            "final_response": response_text,
            "response_mode": "meta",
            "response_type": "answer",
            "generated_sql": "",
            "query_result": [],
            "mini_explainer_pending_intent_clarification": None,
        }

    if is_social_reply(query):
        _log.info("[mini_explainer] social reply %r — skip data pipeline", query[:60])
        return _social_reply_state()

    # ── Skip detection — deterministic, before classifier ────────────────────
    # If the last user message in chat history was "skip", the current query
    # is always a fresh start regardless of what came before.
    _last_user_msg = ""
    for t in reversed(chat_history):
        if t.get("role") == "user":
            _last_user_msg = (t.get("content") or "").strip().lower()
            break
    prev_was_skip = _last_user_msg == "skip"
    _log.info(
        "[mini_explainer] skip_detection: last_user_msg=%r prev_was_skip=%s "
        "chat_history_turns=%d",
        _last_user_msg[:60], prev_was_skip, len(chat_history),
    )

    # Build conversation context for classifier from enriched chat_history
    conv_lines = []
    for t in chat_history:
        role = t.get("role", "?")
        content = t.get("content", "")
        conv_lines.append(f"{role}: {content}")
    conv_ctx = "\n".join(conv_lines)

    nav_context_block = (state.get("nav_context_block") or "").strip()
    if not nav_context_block:
        from nlsql.nav_context import build_nav_context_block

        nav_context_block = build_nav_context_block(
            state.get("viewing_context"),
            state.get("recent_views"),
        )
    if nav_context_block:
        conv_ctx = f"{nav_context_block}\n\n{conv_ctx}" if conv_ctx else nav_context_block
        _log.info(
            "[mini_explainer] nav_context injected (%d chars) viewing=%s recent=%d",
            len(nav_context_block),
            bool(state.get("viewing_context")),
            len(state.get("recent_views") or []),
        )

    # Log to memory_logs.txt
    try:
        from nlsql.agent_core.memory import log_memory_action
        log_memory_action(
            action_type="USE_BY_MINI_EXPLAINER",
            session_id=state.get("db_session_id") or 0,
            details={
                "query": query,
                "chat_history_length": len(chat_history),
                "conversation_context": conv_ctx,
            }
        )
    except Exception:
        pass

    # Exact local time from frontend headers — falls back to UTC if not provided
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

    # Compute time_of_day using parsed dt
    time_of_day = "day"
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
            pass

    _log.info(
        "[mini_explainer] ══ START ══ query=%r has_history=%s time=%s",
        query[:80], has_history, exact_time,
    )
    await adispatch_custom_event(
        "mini_explainer_start",
        {"message": "Reviewing conversation context...", "query": query[:80]},
    )

    # ── Step 1: Classify ──────────────────────────────────────────────────────
    intent             = "data_query"
    follow_up          = "new"
    meta_route         = ""
    complexity         = "simple"
    needs_clarification = False
    is_learning        = False
    extracted_rule     = ""
    learning_type      = "none"

    try:
        pending_open_question = state.get("pending_open_question")  # may be None
        decision = await unified_router_classifier(
            query=query,
            conversation_context=conv_ctx,
            has_session_history=has_history,
            user_name=user_name,
            time_of_day=exact_time,
            pending_open_question=pending_open_question,
            nav_context_block=nav_context_block,
        )
        intent              = getattr(decision, "intent", "data_query") or "data_query"
        follow_up           = getattr(decision, "follow_up_type", "new") or "new"
        meta_route          = getattr(decision, "meta_route", "") or ""
        complexity          = getattr(decision, "complexity", "simple") or "simple"
        needs_clarification = getattr(decision, "needs_clarification", False)
        is_learning         = getattr(decision, "is_learning", False)
        extracted_rule      = getattr(decision, "extracted_rule", "") or ""
        learning_type       = getattr(decision, "learning_type", "none") or "none"
        answers_pending_q   = getattr(decision, "answers_pending_question", False)

    # ── Skip override: previous user message was "skip" → always fresh start
        if prev_was_skip:
            follow_up = "new"
            needs_clarification = False
            answers_pending_q = False
            _log.info("[mini_explainer] prev_was_skip=True — forcing follow_up=new")

        # ── Dashboard creation override: new widget queries must generate fresh SQL
        is_dashboard_creation = state.get("is_dashboard_creation", False)
        if is_dashboard_creation:
            intent = "data_query"  # Force data path, bypass platform_help classification
            follow_up = "new"
            needs_clarification = False
            _log.info("[mini_explainer] dashboard_creation=True — forcing intent=data_query, follow_up=new")

        # ── Deterministic override: conversational is commonly misclassified for short
        # metric queries like "revenue by month" or "top products". Only override this
        # one intent — platform_help, company, learning, meta are reliably classified.
        if intent == "conversational" and (
            _looks_like_data_query(query) or _phase1_shape(state) in _PHASE1_DATA_SHAPES
        ):
            shape = _phase1_shape(state)
            if shape in _CHAT_SHAPES and not _has_data_noun(query, state.get("structured_intent")):
                _log.info("[mini_explainer] keeping conversational (phase1 shape=%s)", shape)
            else:
                _log.info(
                    "[mini_explainer] data-keyword override: classifier said %r → forcing data_query",
                    intent,
                )
                intent = "data_query"

        _log.info(
            "[mini_explainer] classifier: intent=%s follow_up=%s meta_route=%s "
            "complexity=%s needs_clarification=%s is_learning=%s answers_pending_q=%s",
            intent, follow_up, meta_route, complexity, needs_clarification, is_learning,
            answers_pending_q,
        )
    except Exception as exc:
        _log.warning("[mini_explainer] classifier failed — defaulting data_query: %s", exc)
        answers_pending_q = False

    # Two LLM signals already ran: phase1 query_shape and the router classifier.
    # Route from those, not from English keyword lists. When they disagree,
    # stay off the SQL path — do not invent a data query from phrasing.
    # Dashboard widget creation is an explicit data request from the UI.
    phase1_shape = str((state.get("structured_intent") or {}).get("query_shape") or "").lower()
    classifier_non_data = intent in _CLASSIFIER_NON_DATA or meta_route in _NON_DATA_META_ROUTES
    if state.get("is_dashboard_creation"):
        is_data = True
    elif phase1_shape in _PHASE1_NON_DATA_SHAPES:
        if intent in ("data_query", "informational"):
            intent = "conversational"
        is_data = False
        _log.info(
            "[mini_explainer] non-data from phase1 shape=%s intent=%s query=%r",
            phase1_shape, intent, query[:80],
        )
    elif phase1_shape in _PHASE1_DATA_SHAPES:
        is_data = True
        if intent == "conversational" or meta_route in _NON_DATA_META_ROUTES:
            intent = "data_query"
        _log.info(
            "[mini_explainer] data from phase1 shape=%s (classifier intent=%s meta_route=%s)",
            phase1_shape, intent, meta_route,
        )
    elif classifier_non_data:
        if intent in ("data_query", "informational"):
            intent = "conversational"
        is_data = False
        _log.info(
            "[mini_explainer] non-data from classifier: phase1=%s intent=%s meta_route=%s query=%r",
            phase1_shape, intent, meta_route, query[:80],
        )
    else:
        is_data = intent in ("data_query", "informational")

    if is_data and follow_up in ("refine", "extend"):
        current_metric = str((state.get("structured_intent") or {}).get("metric") or "")
        prior_metrics = prior_turn_metrics(state.get("chat_history") or [])
        if is_new_metric_versus_prior(current_metric, prior_metrics):
            _log.info(
                "[mini_explainer] metric changed (%r → %r) — forcing follow_up=new",
                prior_metrics, current_metric,
            )
            follow_up = "new"

    force_answer = wants_force_answer(query)
    last_sql = ""
    for turn in reversed(chat_history):
        if turn.get("role") == "assistant":
            last_sql = (turn.get("_sql") or turn.get("sql") or "").strip()
            if last_sql:
                break
    prev_is_data, prev_follow_up = is_data, follow_up
    intent, is_data, follow_up = apply_session_and_shape(
        query=query,
        intent=intent,
        is_data=is_data,
        follow_up=follow_up,
        state=state,
        last_sql=last_sql,
        nearby=is_nearby_follow_up(query),
        force_answer=force_answer,
    )
    if last_sql and follow_up == "refine" and prev_follow_up != "refine":
        _log.info("[mini_explainer] nearby/force follow-up → sql_modifier follow_up=refine")
    elif not last_sql and not is_data and prev_is_data:
        _log.info(
            "[mini_explainer] session/phase1 chat — not starting SQL shape=%s",
            _phase1_shape(state),
        )

    # ── Step 2: Build shared state fields ────────────────────────────────────
    response_style   = _detect_tone(query)
    user_tone        = "direct" if (is_data and len(query.split()) < 6) else "professional"
    greeting_context = "returning" if has_history else "first_visit"

    classification = {
        "intent":           intent,
        "is_data_query":    is_data,
        "is_meta":          intent == "meta" or meta_route in _META_ROUTES,
        "is_conversational": intent == "conversational",
        "is_learning":      is_learning,
        "is_company_query": intent in ("company", "company_query","company_info"),
        "is_platform_query": intent in ("platform", "platform_query","platform_help"),
        "follow_up_type":   follow_up,
        "meta_route":       meta_route,
        "complexity":       complexity,
        "needs_clarification": needs_clarification,
    }

    base = {
        "intent_classification": classification,
        "follow_up_type":        follow_up,
        "meta_route":            meta_route,
        "response_style":        response_style,
        "user_tone":             user_tone,
        "greeting_context":      greeting_context,
        "extracted_rule":        extracted_rule,
        "learning_type":         learning_type,
        "force_answer":          force_answer,
        "prior_sql":             last_sql or state.get("prior_sql") or "",
        "recovery_base_query":   last_data_user_query(chat_history, query) if force_answer else "",
    }

    _log.info(
        "[mini_explainer] base state built: is_data=%s follow_up=%s "
        "response_style=%s user_tone=%s",
        is_data, follow_up, response_style, user_tone,
    )

    # ── Step 3: Route ───────────────────────────────────────────────────────────

    # 3a-0. TOP PRIORITY: pending open question was just answered — resolve it
    # against the known metric/table context without going through sql_modifier's
    # "most recent SQL turn" fallback, which would attach it to an older query.
    pending_open_question = state.get("pending_open_question")
    if pending_open_question and answers_pending_q:
        _log.info(
            "[mini_explainer] pending_open_question resolved: question=%r query=%r — routing to supervisor",
            (pending_open_question.get("question") or "")[:120], query[:60],
        )
        # Bypass the ≤3-word cutoff guard: we know this is an answer, not an unrelated
        # short message.  Force follow_up="refine" so supervisor builds on prior state.
        follow_up = "refine"
        base["follow_up_type"] = follow_up
        base["intent_classification"] = {
            **classification,
            "intent":        "data_query",
            "is_data_query": True,
            "follow_up_type": follow_up,
        }
        answer_text = str(query or "").strip()
        # A substantive answer to the natural post-answer question is useful
        # organization knowledge.  Queue it for admin review; it is never
        # silently promoted into the governed semantic layer.
        if len(answer_text) >= 8 and answer_text.lower() not in {"yes", "no", "yes please", "no thanks"}:
            configurable = (config.get("configurable") or {}) if isinstance(config, dict) else {}
            try:
                from nlsql.learning_intent_capture import capture_pending_learning_intent

                source_query = str(pending_open_question.get("source_query") or query).strip()
                await capture_pending_learning_intent(
                    configurable.get("db"),
                    company_code=state.get("company_code", ""),
                    connection_id=state.get("connection_id"),
                    user_id=state.get("user_id"),
                    original_query=source_query,
                    extracted_rule=(
                        f"Business definition supplied by user for '{source_query}': {answer_text}"
                    ),
                    learning_type=str(pending_open_question.get("learning_type") or "business_rule"),
                    session_id=state.get("db_session_id"),
                    is_admin=False,
                )
            except Exception:
                _log.warning("[mini_explainer] pending business-definition capture failed", exc_info=True)
        await adispatch_custom_event("mini_explainer_complete", {
            "route": "supervisor", "intent": "data_query", "resolved_pending": True,
        })
        _log_intent_csv(state, follow_up_type=follow_up)
        return {
            **base,
            "pending_open_question": None,  # clear after resolution
        }

    # If there was a pending question but the user chose not to answer it,
    # clear the field and fall through to the normal routing branches.
    if pending_open_question and not answers_pending_q:
        _log.info(
            "[mini_explainer] pending_open_question not answered (user asked something new) — clearing",
        )
        base["pending_open_question"] = None

    # 3a. Meta routes that need prior data context → meta_agent
    if intent == "meta" or meta_route in _META_ROUTES:
        _log.info("[mini_explainer] meta_route=%s → meta_agent", meta_route)
        await adispatch_custom_event("mini_explainer_complete", {"route": "meta_agent", "intent": intent})
        _log_intent_csv(state, follow_up_type=follow_up)
        return base

    # 3b. Company queries → inline response using stored company profile
    if intent in ("company", "company_query", "company_info"):
        _log.info("[mini_explainer] company query — inline response")
        company_code = state.get("company_code", "")
        inline_result = await fetch_inline_instructions_traced(
            query, company_code, state.get("connection_id"),
        )
        _log.info(
            "[mini_explainer] branch=company inline_rules=%d skipped=%r",
            inline_result.get("count", 0), inline_result.get("skipped_reason") or "",
        )
        inline_rules = inline_result.get("formatted_block") or ""
        async with db_manager.SessionLocal() as db:
            response_text = await generate_company_info_response(
                db,
                company_code=company_code,
                query=query,
                connection_id=state.get("connection_id"),
            )
        await adispatch_custom_event("token", {"content": response_text})
        await adispatch_custom_event("mini_explainer_complete", {"route": "end", "intent": intent})
        _log_intent_csv(state, follow_up_type=follow_up)
        return {**base, "final_response": response_text, "response_mode": "meta",
                "response_type": "answer", "generated_sql": "", "query_result": []}

    # 3b-1. Data query but no usable connection (e.g. onboarding, pre-connection state)
    # → answer inline instead of routing to supervisor/sql_modifier, which need a
    # registered langchain_db and would otherwise fail confusingly deep in the pipeline.
    # Group chats with Spice/federation may still proceed when connection_error is set
    # only for a non-SQL member that was later re-anchored — but if group_id is present
    # and we somehow still have connection_error, prefer supervisor over soft refusal
    # so federated SQL can run.
    if is_data and state.get("connection_error") and not state.get("group_id"):
        catalog_src = str(state.get("catalog_source") or "")
        structure_ready = (
            catalog_src in {"jev_luna", "kb_chat", "metakb"}
            and not state.get("schema_explorer_blocked")
            and bool(state.get("connection_id"))
        )
        if structure_ready:
            _log.warning(
                "[mini_explainer] connection_error=%s but structure catalog=%s connection_id=%s "
                "— continuing to supervisor (transient pool failure)",
                state.get("connection_error"),
                catalog_src,
                state.get("connection_id"),
            )
        else:
            _log.info(
                "[mini_explainer] data query but no usable connection (%s) — asking user to connect a data source",
                state.get("connection_error"),
            )
            no_conn_response = await _respond(
                GREETING_SYSTEM_PROMPT,
                f"User asked a data question but no data source is connected yet: {query!r}. "
                "Briefly explain you can't run data queries until a data source is connected, "
                "and that you're happy to help with general questions in the meantime.",
                "I don't have a data source connected yet, so I can't run data queries. "
                "Once you connect a database or data source, I'll be able to answer that. "
                "In the meantime, feel free to ask me general questions.",
            )
            await adispatch_custom_event(
                "mini_explainer_complete",
                {"route": "end", "intent": "data_query_no_connection"},
            )
            _log_intent_csv(state, follow_up_type=follow_up)
            return {
                **base,
                "final_response": no_conn_response,
                "response_mode": "meta",
                "response_type": "answer",
                "generated_sql": "",
                "query_result": [],
            }

    if is_data and state.get("connection_error") and state.get("group_id"):
        _log.warning(
            "[mini_explainer] group_id=%s has connection_error=%s — continuing to supervisor "
            "(Spice / group schema card may still answer)",
            state.get("group_id"),
            state.get("connection_error"),
        )

    # 3c. Follow-up data query → sql_modifier (skip ambiguity check — context exists)
    if is_data and follow_up in ("refine", "extend", "repeat"):
        _log.info("[mini_explainer] follow-up data query follow_up=%s → sql_modifier", follow_up)
        await adispatch_custom_event("mini_explainer_complete", {
            "route": "sql_modifier", "follow_up": follow_up,
        })
        _log_intent_csv(state, follow_up_type=follow_up)
        return base

    # 3d. New data query — run ambiguity check before routing to supervisor
    if is_data:
        if state.get("bypass_interrupts"):
            needs_clarification = False
            ambiguity_question = ""
        else:
            _log.info("[mini_explainer] running ambiguity check for query=%r", query[:60])
            check_ambiguous, ambiguity_question = await _check_data_ambiguity(query, conv_ctx)
            needs_clarification = needs_clarification or check_ambiguous
            if needs_clarification and not check_ambiguous:
                _log.info("[mini_explainer] router flagged needs_clarification=True")

        if needs_clarification and _should_skip_clarification_question(ambiguity_question, query):
            _log.info("[mini_explainer] dropping defaultable clarification for query=%r", query[:80])
            needs_clarification = False
            ambiguity_question = ""

        if (
            needs_clarification
            and not (ambiguity_question or "").strip()
            and (
                is_simple_aggregate_count_query(query)
                or _looks_like_data_query(query)
                or _phase1_shape(state) in _PHASE1_DATA_SHAPES
            )
        ):
            _log.info(
                "[mini_explainer] dropping classifier-only generic clarification for query=%r",
                query[:80],
            )
            needs_clarification = False

        if needs_clarification:
            if not ambiguity_question:
                ambiguity_question = "Could you clarify what you're looking for?"
            _log.info(
                "[mini_explainer] ambiguous data query — storing pending clarification. question=%r",
                ambiguity_question[:100],
            )
            log_chat_history_debug(
                state.get("db_session_id") or 0,
                "Clarification required",
                {
                    "query": query,
                    "clarification_question": ambiguity_question,
                    "session_id": state.get("db_session_id"),
                    "conversation_id": f"sess_{state.get('db_session_id')}",
                    "state_id": id(state),
                },
            )
            # Store pending clarification in state and return
            return {
                **base,
                "mini_explainer_pending_clarification": {
                    "question": ambiguity_question,
                }
            }

        # No ambiguity — route straight to supervisor
        _log.info("[mini_explainer] new data query, no ambiguity → supervisor")
        _me_msg = "This looks like a data question — continuing to your database."
        await narrate_step("mini_explainer", _me_msg)
        await adispatch_custom_event(
            "mini_explainer_complete",
            {
                "route": "supervisor",
                "intent": intent,
                "message": _me_msg,
            },
        )
        _log_intent_csv(state, follow_up_type=follow_up)
        return base

    # 3f. Learning query → inline acknowledgement + queue for admin review
    if is_learning or intent == "learning":
        _log.info("[mini_explainer] learning query — inline response + capture pending")
        configurable = (config.get("configurable") or {}) if isinstance(config, dict) else {}
        db = configurable.get("db")
        is_admin = bool(configurable.get("is_admin", False))
        _log.info(
            "[mini_explainer] learning capture is_admin=%s extracted_rule=%r learning_type=%r db=%s",
            is_admin, (extracted_rule or "")[:120], learning_type, db is not None,
        )
        try:
            from nlsql.learning_intent_capture import capture_pending_learning_intent

            await capture_pending_learning_intent(
                db,
                company_code=state.get("company_code", ""),
                connection_id=state.get("connection_id"),
                user_id=state.get("user_id"),
                original_query=query,
                extracted_rule=extracted_rule,
                learning_type=learning_type,
                session_id=state.get("db_session_id"),
                is_admin=is_admin,
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[mini_explainer] learning intent capture failed: %s", exc)
        if is_admin:
            learning_prompt = f"Message: {query}\nRule: {extracted_rule or query}\nNote: This rule is now live immediately."
            learning_fallback = "Got it — I've noted that rule and it's now active for future queries."
        else:
            learning_prompt = f"Message: {query}\nRule: {extracted_rule or query}"
            learning_fallback = "Got it — I've noted that rule and it's pending admin review before I apply it to future queries."
        response_text = await _respond(
            MINI_EXPLAINER_LEARNING_CONFIRMATION_SYSTEM_PROMPT,
            learning_prompt,
            learning_fallback,
        )
        await adispatch_custom_event("mini_explainer_complete", {"route": "end", "intent": "learning"})
        _log_intent_csv(state, follow_up_type=follow_up)
        return {**base, "final_response": response_text, "response_mode": "meta",
                "response_type": "answer", "generated_sql": "", "query_result": []}

    # 3g. Platform query → inline explanation using full platform guide docs
    if intent in ("platform", "platform_query", "platform_help"):
        _log.info("[mini_explainer] platform query — inline response")
        # Strip internal debug tags before feeding conv_ctx into a conversational prompt
        clean_conv_ctx = _strip_internal_tags(conv_ctx)
        user_msg = (
            f"Recent conversation context:\n{clean_conv_ctx}\n\nQuestion: {query}"
            if clean_conv_ctx else query
        )
        instruction_block = await _fetch_instruction_block(state, query)
        response_text = await _respond(
            _apply_instruction_block(get_platform_help_system_prompt(), instruction_block),
            user_msg,
            "You can ask natural-language questions about your database and get SQL-backed answers, charts, and explanations.",
        )
        await adispatch_custom_event("mini_explainer_complete", {"route": "end", "intent": "platform"})
        _log_intent_csv(state, follow_up_type=follow_up)
        return {**base, "final_response": response_text, "response_mode": "meta",
                "response_type": "answer", "generated_sql": "", "query_result": []}

    # 3h. Everything else (greeting / conversational / out-of-scope)
    # Company-definition questions can be misclassified here (e.g. "whats an organisation");
    # route them through approved-knowledge retrieval before generic small-talk.
    if looks_like_company_info_query(query):
        _log.info("[mini_explainer] company-definition query misclassified as %s — using approved knowledge", intent)
        company_code = state.get("company_code", "")
        async with db_manager.SessionLocal() as db:
            response_text = await generate_company_info_response(
                db,
                company_code=company_code,
                query=query,
                connection_id=state.get("connection_id"),
            )
        await adispatch_custom_event("token", {"content": response_text})
        await adispatch_custom_event("mini_explainer_complete", {"route": "end", "intent": "company_info"})
        _log_intent_csv(state, follow_up_type=follow_up)
        return {**base, "final_response": response_text, "response_mode": "meta",
                "response_type": "answer", "generated_sql": "", "query_result": []}

    # Last resort: both LLM signals said non-data, but the user may still have
    # meant a metric. Ask — do not silently open the SQL pipeline. Require a
    # data noun so greetings and short chat are not treated as ambiguous.
    if (
        intent != "time_date"
        and meta_route not in _NON_DATA_META_ROUTES
        and phase1_shape not in _PHASE1_NON_DATA_SHAPES
        and _looks_like_data_query(query)
        and _has_data_noun(query, state.get("structured_intent"))
    ):
        _log.info(
            "[mini_explainer] all flags False but query looks data-related "
            "— asking user to clarify intent. query=%r intent=%s",
            query[:80], intent,
        )
        await adispatch_custom_event("mini_explainer_complete", {
            "route": "pending_user_intent", "intent": intent,
        })
        # Store pending intent clarification and return
        return {
            **base,
            "mini_explainer_pending_intent_clarification": {
                "base": base,
                "exact_time": exact_time,
                "time_of_day": time_of_day,
                "user_name": user_name,
                "conv_ctx": conv_ctx,
                "has_history": has_history,
                "query": query,
                "intent": intent,
            }
        }

    _log.info("[mini_explainer] non-data intent=%s — inline conversational response", intent)

    # Server-side target time for location-specific time/date queries
    target_time_str = None
    if dt is not None:
        target_time_str, _ = await _compute_target_location_time(query, dt, user_tz, conv_ctx)

    instruction_block = await _fetch_instruction_block(state, query)
    is_first = not has_history
    # Strip internal debug tags before the greeting/conversational prompt
    clean_conv_ctx = _strip_internal_tags(conv_ctx)
    prompt_parts = [
        f"User name: {user_name or '(unknown)'}",
        f"CURRENT TIME OF DAY: {time_of_day} [authoritative — use this exact salutation]",
        f"Exact user local time: {exact_time}",
    ]
    if target_time_str:
        prompt_parts.append(f"Target location time: {target_time_str}")
    prompt_parts.extend([
        f"Is first interaction: {is_first}",
        "",
        f"Recent conversation context (oldest → newest):\n{clean_conv_ctx or '[none]'}",
        "",
        f"User said: {query}",
    ])
    user_prompt = "\n".join(prompt_parts)
    response_text = await _respond(
        _apply_instruction_block(GREETING_SYSTEM_PROMPT, instruction_block),
        user_prompt,
        f"Good {time_of_day}. {_GREETING_FALLBACK}",
    )
    await adispatch_custom_event("mini_explainer_complete", {"route": "end", "intent": intent})
    _log_intent_csv(state, follow_up_type=follow_up)
    return {**base, "final_response": response_text, "response_mode": "meta",
            "response_type": "answer", "generated_sql": "", "query_result": []}
