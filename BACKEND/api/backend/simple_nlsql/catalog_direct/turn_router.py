"""Non-data routing for catalog-direct SQL/Mongo chat (issue 1+3+5 partial)."""

from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass
from typing import Literal

from services.llm_provider import get_openai_llm, get_llm_lite
from simple_nlsql.catalog_direct.prompts import (
    CAPABILITY_SYSTEM_PROMPT,
    CONVERSATIONAL_VARIETY_APPEND,
    GREETING_SYSTEM_PROMPT,
    IDENTITY_SYSTEM_PROMPT,
    INFORMATIONAL_SYSTEM_PROMPT,
)
from simple_nlsql.catalog_direct.turn_context import CatalogTurnContext

_log = logging.getLogger("simple_nlsql.catalog_direct.turn_router")

NonDataKind = Literal[
    "conversational",
    "informational",
    "time_date",
    "simple_greeting",
    "platform_help",
]

_CATALOG_HELP_CAPABILITY = re.compile(
    r"""
    (?:
        \bwhat\s+can\s+you\s+do\b
        | \bwhat\s+(?:can|do)\s+you\s+help\b
        | \bwhat\s+are\s+your\s+capabilities\b
        | \bhow\s+can\s+you\s+help\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_CATALOG_IDENTITY = re.compile(
    r"""
    (?:
        \bwho\s+am\s+i\b
        | \bwho\s+built\s+you\b
        | \bwho\s+made\s+you\b
        | \bwhat\s+is\s+(?:the\s+name\s+of\s+)?this\s+product\b
        | \bwho\s+are\s+you\b
        | \bwhat\s+are\s+you\b
        | \bwhat(?:'s|\s+is)\s+your\s+name\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_IDENTITY_STYLE_HINTS = (
    "STYLE HINT: Warm professional paragraph, 2–3 sentences.",
    "STYLE HINT: One short sentence plus one clarifying sentence.",
    "STYLE HINT: Answer directly in the first sentence; add a friendly second sentence.",
    "STYLE HINT: Conversational, no bullet list.",
)

_INFORMATIONAL_STYLE_HINTS = (
    "STYLE HINT: Short paragraph then 2 markdown example questions.",
    "STYLE HINT: 3 sentences, no bullets.",
    "STYLE HINT: Group tables/collections by theme in one paragraph.",
)

_CONVERSATIONAL_STYLE_HINTS = (
    "STYLE HINT: 1–2 sentences only.",
    "STYLE HINT: Greeting plus one invite to ask a data question.",
    "STYLE HINT: Casual, no bullet list.",
)

_CAPABILITY_STYLE_HINTS = (
    "STYLE HINT: One short paragraph only — no bullets.",
    "STYLE HINT: Start with a direct answer to their wording, then one paragraph.",
    "STYLE HINT: Two short paragraphs; no bullet list.",
    "STYLE HINT: One sentence hook, then exactly 2 markdown bullet example questions.",
    "STYLE HINT: Casual tone; 3 markdown bullets with distinct example questions.",
    "STYLE HINT: Ask them what they are trying to learn, then suggest 2 example questions inline.",
)


@dataclass(frozen=True)
class CatalogNonDataResult:
    text: str
    kind: NonDataKind


def is_catalog_non_data_question(question: str, chat_history_snippet: str = "") -> bool:
    """True for help/capability, identity, time, informational, etc. (no SQL path)."""
    from simple_nlsql.catalog_direct.time_resolve import is_catalog_time_question

    if _classify_non_data_kind(question) is not None:
        return True
    return is_catalog_time_question(question, chat_history_snippet)


def _classify_non_data_kind(question: str) -> NonDataKind | None:
    from nlsql.agent_core.router import _regex_fast_pass_intent, looks_like_outofscope_or_time

    q = str(question or "").strip()
    if not q:
        return "simple_greeting"

    if looks_like_outofscope_or_time(q):
        return "time_date"

    if _CATALOG_HELP_CAPABILITY.search(q) or _CATALOG_IDENTITY.search(q):
        return "conversational"

    matched, intent = _regex_fast_pass_intent(q)
    if not matched:
        return None

    if intent in {
        "conversational_capabilities",
        "simple_greeting",
        "incontext_conversational",
        "outofscope",
    }:
        return "conversational"
    if intent == "informational":
        return "informational"
    if intent == "time_date":
        return "time_date"
    if intent == "platform_help":
        return "platform_help"
    return None


def _is_capability_question(question: str) -> bool:
    q = question.strip()
    if _CATALOG_HELP_CAPABILITY.search(q):
        return True
    from nlsql.agent_core.router import _regex_fast_pass_intent

    matched, intent = _regex_fast_pass_intent(q)
    return bool(matched and intent == "conversational_capabilities")


def _is_identity_question(question: str) -> bool:
    return bool(_CATALOG_IDENTITY.search(question.strip()))


async def _llm_answer_varied(system: str, user: str, fallback: str) -> str:
    """Non-data copy: temperature>0 so capability answers are not near-deterministic."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    for factory in (get_llm_lite, get_openai_llm):
        try:
            llm = factory().bind(temperature=1)
            response = await llm.ainvoke(messages)
            text = str(getattr(response, "content", None) or response).strip()
            if text:
                return text
        except Exception as exc:
            _log.warning("catalog_direct varied LLM failed (%s): %s", factory.__name__, exc)
    return fallback


def _scope_label(ctx: CatalogTurnContext) -> str:
    return "collections" if ctx.engine == "mongodb" else "tables"


def _spotlight_names(names: list[str], *, limit: int = 3) -> list[str]:
    cleaned = [str(n).strip() for n in names if str(n).strip()]
    if not cleaned:
        return []
    pool = list(cleaned)
    random.shuffle(pool)
    return pool[: min(limit, len(pool))]


def _build_capability_user_prompt(ctx: CatalogTurnContext) -> str:
    scope = _scope_label(ctx)
    names = [str(n).strip() for n in ctx.scope_names if str(n).strip()]
    spotlight = _spotlight_names(names)
    style = random.choice(_CAPABILITY_STYLE_HINTS)
    return f"""{style}
Variation id: {random.randint(10000, 99999)} (use only to avoid repeating yourself)

User name: {ctx.user_name or "(unknown)"}
Connection: {ctx.connection_label}
{scope} in catalog: {len(names)}
SPOTLIGHT NAMES (base example questions on these): {", ".join(spotlight) or "(none)"}

Recent chat — do not repeat phrasing from your prior assistant messages here:
{ctx.chat_history_snippet or "(none — treat as first capability question)"}

User asked: {ctx.question}"""


def _build_identity_user_prompt(ctx: CatalogTurnContext) -> str:
    style = random.choice(_IDENTITY_STYLE_HINTS)
    return f"""{style}
Variation id: {random.randint(10000, 99999)}

FACTS (use these; do not invent):
- Sign-in name: {ctx.user_name or "(not provided — say you only have their workspace session)"}
- Connection: {ctx.connection_label}
- Company code: {ctx.company_code or "(unknown)"}
- Product: Ally on Proactive AI

Recent chat — do not repeat your prior wording:
{ctx.chat_history_snippet or "(none)"}

User asked: {ctx.question}"""


def _build_informational_user_prompt(ctx: CatalogTurnContext) -> str:
    scope = _scope_label(ctx)
    names = ctx.scope_names
    table_list = ", ".join(names[:15]) if names else f"(no {scope} in catalog)"
    has_more = len(names) > 15
    style = random.choice(_INFORMATIONAL_STYLE_HINTS)
    return f"""{style}
Variation id: {random.randint(10000, 99999)}

User question: {ctx.question}

Available {scope} ({len(names)} total):
{table_list}{" and more..." if has_more else ""}

Connection: {ctx.connection_label}
Company: {ctx.company_code or "(unknown)"}

KB context:
{ctx.kb_context_text or "(none)"}

Recent chat:
{ctx.chat_history_snippet or "(none)"}"""


async def try_resolve_non_data_turn(ctx: CatalogTurnContext) -> CatalogNonDataResult | None:
    """Return a text-only answer for non-data questions; None → run catalog planner/SQL."""
    from simple_nlsql.catalog_direct.time_resolve import resolve_catalog_time_turn

    time_text = await resolve_catalog_time_turn(ctx)
    if time_text is not None:
        return CatalogNonDataResult(text=time_text, kind="time_date")

    kind = _classify_non_data_kind(ctx.question)
    if kind is None:
        return None

    scope = _scope_label(ctx)
    names = ctx.scope_names
    table_list = ", ".join(names[:15]) if names else f"(no {scope} in catalog)"
    has_more = len(names) > 15

    if kind == "informational":
        user_content = _build_informational_user_prompt(ctx)
        fallback = (
            f"I can help you explore {len(names)} {scope} including {table_list}. "
            "Try asking for counts, trends, or top-N lists."
        )
        text = await _llm_answer_varied(INFORMATIONAL_SYSTEM_PROMPT, user_content, fallback)
        return CatalogNonDataResult(text=text, kind="informational")

    if _is_capability_question(ctx.question):
        user_prompt = _build_capability_user_prompt(ctx)
        fallback = (
            f"I can help with questions on {ctx.connection_label} — pick any "
            f"{scope} and ask for counts, trends, or top lists."
        )
        text = await _llm_answer_varied(CAPABILITY_SYSTEM_PROMPT, user_prompt, fallback)
        return CatalogNonDataResult(text=text, kind="conversational")

    if _is_identity_question(ctx.question):
        user_prompt = _build_identity_user_prompt(ctx)
        fallback = (
            f"You are signed in as {ctx.user_name}."
            if ctx.user_name
            else "You are signed in to this workspace."
        )
        text = await _llm_answer_varied(IDENTITY_SYSTEM_PROMPT, user_prompt, fallback)
        return CatalogNonDataResult(text=text, kind="conversational")

    style = random.choice(_CONVERSATIONAL_STYLE_HINTS)
    examples = ", ".join(_spotlight_names(names))
    user_prompt = f"""{style}
Variation id: {random.randint(10000, 99999)}

User name: {ctx.user_name or "(unknown)"}
Connection: {ctx.connection_label} ({scope})
Company: {ctx.company_code or "(unknown)"}
Exact user local time: {ctx.user_localtime or "(not provided)"}
User timezone: {ctx.user_tz or "(not provided)"}

Available {scope} ({len(names)}): {table_list}{" and more..." if has_more else ""}
Sample names for examples: {examples or "(none)"}

Recent chat (vary wording vs prior turns):
{ctx.chat_history_snippet or "(none)"}

User said: {ctx.question}"""
    fallback = (
        f"Hello{', ' + ctx.user_name if ctx.user_name else ''}! I'm Ally — I can help you analyze "
        f"your {scope} on {ctx.connection_label}. Ask a specific question about your data."
    )
    system = f"{GREETING_SYSTEM_PROMPT}\n\n{CONVERSATIONAL_VARIETY_APPEND}"
    text = await _llm_answer_varied(system, user_prompt, fallback)
    resolved_kind: NonDataKind = "platform_help" if kind == "platform_help" else "conversational"
    return CatalogNonDataResult(text=text, kind=resolved_kind)
