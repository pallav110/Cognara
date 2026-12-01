"""Follow-up chips (business-aware) and empty-result recovery.

Chips: connection question-bank first (Dharshan/Karan old NL-SQL path), then
LLM fallback with last answer + business context. Recovery helpers still walk
nearby date windows when the user says "try anything".
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

_log = logging.getLogger("nlsql.follow_ups")

_MAX_CHIPS = 3
_WEATHER_TRIVIA_RE = re.compile(
    r"\b(weather|forecast|temperature|sports?|news|trivia|what time is it)\b",
    re.I,
)

_FORCE_ANSWER_RE = re.compile(
    r"\b("
    r"try anything|try any thing|do whatever|do what you want|do wtv|"
    r"next nearest|nearest answer|just give me something|try again|"
    r"try another way|i don't care|idc|whatever works|any answer"
    r")\b",
    re.I,
)

# More specific phrases first.
_TIME_WINDOWS: list[tuple[str, tuple[str, ...], str]] = [
    ("last_7_days", ("last 7 days", "past 7 days", "last seven days"), "in the last 7 days"),
    ("last_30_days", ("last 30 days", "past 30 days"), "in the last 30 days"),
    ("this_week", ("this week",), "this week"),
    ("last_week", ("last week",), "last week"),
    ("this_month", ("this month",), "this month"),
    ("last_month", ("last month",), "last month"),
    ("this_year", ("this year", "ytd"), "this year"),
    ("last_year", ("last year",), "last year"),
    ("yesterday", ("yesterday",), "yesterday"),
    ("today", ("today", "todays"), "today"),
    ("all_time", ("all time", "all-time", "for all time", "lifetime"), "for all time"),
]

_WIDER: dict[str, list[str]] = {
    "today": ["yesterday", "last_7_days", "this_month"],
    "yesterday": ["last_7_days", "this_month", "this_year"],
    "this_week": ["last_week", "this_month", "this_year"],
    "last_week": ["this_month", "this_year", "all_time"],
    "last_7_days": ["this_month", "this_year", "all_time"],
    "last_30_days": ["this_year", "all_time"],
    "this_month": ["last_month", "this_year", "all_time"],
    "last_month": ["this_year", "all_time"],
    "this_year": ["last_year", "all_time"],
    "last_year": ["all_time"],
    "all_time": [],
}

_LABELS = {
    "today": "Today",
    "yesterday": "Yesterday",
    "this_week": "This week",
    "last_week": "Last week",
    "last_7_days": "Last 7 days",
    "last_30_days": "Last 30 days",
    "this_month": "This month",
    "last_month": "Last month",
    "this_year": "This year",
    "last_year": "Last year",
    "all_time": "All time",
}

_NEARBY_FOLLOW_UP = (
    "yesterday", "today", "this week", "this month", "this year",
    "last week", "last month", "last year", "last 7 days", "last 30 days",
    "all time", "by person", "by status", "by region", "by month",
    "as a table", "show more", "without the filter", "drop the filter",
)


def wants_force_answer(query: str) -> bool:
    return bool(_FORCE_ANSWER_RE.search(query or ""))


def last_data_user_query(chat_history: list | None, current_query: str) -> str:
    """Question to recover from — skip 'try anything' itself."""
    current = (current_query or "").strip()
    if current and not wants_force_answer(current):
        return current
    for turn in reversed(chat_history or []):
        if turn.get("role") != "user":
            continue
        text = (turn.get("content") or "").strip()
        if text and not wants_force_answer(text):
            return text
    return current


def is_nearby_follow_up(query: str) -> bool:
    """True when the message is a small tweak of the last data question.

    Chip taps like "this month" count. A full new question that only *mentions*
    a time window (e.g. "Who are the top salespeople this month?") does not.
    """
    text = (query or "").strip().lower()
    if not text:
        return False
    if wants_force_answer(text):
        return True
    words = text.split()
    if len(words) > 8:
        return False
    padded = f" {text} "
    if not any(f" {token} " in padded for token in _NEARBY_FOLLOW_UP):
        return False
    leftover = padded
    for token in sorted(_NEARBY_FOLLOW_UP, key=len, reverse=True):
        leftover = leftover.replace(f" {token} ", " ")
    leftover_words = leftover.split()
    return len(leftover_words) <= 3


def detect_time_window(query: str) -> Optional[str]:
    text = f" {(query or '').lower()} "
    for key, phrases, _label in _TIME_WINDOWS:
        for phrase in phrases:
            if f" {phrase} " in text or text.strip() == phrase:
                return key
    if re.search(r"\bever\b", query or "", re.I):
        return "all_time"
    return None


def _strip_time_phrases(query: str) -> str:
    text = query or ""
    for _key, phrases, _spoken in _TIME_WINDOWS:
        for phrase in phrases:
            text = re.sub(rf"\b{re.escape(phrase)}\b", " ", text, flags=re.I)
    text = re.sub(r"\bever\b", " ", text, flags=re.I)
    return " ".join(text.split())


def _spoken(key: str) -> str:
    for k, _phrases, spoken in _TIME_WINDOWS:
        if k == key:
            return spoken
    return _LABELS.get(key, key.replace("_", " "))


def rewrite_query_time(query: str, new_window: str) -> str:
    base = _strip_time_phrases(query) or (query or "").strip()
    return f"{base} {_spoken(new_window)}".strip()


def _chip(label: str, query: str, kind: str) -> dict[str, str]:
    return {"label": label, "query": query, "kind": kind}


def _short_label(text: str, limit: int = 56) -> str:
    t = " ".join((text or "").split())
    if len(t) <= limit:
        return t
    return t[: limit - 1].rstrip() + "…"


def _friendly_fields(columns: list[str] | None) -> list[str]:
    return [str(c).replace("_", " ").title() for c in (columns or [])[:8] if c]


def _strings_to_chips(
    suggestions: list[str],
    *,
    kind: str,
    exclude_query: str = "",
) -> list[dict[str, str]]:
    """Map plain suggestion strings to FE chip objects."""
    chips: list[dict[str, str]] = []
    seen: set[str] = set()
    exclude = (exclude_query or "").strip().lower()
    for raw in suggestions:
        q = (raw or "").strip()
        if not q:
            continue
        key = q.lower()
        if key == exclude or key in seen:
            continue
        if _WEATHER_TRIVIA_RE.search(q):
            continue
        seen.add(key)
        chips.append(_chip(_short_label(q), q, kind))
        if len(chips) >= _MAX_CHIPS:
            break
    return chips


async def _business_context_block(
    *,
    query: str,
    company_code: str,
    connection_id: int | None,
    db: Any = None,
) -> str:
    """Best-effort connection business rules for the LLM fallback prompt."""
    parts: list[str] = []
    company = (company_code or "").strip()
    if not company or connection_id is None:
        return ""

    if db is not None:
        try:
            from services.feedback_summary_service import get_connection_feedback_summary

            summary = await get_connection_feedback_summary(db, company, int(connection_id))
            text = (summary or {}).get("summary_text") or ""
            if text.strip():
                parts.append(f"Connection business rules summary:\n{text.strip()[:2000]}")
        except Exception as exc:  # noqa: BLE001
            _log.info("[follow_ups] feedback summary skipped: %s", exc)

    try:
        from nlsql.non_data_feedback.retrieval import (
            fetch_approved_company_knowledge,
            format_approved_knowledge_block,
            parse_connection_id,
        )

        instructions = await fetch_approved_company_knowledge(
            query=query or "business analytics",
            company_code=company,
            connection_id=parse_connection_id(connection_id),
        )
        block = format_approved_knowledge_block(instructions)
        if block:
            parts.append(block[:2000])
    except Exception as exc:  # noqa: BLE001
        _log.info("[follow_ups] approved knowledge skipped: %s", exc)

    return "\n\n".join(parts).strip()


_BANKED_PREFIX_RE = re.compile(
    r"^\s*(?:q(?:uestion)?\s*\d+[\.\)\:\-]|\#\s*\d+[\.\)\:\-])\s*",
    re.I,
)


def _sanitize_banked_question(text: str) -> str:
    """Strip benchmark-style labels (Q1., Question 2:) from banked chat strings."""
    q = " ".join((text or "").split())
    if not q:
        return ""
    return _BANKED_PREFIX_RE.sub("", q).strip()


def _normalize_for_compare(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


async def _paraphrase_banked_questions(
    *,
    query: str,
    candidates: list[str],
) -> list[str]:
    """Rewrite banked questions so UI never shows another session's exact wording.

    Same analytics intent; different phrasing. Returns [] on failure.
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    current = _normalize_for_compare(query)
    for raw in candidates:
        q = _sanitize_banked_question(raw)
        if not q:
            continue
        key = _normalize_for_compare(q)
        if not key or key == current or key in seen:
            continue
        seen.add(key)
        cleaned.append(q)
        if len(cleaned) >= _MAX_CHIPS:
            break
    if not cleaned:
        return []

    try:
        from services.llm_provider import get_llm_lite

        numbered = "\n".join(f"{i}. {q}" for i, q in enumerate(cleaned, 1))
        user_content = (
            "Rewrite each seed question below into a fresh analytics question "
            "with the SAME meaning but DIFFERENT wording.\n"
            "Rules:\n"
            "- Keep the same business intent and entities.\n"
            "- Do NOT copy the seed wording verbatim.\n"
            "- Do NOT use labels like Q1/Q2 or 'Question N'.\n"
            "- Do NOT repeat the user's current question.\n"
            "- Plain business language only.\n\n"
            f'User just asked: "{query}"\n'
            f"Seed questions:\n{numbered}\n\n"
            'Return ONLY minified JSON: {"suggestions": ["rewritten 1", "rewritten 2"]}'
        )
        llm = get_llm_lite()
        response = await llm.ainvoke(
            [
                {
                    "role": "system",
                    "content": (
                        "You paraphrase BI follow-up questions. Return only JSON. "
                        "Never echo seed text exactly."
                    ),
                },
                {"role": "user", "content": user_content},
            ]
        )
        text = (getattr(response, "content", None) or str(response) or "").strip()
        text = text.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(text)
        suggestions = parsed.get("suggestions", []) if isinstance(parsed, dict) else []
        if not isinstance(suggestions, list):
            return []

        out: list[str] = []
        out_seen: set[str] = set()
        seed_norms = {_normalize_for_compare(s) for s in cleaned}
        for raw in suggestions:
            q = _sanitize_banked_question(str(raw or ""))
            if not q:
                continue
            key = _normalize_for_compare(q)
            if not key or key == current or key in out_seen or key in seed_norms:
                continue
            out_seen.add(key)
            out.append(q)
            if len(out) >= _MAX_CHIPS:
                break
        return out
    except Exception as exc:  # noqa: BLE001
        _log.info("[follow_ups] paraphrase banked failed: %s", exc)
        return []


async def _rule_engine_chips(
    *,
    db: Any,
    company_code: str,
    connection_id: int,
    query: str,
    chart_title: str | None,
    columns: list[str] | None,
    kind: str,
) -> list[dict[str, str]]:
    """Reuse old NL-SQL suggest_followups (chat + training + feedback banks)."""
    try:
        from services.suggested_questions import suggest_followups

        found = await suggest_followups(
            db=db,
            company_code=company_code,
            connection_id=int(connection_id),
            last_question=query,
            chart_title=chart_title,
            columns=list(columns or []),
            n=2,
        )
        if not found:
            return []
        # Sanitize prefixes; caller paraphrases before display (no raw chat leak).
        cleaned = [_sanitize_banked_question(q) for q in found]
        return _strings_to_chips(cleaned, kind=kind, exclude_query=query)
    except Exception as exc:  # noqa: BLE001
        _log.info("[follow_ups] rule engine failed: %s", exc)
        return []


async def _llm_follow_up_chips(
    *,
    query: str,
    columns: list[str] | None,
    chart_title: str | None,
    answer_caption: str,
    is_chat: bool,
    has_sql: bool,
    business_context: str,
    kind: str,
) -> list[dict[str, str]]:
    """Dharshan-style LLM: concrete business analytics next questions."""
    try:
        from services.llm_provider import get_llm_lite

        fields = ", ".join(_friendly_fields(columns)) or "(none)"
        title = (chart_title or "").strip() or "(none)"
        caption = " ".join((answer_caption or "").split())[:400] or "(none)"
        ctx = (business_context or "").strip()[:2500] or "(none)"

        if is_chat or not has_sql:
            mode = (
                "The user just sent a greeting or non-data message. "
                "Suggest 2 or 3 short analytics questions they might ask next about "
                "THEIR business data for this connection. Do NOT suggest weather, "
                "time, sports, news, or generic 'what can you help with' chips."
            )
        else:
            mode = (
                "The user just got a data answer. Suggest 2 or 3 short follow-up "
                "analytics questions closely related to THAT question and result. "
                "Stay on the same topic (e.g. top product → by period, compare, "
                "related breakdown). Use plain business language — no underscores "
                "or raw SQL column names."
            )

        user_content = (
            f"{mode}\n\n"
            f'Last user message: "{query}"\n'
            f"Chart/title: {title}\n"
            f"Answer caption: {caption}\n"
            f"Data fields: {fields}\n"
            f"Business context:\n{ctx}\n\n"
            'Return ONLY minified JSON: {"suggestions": ["question 1", "question 2"]}'
        )
        llm = get_llm_lite()
        response = await llm.ainvoke(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a BI assistant. Return only JSON, no markdown. "
                        "Suggestions must be concrete analytics questions for this "
                        "connection's business."
                    ),
                },
                {"role": "user", "content": user_content},
            ]
        )
        text = (getattr(response, "content", None) or str(response) or "").strip()
        text = text.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(text)
        suggestions = parsed.get("suggestions", []) if isinstance(parsed, dict) else []
        if not isinstance(suggestions, list):
            return []
        return _strings_to_chips(
            [str(s) for s in suggestions],
            kind=kind,
            exclude_query=query,
        )
    except Exception as exc:  # noqa: BLE001
        _log.info("[follow_ups] llm chips failed: %s", exc)
        return []


async def suggest_follow_ups(
    *,
    query: str,
    row_count: int = 0,
    has_sql: bool = False,
    is_error: bool = False,
    is_chat: bool = False,
    sql: str = "",
    columns: list[str] | None = None,
    db: Any = None,
    company_code: str = "",
    connection_id: int | None = None,
    chart_title: str | None = None,
    answer_caption: str = "",
) -> list[dict[str, str]]:
    """Business-aware chips: rule engine → LLM. Empty list on failure (never nonsense defaults)."""
    query = (query or "").strip()
    if not query:
        return []

    if is_error or (has_sql and row_count <= 0):
        kind = "recover"
    elif has_sql:
        kind = "refine"
    else:
        kind = "new"

    company = (company_code or "").strip()
    conn_id: int | None = None
    if connection_id is not None:
        try:
            conn_id = int(connection_id)
        except (TypeError, ValueError):
            conn_id = None

    # 1) Connection question banks → paraphrase before display (no verbatim chat leak)
    if db is not None and company and conn_id:
        chips = await _rule_engine_chips(
            db=db,
            company_code=company,
            connection_id=conn_id,
            query=query,
            chart_title=chart_title,
            columns=columns,
            kind=kind,
        )
        if len(chips) >= 2:
            paraphrased = await _paraphrase_banked_questions(
                query=query,
                candidates=[c.get("query") or c.get("label") or "" for c in chips],
            )
            if paraphrased:
                rewritten = _strings_to_chips(
                    paraphrased, kind=kind, exclude_query=query,
                )
                if len(rewritten) >= 1:
                    _log.info(
                        "[follow_ups] served source=rule_engine_paraphrased "
                        "count=%d company=%s conn=%s",
                        len(rewritten), company, conn_id,
                    )
                    return rewritten[:_MAX_CHIPS]
            _log.info(
                "[follow_ups] banked paraphrase empty — falling through to LLM "
                "company=%s conn=%s",
                company, conn_id,
            )

    # 2) Dharshan-style LLM with business context
    business = await _business_context_block(
        query=query,
        company_code=company,
        connection_id=conn_id,
        db=db,
    )
    chips = await _llm_follow_up_chips(
        query=query,
        columns=columns,
        chart_title=chart_title,
        answer_caption=answer_caption,
        is_chat=is_chat,
        has_sql=has_sql,
        business_context=business,
        kind=kind,
    )
    if chips:
        _log.info(
            "[follow_ups] served source=llm_fallback count=%d company=%s conn=%s is_chat=%s",
            len(chips), company or None, conn_id, is_chat,
        )
        return chips[:_MAX_CHIPS]

    _log.info(
        "[follow_ups] served source=none count=0 company=%s conn=%s",
        company or None, conn_id,
    )
    return []


# Kept for tests / callers that still import the old name; now always empty.
def build_follow_ups(**_kwargs: Any) -> list[dict[str, str]]:
    """Deprecated mechanical chips — use suggest_follow_ups. Returns []."""
    return []


def format_follow_ups_into_response(
    content: str,
    chips: list[dict[str, str]] | None,
) -> str:
    """Append GPT-style next-question suggestions into the answer prose.

    Follow-ups live inside ``content`` / ``response``, not as a separate chip UI.
    """
    body = (content or "").rstrip()
    queries: list[str] = []
    seen: set[str] = set()
    for chip in chips or []:
        if not isinstance(chip, dict):
            continue
        q = (chip.get("query") or chip.get("label") or "").strip()
        if not q:
            continue
        key = q.lower()
        if key in seen:
            continue
        seen.add(key)
        queries.append(q)
        if len(queries) >= _MAX_CHIPS:
            break
    if not queries:
        return body

    # Avoid double-append if explainer already wrote a similar block.
    lower = body.lower()
    if (
        "should i help you" in lower
        or "would you like me to help" in lower
        or "you could also ask" in lower
        or "you might also ask" in lower
    ):
        return body

    lines = "\n".join(f"- {q}" for q in queries)
    block = f"Should I help you with any of these?\n{lines}"
    if not body:
        return block
    return f"{body}\n\n{block}"


def next_recovery_query(query: str, already_tried: list[str] | None = None) -> Optional[dict[str, str]]:
    """Next nearby time window to try. None if we have exhausted nearby options."""
    tried = set(already_tried or [])
    current = detect_time_window(query) or "today"
    for key in _WIDER.get(current, ["yesterday", "last_7_days", "this_month"]):
        if key in tried or key == current:
            continue
        return {
            "key": key,
            "query": rewrite_query_time(query, key),
            "note": f"I didn't find that for {_spoken(current)}. Closest I found is {_spoken(key)}.",
            "label": _LABELS[key],
        }
    # Last resort: all time, once.
    if "all_time" not in tried and current != "all_time":
        return {
            "key": "all_time",
            "query": rewrite_query_time(query, "all_time"),
            "note": "I still didn't find that in the nearby dates. Here's all time instead.",
            "label": "All time",
        }
    return None


def should_recover(state: dict[str, Any]) -> bool:
    if not state.get("force_answer"):
        return False
    if (state.get("rows_count") or 0) > 0:
        return False
    if (state.get("recovery_attempt") or 0) >= 3:
        return False
    base_query = state.get("recovery_base_query") or state.get("query") or ""
    return next_recovery_query(base_query, state.get("recovery_tried") or []) is not None


async def recovery_node(state: dict[str, Any]) -> dict[str, Any]:
    return apply_recovery_step(state) or {}


def apply_recovery_step(state: dict[str, Any]) -> Optional[dict[str, Any]]:
    if not should_recover(state):
        return None
    base_query = state.get("recovery_base_query") or state.get("query") or ""
    tried = list(state.get("recovery_tried") or [])
    nxt = next_recovery_query(base_query, tried)
    if not nxt:
        return None
    return {
        "query": nxt["query"],
        "prior_sql": (state.get("generated_sql") or state.get("prior_sql") or ""),
        "follow_up_type": "refine",
        "recovery_attempt": (state.get("recovery_attempt") or 0) + 1,
        "recovery_note": nxt["note"],
        "recovery_tried": tried + [nxt["key"]],
        "recovery_base_query": base_query,
        "query_result": [],
        "rows_count": 0,
        "final_response": "",
        "execution_error": None,
    }


def miss_message(
    *,
    query: str,
    is_error: bool = False,
    error_text: str = "",
    recovery_note: str = "",
) -> str:
    """Plain-English miss: why, then what we can try. Never a dead end."""
    if recovery_note:
        return recovery_note
    window = detect_time_window(query)
    when = _spoken(window) if window else "that request"
    if is_error:
        reason = (error_text or "the query could not run").strip()
        reason = reason.split("\n")[0][:180]
        return (
            f"I couldn't run that because {reason}. "
            "I can try a simpler version or a wider date range — pick one below."
        )
    return (
        f"I didn't find any rows for {when}. "
        "That usually means nothing matches that day or the filter is too tight. "
        "I can try a nearby date or a wider range — pick one below."
    )
