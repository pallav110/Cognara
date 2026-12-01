"""Time / timezone answers for catalog-direct non-data turns."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from nlsql.state import TimezoneExtraction
from services.llm_provider import get_llm_lite
from simple_nlsql.catalog_direct.turn_context import CatalogTurnContext

_log = logging.getLogger("simple_nlsql.catalog_direct.time_resolve")

_TIME_HISTORY_MARKERS = (
    "current time",
    "what is the time",
    "what's the time",
    "what time is it",
    "today is",
    "the time is",
    "timezone",
    "time zone",
)

_LOCATION_FOLLOWUP = re.compile(
    r"^(?:in|for|at|and)\s+([a-z][a-z\s\-']{0,40})\s*\??$",
    re.IGNORECASE,
)

_TIME_DATE_PHRASES = (
    "what is the time",
    "what's the time",
    "what time is it",
    "time now",
    "current time",
    "local time",
    "current date",
    "today's date",
    "what day is it",
    "what is today",
)


def _history_mentions_time(snippet: str) -> bool:
    s = (snippet or "").lower()
    return any(marker in s for marker in _TIME_HISTORY_MARKERS)


def is_time_location_followup(question: str, chat_history_snippet: str) -> bool:
    q = (question or "").strip()
    if not q or not _history_mentions_time(chat_history_snippet):
        return False
    if _LOCATION_FOLLOWUP.match(q):
        return True
    return bool(re.search(r"\btime\b.*\b(?:in|at|for)\b", q, re.IGNORECASE))


def is_catalog_time_question(question: str, chat_history_snippet: str = "") -> bool:
    from nlsql.agent_core.router import looks_like_outofscope_or_time

    q = (question or "").strip().lower()
    if looks_like_outofscope_or_time(question) or any(p in q for p in _TIME_DATE_PHRASES):
        return True
    return is_time_location_followup(question, chat_history_snippet)


def _parse_source_dt(user_localtime: str) -> datetime:
    if user_localtime:
        try:
            dt = datetime.fromisoformat(user_localtime.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            pass
    return datetime.now(timezone.utc)


def _local_time_answer(ctx: CatalogTurnContext) -> str:
    from nlsql.agent_core.router import format_offset, human_time_string

    offset_minutes = 0
    if ctx.user_tz:
        try:
            dt = _parse_source_dt(ctx.user_localtime)
            local = dt.astimezone(ZoneInfo(ctx.user_tz))
            if local.utcoffset() is not None:
                offset_minutes = int(-local.utcoffset().total_seconds() / 60)
        except Exception:
            pass
    return human_time_string(ctx.user_localtime, ctx.user_tz, offset_minutes)


async def _compute_target_location_time(
    query: str,
    source_dt: datetime,
    user_tz: str,
    conv_ctx: str,
) -> tuple[str | None, str | None]:
    try:
        extractor = get_llm_lite().with_structured_output(
            TimezoneExtraction, method="function_calling"
        )
        result = await extractor.ainvoke(
            [
                {
                    "role": "system",
                    "content": (
                        "Determine if the user is asking about the current time or date "
                        "in a specific location. Use conversation context for follow-ups "
                        "like 'in China', 'in London?', or 'and Tokyo?'.\n"
                        "If not a timezone query, set is_timezone_query to false."
                    ),
                },
                {"role": "user", "content": f"Context:\n{conv_ctx}\n\nQuery: {query}"},
            ]
        )
        if not result.is_timezone_query or not result.iana_timezone:
            return None, None
        target_dt = source_dt.astimezone(ZoneInfo(result.iana_timezone))
        try:
            time_part = target_dt.strftime("%-I:%M %p").lstrip("0")
        except ValueError:
            time_part = target_dt.strftime("%I:%M %p").lstrip("0")
        date_part = f"{target_dt.strftime('%B')} {target_dt.day}, {target_dt.year}"
        label = result.location_name or result.iana_timezone
        return f"{time_part} on {date_part}", label
    except Exception as exc:
        _log.warning("catalog time location extraction failed: %s", exc)
        return None, None


async def resolve_catalog_time_turn(ctx: CatalogTurnContext) -> str | None:
    if not is_catalog_time_question(ctx.question, ctx.chat_history_snippet):
        return None

    source_dt = _parse_source_dt(ctx.user_localtime)
    target_time, location = await _compute_target_location_time(
        ctx.question,
        source_dt,
        ctx.user_tz,
        ctx.chat_history_snippet,
    )
    if target_time and location:
        return f"In {location}, the local time is {target_time}."

    if is_time_location_followup(ctx.question, ctx.chat_history_snippet):
        return (
            "I couldn't resolve that location to a timezone. "
            "Try asking like “What time is it in Shanghai?”"
        )

    return _local_time_answer(ctx)
