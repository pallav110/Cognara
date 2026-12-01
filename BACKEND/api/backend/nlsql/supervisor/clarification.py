"""Centralized user-clarification handoff (arch: USER CLARIFICATION [handoff]).

Single entry point for every node that needs to pause and ask the user a
question. Wraps LangGraph's ``interrupt()`` so the SSE streaming layer and the
resume contract (``Command(resume=answer)``) stay consistent across phase1,
phase4, phase5 and any future caller.

Usage:
    answer = await request_clarification(
        question="Which region did you mean — EMEA or APAC?",
        source="phase4_context_validator",
        context={"gaps": gaps},
    )

The returned value is the user's resume answer (a string). Callers decide how
to fold it back into state (e.g. structured_intent["clarification"]).
"""
import json
import logging
import re
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt
from nlsql.agent_core.memory import log_chat_history_debug
from nlsql.commitment.clarify_options import enrich_clarify_option
from nlsql.commitment.identity import alnum_ident

_log = logging.getLogger("nlsql.supervisor.clarification")

_ORDINAL_WORDS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
}

# Envelopes nest at most answers → [ → {answer: → value; the bound stops cycles.
_MAX_UNWRAP_DEPTH = 6


def _parse_jsonish_resume(payload: Any) -> Any:
    """Parse client resume strings like ``'{"answers":[...]}'`` before unwrapping."""
    if not isinstance(payload, str):
        return payload
    text = payload.strip()
    if not text or text[0] not in "{[":
        return payload
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return payload


def unwrap_resume_answer(answer: Any) -> Any:
    """Peel the shared ``{"answers": [{"answer": ...}]}`` envelope off a resume payload.

    Clients resume every interrupt with the clarification-agent envelope, while
    commitment and grounding interrupts match against the bare choice. Payloads
    that are already bare (structured option dicts, plain strings) pass through.
    """
    payload = _parse_jsonish_resume(answer)
    for _ in range(_MAX_UNWRAP_DEPTH):
        if isinstance(payload, dict) and "answers" in payload:
            payload = payload.get("answers")
            continue
        if isinstance(payload, list):
            unwrapped = [unwrap_resume_answer(item) for item in payload]
            return unwrapped[0] if len(unwrapped) == 1 else unwrapped
        if isinstance(payload, dict) and "answer" in payload:
            payload = payload.get("answer")
            continue
        break
    return payload


def resume_answer_text(answer: Any) -> str:
    """Flatten a resume payload to the free-text answer users typed."""
    payload = unwrap_resume_answer(answer)
    if isinstance(payload, list):
        return ", ".join(
            text for text in (resume_answer_text(item) for item in payload) if text
        )
    if isinstance(payload, dict):
        for key in ("value", "table", "option_id"):
            text = str(payload.get(key) or "").strip()
            if text:
                return text
        return ""
    return str(payload or "").strip()


def is_malformed_commitment_answer(answer: Any) -> bool:
    """True when a resume payload looks like a broken structured choice."""
    answer = unwrap_resume_answer(answer)
    if isinstance(answer, dict):
        return not (
            str(answer.get("option_id") or "").strip()
            or str(answer.get("table") or "").strip()
            or str(answer.get("column") or "").strip()
            or str(answer.get("value") or "").strip()
        )
    text = str(answer or "").strip()
    if not text:
        return True
    if text.startswith("{") and ("'table'" in text or '"table"' in text):
        return True
    return False


def match_choice_answer(answer: str | dict | Any, options: list[dict] | None) -> dict | None:
    """Map a resume answer to one structured option, or None.

    Match order is case-insensitive and does not guess unmatched text:
    structured ``option_id`` (dict or string), full option dict, ``value``
    (phase5 candidates), ``table``, ``table.column``, unique ``column``,
    unique ``bind``, punctuation-insensitive table spellings, then 1-based
    position.
    """
    if not options:
        return None

    answer = unwrap_resume_answer(answer)
    normalized_options = [enrich_clarify_option(option) for option in options]

    if isinstance(answer, dict):
        option_id = str(answer.get("option_id") or "").strip()
        if option_id:
            for option in normalized_options:
                if str(option.get("option_id") or "").strip() == option_id:
                    return option
        table = str(answer.get("table") or "").strip().lower()
        column = str(answer.get("column") or "").strip().lower()
        if table and column:
            matches = [
                option
                for option in normalized_options
                if str(option.get("table") or "").strip().lower() == table
                and str(option.get("column") or "").strip().lower() == column
            ]
            if len(matches) == 1:
                return matches[0]
        if table and not column:
            matches = [
                option
                for option in normalized_options
                if str(option.get("table") or "").strip().lower() == table
            ]
            if len(matches) == 1:
                return matches[0]
        value = str(answer.get("value") or "").strip()
        if value:
            answer = value

    answer_norm = str(answer or "").strip().lower()
    if not answer_norm:
        return None

    for option in normalized_options:
        option_id = str(option.get("option_id") or "").strip()
        if option_id and option_id.lower() == answer_norm:
            return option

    for option in normalized_options:
        value = str(option.get("value") or "").strip()
        if value and value.lower() in answer_norm:
            return option

    for option in normalized_options:
        table = str(option.get("table") or "").strip()
        if table and table.lower() == answer_norm:
            return option

    for option in normalized_options:
        table = str(option.get("table") or "").strip()
        column = str(option.get("column") or "").strip()
        if table and column and f"{table}.{column}".lower() == answer_norm:
            return option

    column_hits = [
        option
        for option in normalized_options
        if str(option.get("column") or "").strip().lower() == answer_norm
    ]
    if len(column_hits) == 1:
        return column_hits[0]

    bind_hits = [
        option
        for option in normalized_options
        if str(option.get("bind") or "").strip().lower() == answer_norm
    ]
    if len(bind_hits) == 1:
        return bind_hits[0]

    # "order items" and "Order Items" name the same relation as order_items.
    answer_alnum = alnum_ident(answer_norm)
    if answer_alnum:
        alnum_hits = [
            option
            for option in normalized_options
            if alnum_ident(option.get("table")) == answer_alnum
        ]
        if len(alnum_hits) == 1:
            return alnum_hits[0]
        qualified_hits = [
            option
            for option in normalized_options
            if option.get("column")
            and alnum_ident(f"{option.get('table')}_{option.get('column')}")
            == answer_alnum
        ]
        if len(qualified_hits) == 1:
            return qualified_hits[0]

    return _match_positional_option(answer_norm, normalized_options)


def _match_positional_option(answer_norm: str, options: list[dict]) -> dict | None:
    # A serialized payload is a malformed choice, not an ordinal to scrape.
    if answer_norm.startswith("{") or answer_norm.startswith("["):
        return None
    if answer_norm.isdigit():
        idx = int(answer_norm)
        if 1 <= idx <= len(options):
            return options[idx - 1]
        return None
    for token in re.findall(r"[a-z0-9]+", answer_norm):
        if token.isdigit():
            idx = int(token)
            if 1 <= idx <= len(options):
                return options[idx - 1]
            return None
        if token in _ORDINAL_WORDS:
            idx = _ORDINAL_WORDS[token]
            if 1 <= idx <= len(options):
                return options[idx - 1]
            return None
    return None


async def request_clarification(question: str, source: str, context: dict | None = None) -> str:
    """Emit a clarification SSE event then interrupt the graph for a user answer."""
    if isinstance(context, dict) and context.get("bypass_interrupts"):
        _log.info("[clarification] bypass_interrupts is True, skipping clarification and returning empty string")
        return ""

    await adispatch_custom_event(
        "clarification_request",
        {"question": question, "source": source},
    )
    session_id = 0
    if isinstance(context, dict):
        session_id = int(context.get("db_session_id") or 0)
    log_chat_history_debug(
        session_id,
        "Clarification required",
        {
            "query": (context or {}).get("query", "") if isinstance(context, dict) else "",
            "clarification_question": question,
            "source": source,
            "session_id": session_id,
        },
    )
    answer = interrupt({
        "type": "clarification",
        "question": question,
        "source": source,
        "context": context or {},
    })
    log_chat_history_debug(
        session_id,
        "Clarification response received",
        {
            "original_query": (context or {}).get("query", "") if isinstance(context, dict) else "",
            "clarification_answer": str(answer),
            "source": source,
            "session_id": session_id,
        },
    )
    _log.info("[clarification] source=%s resumed with answer=%r", source, str(answer)[:120])
    return str(answer)
