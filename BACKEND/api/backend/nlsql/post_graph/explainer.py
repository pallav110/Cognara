"""explainer.py — Format-aware natural language response generator.

Detects the output format the user asked for (table, bullet list, step-by-step,
simple language, detailed paragraph, etc.) and dynamically builds the system
prompt so the response matches exactly what was requested — same data, different
presentation, like ChatGPT.

Format detection priority:
  1. Explicit keywords in the user's query ("as a table", "bullet points", etc.)
  2. response_style from state ("concise" | "normal" | "detailed")
  3. user_tone from state ("direct" | "professional" | "curious")
"""
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.prompts_v2 import EXPLAINER_BASE_RULES, EXPLAINER_FORMAT_INSTRUCTIONS
from nlsql.follow_ups import miss_message
from nlsql.presentation import fallback_caption, highlight_values, strip_markdown_tables
from nlsql.evidence_verifier import verify_claims
from nlsql.state import NLSQLState
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.post_graph.explainer")

# ── Marker used by the self-reporting pending-question mechanism ─────────────
# The LLM appends this marker at the very end of its response so the router
# can tell whether an open clarifying question was just asked.  The marker is
# stripped from the stream before it reaches the user.
_PENDING_MARKER_PREFIX = "<<PENDING_QUESTION:"
_PENDING_MARKER_YES    = "<<PENDING_QUESTION: yes>>"
_PENDING_MARKER_NO     = "<<PENDING_QUESTION: no>>"

# ── Base rules that always apply ──────────────────────────────────────────────
_BASE_RULES = """You are a data analyst explaining query results to a business user.

BASE RULES (always apply):
1. Answer the user's question directly using the actual numbers/data from the results.
2. Briefly mention which tables and filters were applied.
3. Note any important caveats (date range, specific filters).
4. Match the requested tone: direct=terse, professional=formal, curious=exploratory.
5. DO NOT repeat the SQL.
6. DO NOT use filler phrases like "Great question!" or "Certainly!".
7. DO NOT add disclaimers not supported by the data.

PENDING QUESTION SELF-REPORT (always include, always last line):
If your response ends by asking the user to choose or clarify something (e.g. asking
which breakdown, grouping, time period, or metric they want), append exactly:
<<PENDING_QUESTION: yes>>
If your response does NOT end with an open question directed at the user, append exactly:
<<PENDING_QUESTION: no>>
This marker is parsed by the system and must be the very last content you output.
Never explain the marker, never emit it mid-response.
"""

# ── Format instruction blocks ─────────────────────────────────────────────────
_FORMAT_INSTRUCTIONS: dict[str, str] = {
    "bullet": (
        "FORMAT: Use bullet points (- item). "
        "Each key finding gets its own bullet. "
        "Group related points under a short bold header if there are more than 5 bullets."
    ),
    "table": (
        "FORMAT: Present results as a Markdown table. "
        "Use | col | col | headers with a --- separator row. "
        "Add a 1-sentence summary below the table."
    ),
    "numbered": (
        "FORMAT: Use a numbered list (1. 2. 3. …). "
        "Each step or finding is a separate numbered item. "
        "Keep each item to one sentence."
    ),
    "step_by_step": (
        "FORMAT: Present the answer as clearly numbered steps. "
        "Each step should be actionable or factual. "
        "Label them Step 1, Step 2, etc."
    ),
    "simple": (
        "FORMAT: Use plain, simple language as if explaining to a non-technical person. "
        "Avoid jargon. Short sentences. No technical terms without explanation."
    ),
    "detailed": (
        "FORMAT: Write a full detailed paragraph (4-6 sentences). "
        "Include context, caveats, and explain what the numbers mean for the business."
    ),
    "summary": (
        "FORMAT: Write a brief 2-3 sentence summary. "
        "Lead with the most important finding. Be concise."
    ),
    "comparison": (
        "FORMAT: Structure the response as a comparison. "
        "Highlight differences and similarities between entities/values. "
        "Use a table or side-by-side format if helpful."
    ),
    "percentage": (
        "FORMAT: Include percentage breakdowns where applicable. "
        "Show both absolute values and percentages."
    ),
    "concise": (
        "FORMAT: 1-2 sentences maximum. "
        "Lead with the direct answer, nothing else."
    ),
}

# ── Keyword → format mapping ───────────────────────────────────────────────────
_FORMAT_PATTERNS: list[tuple[str, str]] = [
    (r"\b(bullet[s]?|bullet\s+point[s]?|as\s+a\s+list|in\s+a\s+list|list\s+format)\b",   "bullet"),
    (r"\b(in\s+a\s+table|as\s+a\s+table|tabular|table\s+format|markdown\s+table)\b",       "table"),
    (r"\b(step[\s-]by[\s-]step|step\s+by\s+step|walk\s+me\s+through|steps)\b",             "step_by_step"),
    (r"\b(numbered|numbered\s+list)\b",                                                      "numbered"),
    (r"\b(simply|simple\s+terms|plain\s+language|layman|easy\s+to\s+understand|simplif)\b", "simple"),
    (r"\b(in\s+detail|detailed|elaborate|explain\s+fully|full\s+explanation)\b",            "detailed"),
    (r"\b(summar[iy]|brief|briefly|quick\s+overview|tldr|tl;dr)\b",                         "summary"),
    (r"\b(compar[ei]|comparison|vs\.?|versus|side[\s-]by[\s-]side)\b",                     "comparison"),
    (r"\b(percent[age]?|proportion|share\s+of|breakdown)\b",                               "percentage"),
    (r"\b(concise|short\s+answer|one\s+line|one\s+sentence)\b",                            "concise"),
]


def _detect_format(query: str) -> str | None:
    """Return the first matching format key for the query, or None."""
    q_lower = query.lower()
    for pattern, fmt in _FORMAT_PATTERNS:
        if re.search(pattern, q_lower):
            _log.debug("[explainer/_detect_format] pattern=%r → format=%s", pattern, fmt)
            return fmt
    return None


def _build_system_prompt(
    detected_format: str | None,
    response_style: str,
    user_tone: str,
    *,
    visual: bool = False,
) -> str:
    """Compose system prompt from base rules + format instruction + style/tone."""
    parts = [EXPLAINER_BASE_RULES]

    if visual:
        parts.append(EXPLAINER_FORMAT_INSTRUCTIONS["caption"])
        _log.debug("[explainer/_build_system_prompt] visual layout — caption only")
    elif detected_format and detected_format in EXPLAINER_FORMAT_INSTRUCTIONS:
        parts.append(EXPLAINER_FORMAT_INSTRUCTIONS[detected_format])
        _log.debug("[explainer/_build_system_prompt] using detected_format=%s", detected_format)
    else:
        # Fall back to response_style
        style_map = {
            "concise":  EXPLAINER_FORMAT_INSTRUCTIONS["concise"],
            "detailed": EXPLAINER_FORMAT_INSTRUCTIONS["detailed"],
            "normal":   "FORMAT: 2-4 sentences. Direct answer first, then supporting detail.",
        }
        fallback = style_map.get(response_style, style_map["normal"])
        parts.append(fallback)
        _log.debug(
            "[explainer/_build_system_prompt] no detected_format — "
            "using response_style=%s", response_style,
        )

    tone_instruction = {
        "warm":         "TONE: Be warm, polite, and very easy to understand. Short sentences. One friendly beat is fine.",
        "direct":       "TONE: Be terse and direct. No pleasantries.",
        "professional": "TONE: Use formal, professional language.",
        "curious":      "TONE: Be conversational and exploratory. Show insight.",
    }.get(user_tone, "TONE: Be warm, polite, and clear.")
    parts.append(tone_instruction)

    return "\n\n".join(parts)


# ── Main node ─────────────────────────────────────────────────────────────────

async def explainer_node(state: NLSQLState) -> dict:
    query           = state.get("query", "")
    rows            = state.get("query_result") or []
    rows_count      = state.get("rows_count") or 0
    sql             = state.get("generated_sql", "")
    response_style  = state.get("response_style") or "normal"
    user_tone       = state.get("user_tone") or "warm"
    response_type   = state.get("response_type") or "answer"
    intent          = state.get("structured_intent") or {}
    execution_error = state.get("execution_error")
    chart_spec      = state.get("chart_spec") or {}
    grounded_tables = state.get("grounded_tables") or []

    _log.info(
        "[explainer] ══ START ══ query=%r rows=%d style=%s tone=%s "
        "execution_error=%s chart_type=%s",
        query[:80], rows_count, response_style, user_tone,
        bool(execution_error), chart_spec.get("type"),
    )

    await adispatch_custom_event("explainer_start", {"message": "Generating response..."})

    # ── Hard error path ───────────────────────────────────────────────────────
    if execution_error:
        msg = miss_message(
            query=query,
            is_error=True,
            error_text=str(execution_error),
            recovery_note=state.get("recovery_note") or "",
        )
        _log.warning("[explainer] execution_error path: %s", str(execution_error)[:120])
        await adispatch_custom_event("token", {"content": msg})
        return {"final_response": msg, "response_mode": "data"}

    # ── Join topology hard-fail (defense in depth) ──────────────────────────
    validation_errors = state.get("validation_errors") or []
    join_guardrail_blocked = state.get("join_guardrail_blocked")
    join_related = join_guardrail_blocked or any(
        "unapproved join" in e.lower()
        or "approved join paths" in e.lower()
        or "join topology" in e.lower()
        for e in validation_errors
    )
    if join_related:
        tables_str = ", ".join(grounded_tables) if grounded_tables else "the requested tables"
        msg = (
            f"I can't safely combine {tables_str} with the links we have approved. "
            "That is a data-relationship limit, not a missing number. "
            "Ask about one of those areas on its own, or pick a nearby option below."
        )
        _log.warning("[explainer] join_guardrail path: tables=%s", grounded_tables)
        await adispatch_custom_event("token", {"content": msg})
        return {"final_response": msg, "response_mode": "data"}

    if rows_count == 0:
        msg = miss_message(
            query=query,
            recovery_note=state.get("recovery_note") or "",
        )
        await adispatch_custom_event("token", {"content": msg})
        return {"final_response": msg, "response_mode": "data"}

    visual = response_type in ("table", "chart")

    # ── Detect requested format from query ────────────────────────────────────
    detected_format = _detect_format(query)
    _log.info(
        "[explainer] format detection: query=%r → detected_format=%s "
        "(response_style=%s user_tone=%s response_type=%s)",
        query[:80], detected_format, response_style, user_tone, response_type,
    )

    system_prompt = _build_system_prompt(
        detected_format, response_style, user_tone, visual=visual,
    )
    _log.debug("[explainer] system_prompt length=%d", len(system_prompt))

    # ── Build result sample ───────────────────────────────────────────────────
    sample_lines = []
    for row in (rows or [])[:10]:
        sample_lines.append(str(row))
    if rows_count > 10:
        sample_lines.append(f"... ({rows_count} total rows)")
    sample_str = "\n".join(sample_lines) if sample_lines else "(no results)"

    # ── Build chart context ───────────────────────────────────────────────────
    chart_ctx = ""
    if chart_spec and chart_spec.get("type") and chart_spec["type"] != "scalar":
        chart_ctx = (
            f"\nVisualization: {chart_spec.get('type')} chart "
            f"| x={chart_spec.get('x_axis')} | y={chart_spec.get('y_axis')}"
        )

    # ── Build user message ────────────────────────────────────────────────────
    caption_hint = (
        "A table or chart is shown separately. Write a short caption only. "
        "Do not reprint the rows.\n\n"
        if visual
        else ""
    )
    user_msg = (
        f"User asked: {query}\n\n"
        f"Results ({rows_count} rows):\n{sample_str}\n\n"
        f"Tables used: {', '.join(grounded_tables)}\n"
        f"Filters applied: {', '.join(intent.get('filters') or [])}\n"
        f"Time range: {intent.get('time_range', '')}\n"
        f"{chart_ctx}\n\n"
        f"{caption_hint}"
        f"Generate the response now."
    )

    _log.info(
        "[explainer] calling LLM: detected_format=%s rows=%d tables=%s",
        detected_format, rows_count, grounded_tables,
    )

    llm = get_llm()
    full_text = ""

    try:
        async for chunk in llm.astream([
            {"role": "system", "content": system_prompt},
            {"role": "user",   "content": user_msg},
        ]):
            content = getattr(chunk, "content", "")
            if content:
                full_text += content
    except Exception:
        _log.exception("[explainer] LLM caption failed; using fallback")
        full_text = ""

    # ── Parse the marker ─────────────────────────────────────────────────────
    pending_open_question = None
    marker_buf_upper = (full_text or "").upper()
    if _PENDING_MARKER_YES.upper() in marker_buf_upper:
        # Extract the question text — it's everything from the last non-empty line
        # before the marker that ends with a '?'.
        lines_before = full_text[:full_text.upper().rfind(_PENDING_MARKER_YES.upper())].rstrip()
        question_text = ""
        for line in reversed(lines_before.splitlines()):
            stripped = line.strip()
            if stripped and stripped.endswith("?"):
                question_text = stripped
                break
        if not question_text:
            # Fallback: last non-empty line regardless
            for line in reversed(lines_before.splitlines()):
                stripped = line.strip()
                if stripped:
                    question_text = stripped
                    break
        pending_open_question = {
            "question": question_text,
            "raw":      lines_before,
        }
        _log.info(
            "[explainer] pending_open_question detected: question=%r",
            question_text[:120],
        )
    else:
        _log.debug("[explainer] no pending_open_question (marker=no or absent)")

    # Strip the marker from the response that gets stored in DB / memory
    clean_response = full_text
    for marker in (_PENDING_MARKER_YES, _PENDING_MARKER_NO):
        clean_response = clean_response.replace(marker, "")
    clean_response = clean_response.rstrip()
    if visual or rows_count >= 2:
        clean_response = strip_markdown_tables(clean_response)
    if not clean_response:
        clean_response = fallback_caption(
            query=query,
            row_count=rows_count,
            col_count=len(rows[0]) if rows else 0,
            rows=rows,
            response_type=response_type,
        )
    recovery_note = (state.get("recovery_note") or "").strip()
    if recovery_note and recovery_note not in clean_response:
        clean_response = f"{recovery_note} {clean_response}".strip()
    clean_response, claim_verification = verify_claims(clean_response, rows)
    clean_response = highlight_values(clean_response, rows)
    if pending_open_question and pending_open_question["question"] not in clean_response:
        pending_open_question = None
    await adispatch_custom_event("token", {"content": clean_response})

    _log.info(
        "[explainer] ══ COMPLETE ══ response_length=%d detected_format=%s pending=%s",
        len(clean_response), detected_format, pending_open_question is not None,
    )
    await adispatch_custom_event("explainer_complete", {
        "detected_format":       detected_format,
        "response_style":        response_style,
        "response_length":       len(clean_response),
        "pending_open_question": pending_open_question is not None,
        "claim_verification":    claim_verification.get("status"),
    })

    return {
        "final_response":       clean_response,
        "response_mode":        "data",
        "pending_open_question": pending_open_question,
        "claim_verification":   claim_verification,
    }
