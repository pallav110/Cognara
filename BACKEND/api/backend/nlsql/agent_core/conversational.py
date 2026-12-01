from __future__ import annotations

import json
import logging
import re
from typing import Literal, Optional

from datetime import datetime
from nlsql.agent_core.schemas import SessionDigest, StructuredTurnRef, TurnArtifact, KBUsed, ChartSpec, Clarification
from services.llm_provider import get_llm, get_llm_lite

_log = logging.getLogger("nlsql.agent_core.conversational")

ConversationRoute = Literal[
    "meta_explain",
    "meta_sql",
    "meta_chart",
    "followup_modify",
    "new_data_query",
]
ResponseMode = Literal["data", "meta", "chat_followup"]
ResponseStyle = Literal["concise", "normal", "detailed"]
UserTone = Literal["warm", "direct", "professional", "curious"]
FollowUpHint = Literal["refine", "extend", "repeat"]


def infer_response_style(query: str) -> ResponseStyle:
    text = (query or "").lower()
    if any(p in text for p in ("step by step", "walk me through", "exactly", "in detail", "detailed")):
        return "detailed"
    if any(p in text for p in ("briefly", "short", "simply", "quickly", "concise")):
        return "concise"
    return "normal"


def infer_user_tone(query: str) -> UserTone:
    text = (query or "").strip().lower()
    if any(p in text for p in ("just give", "just list", "only the", "raw data", "no commentary", "don't explain")):
        return "direct"
    if "?" in text or "walk me through" in text or re.search(r"\b(why|how|explain)\b", text):
        return "curious"
    if any(p in text for p in ("please", "could you", "would you", "can you")):
        return "professional"
    return "warm"


def _deterministic_route(query: str) -> ConversationRoute:
    text = " ".join((query or "").lower().split())

    meta_sql_patterns = (
        "what sql did you use",
        "show me the sql",
        "sql exactly",
        "what query did you run",
        "which sql",
        "show the query",
    )
    if any(p in text for p in meta_sql_patterns):
        return "meta_sql"

    meta_chart_patterns = (
        "why this chart",
        "why that chart",
        "how was this chart chosen",
        "how did you choose this chart",
        "why did you choose this chart",
    )
    if any(p in text for p in meta_chart_patterns):
        return "meta_chart"

    meta_explain_patterns = (
        "how did you get this output",
        "how did you get that output",
        "explain this simply",
        "explain that simply",
        "what changed from the previous query",
        "which tables did you join",
        "which joins did you use",
        "how did you know which joins to use",
        "why did you choose these tables",
        "how did you get this",
        "explain this output",
        "explain that output",
        "walk me through",
        "walk me thorough",
        "step by step process",
        "how did you get that result",
        "how did you get the result",
        "how did you arrive",
        "explain the process",
        "the step by step",
    )
    if any(p in text for p in meta_explain_patterns):
        return "meta_explain"

    followup_modify_patterns = (
        "filter that",
        "filter this",
        "change the grouping",
        "show by ",
        "group by ",
        "same question",
        "same query",
        "same result",
        "same thing",
        "last quarter",
        "last month",
        "last year",
        "instead",
    )
    if any(p in text for p in followup_modify_patterns):
        return "followup_modify"
    # Catch any "top N" or "bottom N" pattern (e.g. top 5, top 3, bottom 10)
    if re.search(r"\b(top|bottom)\s+\d+\b", text):
        return "followup_modify"

    # Short pronoun-based follow-ups that still obviously refer to prior work.
    if re.search(r"\b(explain|why|how)\b", text) and re.search(r"\b(this|that|those|it)\b", text):
        return "meta_explain"
    if re.search(r"\b(sql|query|joins?|tables?)\b", text) and re.search(r"\b(this|that|previous|last)\b", text):
        return "meta_sql"

    return "new_data_query"


def infer_follow_up_type(query: str, route: ConversationRoute) -> Optional[FollowUpHint]:
    if route != "followup_modify":
        return None

    text = " ".join((query or "").lower().split())

    refine_markers = (
        "last quarter",
        "this quarter",
        "last month",
        "this month",
        "last year",
        "this year",
        "today",
        "yesterday",
        "filter ",
        "only ",
        "exclude ",
        "include ",
        "between ",
    )
    if any(marker in text for marker in refine_markers):
        return "refine"

    extend_markers = (
        "same question",
        "same query",
        "same result",
        "same thing",
        "same for",
        "top ",
        "show by ",
        "group by ",
        "instead",
        "more results",
        "first ",
    )
    if any(marker in text for marker in extend_markers):
        return "extend"

    return "extend"


async def classify_follow_up_type_llm(
    query: str,
    session_digest: Optional["SessionDigest"],
) -> Optional[FollowUpHint]:
    """Use a lite LLM call to classify the user's query relative to prior turns.

    Returns:
        "repeat"  — same data request (rephrased or identical), no modification needed
        "refine"  — same base query but with changed filters/time range
        "extend"  — same base query but with changed limit/grouping/columns
        None      — unrelated new query (no reuse)

    Only called when session_digest has recent turns. Runs before the graph starts.
    """
    if not session_digest or not session_digest.recent_turns:
        return None

    # Build a concise summary of recent prior turns for the LLM
    prior_turns_text = ""
    for i, turn in enumerate(session_digest.recent_turns[:3]):
        if not turn.generated_sql:
            continue
        prior_turns_text += (
            f"[Turn {i+1}] Question: {turn.user_query}\n"
            f"  SQL snippet: {turn.generated_sql[:400]}\n"
        )

    if not prior_turns_text:
        return None

    system_prompt = (
        "You classify whether a new user message is reusing a prior SQL query from this session.\n"
        "Given the prior turns (with their questions and SQL) and the new user message, respond with exactly one JSON key:\n"
        '{"follow_up_type": "repeat|refine|extend|new"}\n\n'
        "Definitions:\n"
        "- repeat: The user is asking the SAME data question again (identical or trivially rephrased). "
        "No modification to the SQL is needed. Example: asking 'top 10 products last quarter' again.\n"
        "- refine: The user wants the same data but with DIFFERENT filters or time range. "
        "Example: 'show me last month instead' or 'filter by region X'.\n"
        "- extend: The user wants a SMALL structural change to the prior SQL — different limit, "
        "grouping, sorting, or added column. Example: 'show top 5 instead of top 10', 'group by region'.\n"
        "- new: The user is asking an unrelated or substantially different data question.\n\n"
        "Rules:\n"
        "- If the user points out a mistake, asks for correction, or provides instructions on how to "
        "change joins/tables/logic, classify as 'refine' (not repeat).\n"
        "- If the user just says 'same thing' or repeats the question verbatim, classify as 'repeat'.\n"
        "- When uncertain between repeat and extend, prefer 'extend' (safer — allows modification).\n"
        "- When uncertain between repeat and new, prefer 'new' (safer — always generates fresh SQL).\n"
        "- Only classify as 'repeat' when you are highly confident the user is asking for the exact same data as a prior turn.\n"
        "- Return ONLY the JSON object, nothing else."
    )

    user_prompt = (
        f"Prior turns in this session:\n{prior_turns_text}\n"
        f"New user message: {query}"
    )

    try:
        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0,
        )
        content = (response.content or "").strip()
        if content.startswith("```json"):
            content = content[7:-3].strip()
        elif content.startswith("```"):
            content = content[3:-3].strip()
        parsed = json.loads(content)
        result = parsed.get("follow_up_type", "new")
        _log.info("[classify_follow_up_type_llm] LLM returned follow_up_type=%s for query='%s'", result, query[:80])
        if result in ("repeat", "refine", "extend"):
            return result
    except Exception as exc:
        _log.warning("[classify_follow_up_type_llm] LLM call failed: %s", exc)
    return None


async def classify_conversation_route(
    query: str,
    *,
    conversation_context: str = "",
    has_session_history: bool = False,
) -> ConversationRoute:
    route = _deterministic_route(query)
    if route != "new_data_query":
        return route

    text = (query or "").strip().lower()
    if not has_session_history:
        return "new_data_query"

    if not any(token in text for token in ("this", "that", "previous", "last", "output", "sql", "chart", "query", "group", "filter", "walk me", "step by step", "process", "how did you", "result")):
        return "new_data_query"

    prompt = (
        "Classify the user's message into exactly one route.\n"
        "Return minified JSON: {\"route\":\"meta_explain|meta_sql|meta_chart|followup_modify|new_data_query\"}.\n"
        "Use meta_* only when the user is clearly asking about prior work already done in the session.\n"
        "Use followup_modify only when the user wants the prior data answer changed and that change likely needs new SQL.\n"
        "When uncertain, choose new_data_query."
    )
    try:
        response = await get_llm_lite().ainvoke(
            [
                {"role": "system", "content": prompt},
                {
                    "role": "user",
                    "content": (
                        f"Latest user message:\n{query}\n\n"
                        f"Recent conversation context:\n{conversation_context or '[none]'}"
                    ),
                },
            ],
            temperature=0,
        )
        content = (response.content or "").strip()
        if content.startswith("```json"):
            content = content[7:-3].strip()
        elif content.startswith("```"):
            content = content[3:-3].strip()
        parsed = json.loads(content)
        route = parsed.get("route", "new_data_query")
        if route in {"meta_explain", "meta_sql", "meta_chart", "followup_modify", "new_data_query"}:
            return route
    except Exception:
        pass
    return "new_data_query"


def route_to_response_mode(route: ConversationRoute) -> ResponseMode:
    if route.startswith("meta_"):
        return "meta"
    if route == "followup_modify":
        return "chat_followup"
    return "data"


def is_meta_route(route: str) -> bool:
    return route in {"meta_explain", "meta_sql", "meta_chart"}


def is_explainable_turn(turn: TurnArtifact) -> bool:
    if turn.outcome not in ("success", "clarified"):
        return False
    return bool(turn.generated_sql or turn.grounded_tables or turn.structured_intent)


def find_target_turn(
    session_digest: Optional[SessionDigest],
    *,
    meta_target_turn: Optional[int] = None,
) -> Optional[TurnArtifact]:
    if not session_digest:
        _log.info("[find_target_turn] session_digest is None/empty — no target turn")
        return None

    _log.info(
        "[find_target_turn] recent_turns=%d reusable_turns=%d older_structured=%d meta_target=%s",
        len(session_digest.recent_turns),
        len(session_digest.reusable_turns),
        len(session_digest.older_structured),
        meta_target_turn,
    )
    for i, t in enumerate(session_digest.recent_turns):
        _log.debug(
            "[find_target_turn] recent[%d] turn_index=%d outcome=%s has_sql=%s explainable=%s",
            i, t.turn_index, t.outcome, bool(t.generated_sql), is_explainable_turn(t),
        )

    if meta_target_turn is not None:
        for turn in session_digest.recent_turns:
            if turn.turn_index == meta_target_turn:
                return turn
        for turn in session_digest.reusable_turns:
            if turn.turn_index == meta_target_turn:
                return turn
        return None

    for turn in reversed(session_digest.recent_turns):
        if is_explainable_turn(turn):
            return turn
    for turn in reversed(session_digest.reusable_turns):
        if is_explainable_turn(turn):
            return turn
    _log.warning("[find_target_turn] No explainable turn found in session_digest")
    return None


def find_target_structured_ref(
    session_digest: Optional[SessionDigest],
    *,
    meta_target_turn: Optional[int] = None,
) -> Optional[StructuredTurnRef]:
    if not session_digest or meta_target_turn is None:
        return None
    for ref in session_digest.older_structured:
        if ref.turn_index == meta_target_turn:
            return ref
    return None


def build_turn_context(turn: TurnArtifact) -> str:
    intent = turn.structured_intent or {}
    kb = turn.kb_used

    lines = [
        f"- User question: {turn.user_query}",
        f"- Intent metric: {intent.get('metric', 'unknown')}",
        f"- Intent entities: {', '.join(intent.get('key_entities', [])) or 'none'}",
        f"- Filters: {', '.join(intent.get('filters', [])) or 'none'}",
        f"- Time range: {intent.get('time_range', '') or 'none'}",
        f"- Grounded tables: {', '.join(turn.grounded_tables) or 'none'}",
        f"- SQL generated: {turn.generated_sql or '(none)'}",
        f"- Final answer summary: {turn.final_response_summary or '(none)'}",
        f"- Why this metric: {turn.why_this_metric or '(not stored)'}",
        f"- Why these tables: {turn.why_these_tables or '(not stored)'}",
        f"- Why this chart: {turn.why_this_chart or '(not stored)'}",
        f"- Reasoning summary: {turn.user_visible_reasoning_summary or '(not stored)'}",
        f"- KB metrics used: {', '.join(kb.metrics) if kb else 'none'}",
        f"- Join paths used: {len(kb.joins) if kb else 0}",
        f"- Mandatory filters used: {len(kb.mandatory_filters) if kb else 0}",
    ]

    if turn.chart_spec:
        lines.append(
            f"- Chart produced: {turn.chart_spec.plot_type or 'chart'}"
            f" title={turn.chart_spec.title or '(untitled)'}"
            f" x={turn.chart_spec.x or '(none)'} y={turn.chart_spec.y or '(none)'}"
        )
    else:
        lines.append("- Chart produced: (none)")

    if turn.clarifications:
        clarif_text = "; ".join([f"Q: {c.question} -> A: {c.answer}" for c in turn.clarifications])
        lines.append(f"- Clarifications: {clarif_text}")
    else:
        lines.append("- Clarifications: (none)")

    return "\n".join(lines)


def build_ref_context(ref: StructuredTurnRef) -> str:
    return (
        f"- Metric: {ref.metric}\n"
        f"- Entities: {', '.join(ref.key_entities)}\n"
        f"- Tables: {', '.join(ref.tables)}\n"
        f"- SQL skeleton: {ref.sql_skeleton}\n"
        f"- Outcome: {ref.outcome}\n"
        "(Note: only structured memory is available for this older turn.)"
    )


def _should_use_full_model(
    query: str,
    *,
    response_style: ResponseStyle,
    context_size: int,
) -> bool:
    text = (query or "").lower()
    if response_style == "detailed":
        return True
    if "step by step" in text or "walk me through" in text or "exactly" in text:
        return True
    return context_size > 3500


def turn_dict_to_artifact(turn_dict: dict, index: int) -> TurnArtifact:
    """Map a serialized turn dictionary from the Redis trail to a TurnArtifact pydantic model."""
    clars = []
    for cl in turn_dict.get("clarifications") or []:
        clars.append(Clarification(
            question=cl.get("question") or cl.get("question_text") or "",
            answer=cl.get("answer") or ""
        ))
    
    chart_spec_dict = turn_dict.get("chart_spec") or {}
    chart_spec = ChartSpec(
        plot_type=chart_spec_dict.get("plot_type") or chart_spec_dict.get("type"),
        x=chart_spec_dict.get("x") or chart_spec_dict.get("x_axis"),
        y=chart_spec_dict.get("y") or chart_spec_dict.get("y_axis"),
        title=chart_spec_dict.get("title") or chart_spec_dict.get("chart_title"),
    )

    metrics_val = turn_dict.get("metrics") or []
    metrics = metrics_val if isinstance(metrics_val, list) else [metrics_val]

    return TurnArtifact(
        turn_index=index,
        timestamp=datetime.now(),
        user_query=turn_dict.get("user_query") or "",
        structured_intent=turn_dict.get("structured_intent") or {},
        grounded_tables=turn_dict.get("grounded_tables") or [],
        kb_used=KBUsed(metrics=metrics),
        generated_sql=turn_dict.get("generated_sql") or "",
        chart_spec=chart_spec,
        final_response_summary=turn_dict.get("agent_response") or "",
        clarifications=clars,
        outcome="success",
        follow_up_type=turn_dict.get("follow_up_type") or "new",
    )


async def get_session_digest_from_redis(session_id: int) -> SessionDigest:
    """Return an empty SessionDigest.

    Previously reconstructed a digest from the Redis messages trail.
    The messages_trail cache has been removed — the nlsql.agent_core path
    must supply session_digest directly. This stub is kept so call sites
    in generate_conversational_answer do not need changing.
    """
    _log.debug("[conversational] get_session_digest_from_redis: trail cache removed, returning empty digest")
    return SessionDigest(
        recent_turns=[],
        reusable_turns=[],
        older_structured=[],
        older_summary="",
    )


async def generate_conversational_answer(
    *,
    user_question: str,
    session_digest: Optional[SessionDigest],
    recent_chat_history: Optional[list[dict]] = None,
    meta_route: str = "",
    response_style: ResponseStyle = "normal",
    user_tone: UserTone = "professional",
    meta_target_turn: Optional[int] = None,
    db_session_id: Optional[int] = None,
) -> str:
    if not session_digest and db_session_id:
        try:
            session_digest = await get_session_digest_from_redis(db_session_id)
        except Exception as exc:
            _log.warning("[generate_conversational_answer] failed to rebuild digest from Redis: %s", exc)

    target_turn = find_target_turn(session_digest, meta_target_turn=meta_target_turn)
    target_ref = None if target_turn else find_target_structured_ref(
        session_digest, meta_target_turn=meta_target_turn
    )

    # Log to memory_logs.txt
    try:
        from nlsql.agent_core.memory import log_memory_action
        log_memory_action(
            action_type="USE_BY_CONVERSATIONAL_EXPLORER",
            session_id=db_session_id or 0,
            details={
                "user_question": user_question,
                "meta_route": meta_route,
                "meta_target_turn": meta_target_turn,
                "target_turn_found": {
                    "turn_index": target_turn.turn_index if target_turn else None,
                    "user_query": target_turn.user_query if target_turn else None,
                    "generated_sql": target_turn.generated_sql if target_turn else None,
                } if target_turn else None,
            }
        )
    except Exception:
        pass

    if not target_turn and not target_ref:
        _log.warning(
            "[generate_conversational_answer] No target turn or ref found — "
            "session_digest=%s, recent_turns=%d, reusable_turns=%d",
            bool(session_digest),
            len(session_digest.recent_turns) if session_digest else 0,
            len(session_digest.reusable_turns) if session_digest else 0,
        )
        return (
            "I don't have a prior data answer in this session to explain yet. "
            "Ask a data question first, and then I can walk you through how I got it."
        )

    recent_phrasing = "\n".join(
        f"{m.get('role', 'user')}: {str(m.get('content', ''))[:220]}"
        for m in (recent_chat_history or [])[-4:]
    ) or "[none]"

    grounded_context = build_turn_context(target_turn) if target_turn else build_ref_context(target_ref)
    turn_label = (
        f"turn {target_turn.turn_index}"
        if target_turn
        else f"turn {target_ref.turn_index}"  # type: ignore[union-attr]
    )
    route_hint = meta_route or "meta_explain"

    system_prompt = (
        "You are answering a user's question about prior work done in this BI session.\n"
        "Use only the grounded facts provided from stored session artifacts.\n"
        "Do NOT include any greetings, salutations, or pleasantries (e.g., \"Good afternoon\", \"Hello\", \"Hi\", name references) at the start of your response.\n"
        "Answer naturally and professionally, not as a rigid template.\n"
        "Match the user's requested depth and wording.\n"
        "Explain method first for 'how did you get this' style questions.\n"
        "Show SQL first only for SQL-first asks.\n"
        "Use steps only if the user explicitly asks for steps or a walkthrough.\n"
        "Do not invent hidden reasoning, tools, tables, filters, or charts that are not in the artifacts.\n"
        "Avoid stock headings unless they help answer the question."
    )
    user_prompt = (
        f"User question: {user_question}\n"
        f"Response route: {route_hint}\n"
        f"Requested style: {response_style}\n"
        f"User tone: {user_tone}\n"
        f"Target turn: {turn_label}\n\n"
        f"Recent user phrasing:\n{recent_phrasing}\n\n"
        f"Grounded facts:\n{grounded_context}\n\n"
        "Answer only with what is relevant to the user's question."
    )

    llm = get_llm() if _should_use_full_model(user_question, response_style=response_style, context_size=len(grounded_context)) else get_llm_lite()
    response = await llm.ainvoke(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
    )
    return (response.content or "").strip()
