"""conflict_interrupt — pause when feedback hint disagrees with semantic grounding.

Raised when a table in hints.table_hints is valid in the DB but absent from
the semantic search results, meaning the stored rule and the vector search
point at different tables.

Presents user two choices:
  1. Use hint table  (trust the stored feedback rule)
  2. Use semantic table (trust vector search)

Clears grounding_conflict and updates hints so grounding re-runs cleanly.

Also handles the degenerate "all" case: when grounding found nothing at all
(no hint conflict, just empty results), asks the user to name a table directly.
When the solver returned structured ``commitment_choice`` options, resume maps
the answer onto one option, stores a durable ``resolved_commitments`` binding,
and writes ``table_hints`` / ``column_hints`` so grounding re-solves with
those as hard precommits.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from nlsql.clarification_answers import unwrap_clarification_answer
from nlsql.commitment.clarify_options import (
    commitment_clarification_signature,
    enrich_clarify_option,
)
from nlsql.commitment.identity import alnum_ident, catalog_ident
from nlsql.dimension_clarification import (
    build_dimension_clarification,
    select_dimension_clarification_option,
)
from nlsql.intent_refresh import refresh_intent_after_clarification
from nlsql.learning_intent_capture import (
    capture_pending_dimension_clarification,
    capture_pending_metric_clarification,
)
from nlsql.metric_clarification import (
    build_metric_clarification,
    select_metric_clarification_option,
)
from nlsql.state import NLSQLState
from nlsql.supervisor.clarification import (
    is_malformed_commitment_answer,
    match_choice_answer,
    resume_answer_text,
    unwrap_resume_answer,
)

_log = logging.getLogger("nlsql.supervisor.conflict_interrupt")

_SPLIT_TABLES = re.compile(r"[,;\n]|\band\b", re.IGNORECASE)
_UNSURE_RE = re.compile(
    r"\b("
    r"i don'?t know|i dont know|idk|dunno|no idea|not sure|"
    r"i have no (idea|clue)|no clue|beats me|you tell me|"
    r"how (am i|would i|do i|should i) (supposed to )?know|"
    r"you (choose|pick)|pick (one|for me)|whatever"
    r")\b",
    re.I,
)
_SHOW_TABLES_RE = re.compile(
    r"\b("
    r"(relevant|those|the) tables?|tables? (you|u) (found|have)|"
    r"which tables?|show (me )?(the )?tables?|what tables?|"
    r"tell me the (relevant )?tables?"
    r")\b",
    re.I,
)
_JOIN_RESUME_CODES = frozenset({
    "JOIN_PATH_NOT_FOUND",
    "INSUFFICIENT_SEMANTIC_EVIDENCE",
})
TERMINAL_INTERRUPT_CODES = frozenset({
    "UNRESOLVED_JOIN_PATH",
    "REPEATED_COMMITMENT_INTERRUPT",
    "MALFORMED_COMMITMENT_ANSWER",
})
_METRIC_EXPR_RE = re.compile(
    r"(?:SUM|AVG|COUNT)\s*\(\s*([A-Za-z_][\w]*)\.([A-Za-z_][\w]*)\s*\)",
    re.I,
)
_UNRESOLVED_JOIN_MESSAGE = (
    "Join path could not be resolved with the supplied table set. "
    "Provide different structured evidence or repair governed relationships."
)


def _is_unsure(answer: str) -> bool:
    return bool(_UNSURE_RE.search(answer or ""))


def _wants_tables(answer: str) -> bool:
    return bool(_SHOW_TABLES_RE.search(answer or ""))


def _claimed_tables(state: NLSQLState, failure: dict) -> list[str]:
    details = (failure or {}).get("details") or {}
    names: list[str] = []
    for group in (
        details.get("committed_tables"),
        details.get("candidate_tables"),
        state.get("ranked_grounded_tables"),
        state.get("grounded_tables"),
    ):
        for item in group or []:
            name = item.get("table") if isinstance(item, dict) else item
            name = str(name or "").strip()
            if name and name not in names:
                names.append(name)
    return names[:8]


def _only_real_tables(names: list[str], allowed: list[str]) -> list[str]:
    """Never persist prose ('I don't know') as a table hint."""
    allow = {}
    for table in allowed or []:
        actual = str(table).strip()
        if actual:
            allow[actual.lower()] = actual
    out: list[str] = []
    for name in names or []:
        key = str(name).strip().lower()
        if key in allow and allow[key] not in out:
            out.append(allow[key])
    return out


def _offer_question(tables: list[str]) -> str:
    listed = ", ".join(tables)
    return (
        "I can still help. I already found these sources — pick one: "
        f"{listed}. If you're not sure, say pick for me and I'll try the first one."
    )


def _plausible_table_names(answer: str, available_tables: list) -> list[str]:
    """Keep only tokens that look like real schema table names. Drop questions/sentences."""
    blob = (answer or "").strip()
    if not blob or not available_tables:
        return []
    avail = {}
    # Users type "order items" for order_items; compare relations, not spelling.
    avail_alnum: dict[str, str] = {}
    for name in available_tables:
        actual = str(name).strip()
        if actual:
            avail[actual.lower()] = actual
            alnum_key = alnum_ident(actual)
            if alnum_key:
                avail_alnum.setdefault(alnum_key, actual)
    if not avail:
        return []

    found: list[str] = []

    def _add(actual: str) -> None:
        if actual not in found:
            found.append(actual)

    for part in _SPLIT_TABLES.split(blob):
        token = part.strip().strip("`\"'")
        if not token:
            continue
        key = token.lower()
        if key in avail:
            _add(avail[key])
            continue
        alnum_key = alnum_ident(token)
        if alnum_key and alnum_key in avail_alnum:
            _add(avail_alnum[alnum_key])
            continue
        words = [w.strip("`\"'") for w in re.split(r"\s+", key) if w.strip("`\"'")]
        for word in words:
            if word in avail:
                _add(avail[word])

    if not found:
        lower = blob.lower()
        for key, actual in avail.items():
            if re.search(rf"\b{re.escape(key)}\b", lower):
                _add(actual)
    return found


def _qualified_option_label(option: dict) -> str:
    table = str(option.get("table") or "").strip()
    column = str(option.get("column") or "").strip()
    if table and column:
        return f"{table}.{column}"
    return table or column or str(option.get("value") or "").strip()


def _commitment_options(state: NLSQLState) -> tuple[str, list[dict]]:
    choice = state.get("commitment_choice") or {}
    failure = state.get("grounding_failure") or {}
    details = failure.get("details") if isinstance(failure, dict) else {}
    options = [
        enrich_clarify_option(item)
        for item in (
            list(choice.get("options") or [])
            or list((details or {}).get("options") or [])
        )
    ]
    slot_id = str(choice.get("slot_id") or "")
    if not slot_id:
        slot_id = next(
            (str(item.get("slot_id") or "") for item in options if item.get("slot_id")),
            "",
        )
    return slot_id, options


def _resolved_commitment_record(chosen: dict, slot_id: str) -> dict[str, Any]:
    canonical_slot = str(chosen.get("slot_id") or slot_id or "").strip()
    return {
        "option_id": chosen.get("option_id"),
        "slot_id": canonical_slot,
        "table": chosen.get("table"),
        "column": chosen.get("column"),
        "bind": chosen.get("bind", ""),
    }


def _apply_commitment_hints(hints: dict, chosen: dict) -> dict:
    table_hints = list(hints.get("table_hints") or [])
    column_hints = list(hints.get("column_hints") or [])
    chosen_table = str(chosen.get("table") or "").strip()
    chosen_column = str(chosen.get("column") or "").strip()
    if chosen_table and chosen_table not in table_hints:
        table_hints.append(chosen_table)
    if chosen_column and chosen_column not in column_hints:
        column_hints.append(chosen_column)
    hints = dict(hints)
    hints["table_hints"] = table_hints
    hints["column_hints"] = column_hints
    return hints


def _failure_payload(code: str, message: str, *, slot_id: str = "", answer: Any = None) -> dict:
    details: dict[str, Any] = {}
    if slot_id:
        details["slot_id"] = slot_id
    if answer is not None:
        details["answer"] = str(answer)[:200]
    return {
        "code": code,
        "message": message,
        "retryable": False,
        "details": details,
    }


def _terminal_join_failure(hints: dict, prior: dict, *, answer: Any = None) -> dict:
    message = _UNRESOLVED_JOIN_MESSAGE
    return {
        "hints": hints,
        "grounding_conflict": None,
        "grounding_failure": _failure_payload(
            "UNRESOLVED_JOIN_PATH",
            message,
            slot_id="",
            answer=answer,
        ),
        "commitment_choice": None,
        "grounding_resolution": prior,
        "final_response": message,
        "validation_errors": ["UNRESOLVED_JOIN_PATH"],
    }


def _required_table_keys(required_tables: list[str]) -> tuple[str, ...]:
    return tuple(sorted(catalog_ident(table) for table in required_tables if table))


def _parse_metric_resolution(answer: Any) -> dict | None:
    if isinstance(answer, dict) and str(answer.get("type") or "").strip() == "metric_resolution":
        return answer
    return None


def _metric_bindings_from_answer(answer: Any) -> list[dict[str, str]]:
    parsed = _parse_metric_resolution(answer)
    bindings: list[dict[str, str]] = []
    if parsed is not None:
        for item in parsed.get("bindings") or []:
            if not isinstance(item, dict):
                continue
            table = str(item.get("table") or "").strip()
            column = str(item.get("column") or "").strip()
            if table and column:
                bindings.append({"table": table, "column": column})
        return bindings
    text = unwrap_clarification_answer(answer)
    for match in _METRIC_EXPR_RE.finditer(text):
        bindings.append({"table": match.group(1), "column": match.group(2)})
    return bindings


def _slot_id_for_binding(column: str, uncovered_slot_ids: list[str]) -> str:
    col = column.lower()
    metric_ids = [sid for sid in uncovered_slot_ids if str(sid).startswith("metric:")]
    score_col = any(token in col for token in ("score", "rating", "star"))
    money_col = any(token in col for token in ("price", "payment", "revenue", "amount", "spend"))
    for slot_id in metric_ids:
        norm = str(slot_id).split(":", 1)[-1]
        if score_col and any(token in norm for token in ("score", "rating", "star")):
            return slot_id
        if money_col and any(
            token in norm
            for token in ("revenue", "sales", "price", "payment", "spend", "amount")
        ):
            return slot_id
    if len(metric_ids) == 1:
        return metric_ids[0]
    return ""


def _apply_metric_bindings(
    state: NLSQLState,
    hints: dict,
    bindings: list[dict[str, str]],
    failure: dict,
) -> dict:
    table_hints = list(hints.get("table_hints") or [])
    column_hints = list(hints.get("column_hints") or [])
    resolved = dict(state.get("resolved_commitments") or {})
    uncovered = list((failure.get("details") or {}).get("uncovered_slot_ids") or [])
    for binding in bindings:
        table = binding["table"]
        column = binding["column"]
        if table not in table_hints:
            table_hints.append(table)
        if column not in column_hints:
            column_hints.append(column)
        slot_id = _slot_id_for_binding(column, uncovered)
        if slot_id:
            resolved[slot_id] = {
                "option_id": f"{slot_id}::{table}.{column}",
                "slot_id": slot_id,
                "table": table,
                "column": column,
                "bind": "",
            }
    hints = dict(hints)
    hints["table_hints"] = table_hints
    hints["column_hints"] = column_hints
    _log.info("[conflict_interrupt] metric_resolution bindings=%r", bindings)
    return {
        "hints": hints,
        "resolved_commitments": resolved,
        "grounding_conflict": None,
        "grounding_failure": None,
        "commitment_choice": None,
    }


async def _apply_commitment_choice(
    state: NLSQLState,
    chosen: dict,
    slot_id: str,
    hints: dict,
) -> dict:
    hints = _apply_commitment_hints(hints, chosen)
    resolved = dict(state.get("resolved_commitments") or {})
    canonical_slot = str(chosen.get("slot_id") or slot_id or "").strip()
    if canonical_slot:
        resolved[canonical_slot] = _resolved_commitment_record(chosen, slot_id)
    chosen_table = str(chosen.get("table") or "").strip()
    chosen_column = str(chosen.get("column") or "").strip()
    _log.info(
        "[conflict_interrupt] commitment_choice slot=%r table=%r column=%r option_id=%r",
        canonical_slot,
        chosen_table,
        chosen_column,
        chosen.get("option_id"),
    )
    return {
        "hints": hints,
        "resolved_commitments": resolved,
        "grounding_conflict": None,
        "grounding_failure": None,
        "commitment_choice": None,
        "last_commitment_clarification_signature": None,
    }


def _parse_grounding_resolution(answer: Any) -> dict | None:
    if not isinstance(answer, dict):
        return None
    if str(answer.get("type") or "").strip() == "grounding_resolution":
        return answer
    if answer.get("required_tables"):
        return {
            "type": "grounding_resolution",
            "required_tables": answer.get("required_tables") or [],
            "selected_relationship_ids": answer.get("selected_relationship_ids") or [],
        }
    return None


def _grounding_resolution_signature(
    failure_code: str,
    required_tables: list[str],
) -> tuple[str, tuple[str, ...]]:
    return (
        str(failure_code or "").strip(),
        tuple(sorted(catalog_ident(table) for table in required_tables if table)),
    )


async def _request_clarification_choice(
    *,
    clarification: dict,
    source: str,
    failure_code: str,
    subject_key: str,
) -> tuple[Any, dict | None]:
    question = str(clarification["question"])
    options = [
        str(option.get("label") or "")
        for option in clarification.get("options") or []
        if option.get("label")
    ]
    payload = {
        "type": source,
        "question": question,
        "options": options,
        "source": source,
        "failure_code": failure_code,
        subject_key: clarification.get(subject_key),
    }
    await adispatch_custom_event("clarification_request", payload)
    answer = interrupt(payload)
    return answer, payload


def _invalid_clarification_result(
    state: NLSQLState,
    hints: dict,
    *,
    subject: str,
    answer: Any,
) -> dict:
    message = f"I could not match that {subject} choice to one of the available fields."
    return {
        "hints": hints,
        "grounding_conflict": None,
        "grounding_failure": _failure_payload(
            "MALFORMED_COMMITMENT_ANSWER",
            message,
            answer=unwrap_clarification_answer(answer),
        ),
        "commitment_choice": None,
        "final_response": message,
        "validation_errors": ["MALFORMED_COMMITMENT_ANSWER"],
    }


async def _handle_metric_clarification(
    state: NLSQLState,
    hints: dict,
    failure_code: str,
    config: RunnableConfig | None,
) -> dict | None:
    clarification = build_metric_clarification(state)
    if not clarification:
        return None
    answer, payload = await _request_clarification_choice(
        clarification=clarification,
        source="metric_clarification",
        failure_code=failure_code,
        subject_key="metric_name",
    )
    selected = select_metric_clarification_option(answer, clarification)
    if selected is None:
        retry_payload = {
            **payload,
            "question": "Please choose one of the listed metric meanings.",
        }
        await adispatch_custom_event("clarification_request", retry_payload)
        answer = interrupt(retry_payload)
        selected = select_metric_clarification_option(answer, clarification)
    if selected is None:
        return _invalid_clarification_result(
            state, hints, subject="metric", answer=answer
        )

    binding = dict(selected.get("binding") or {})
    chosen_label = str(selected.get("label") or "").strip()
    table = str(binding.get("table") or "")
    column = str(binding.get("column") or "")
    updated_hints = _apply_commitment_hints(hints, binding)
    clarification_pairs = list(state.get("clarification_pairs") or [])
    clarification_pairs.append({
        "question": str(clarification["question"]),
        "answer": chosen_label,
        "source": "metric_clarification",
    })
    intent_update = await refresh_intent_after_clarification(
        state,
        "metric_clarification",
        new_clarification=(
            f"For metric '{binding.get('metric_name')}', user selected "
            f"{chosen_label}: {binding.get('aggregation')} of {table}.{column}."
        ),
    )
    configurable = (config or {}).get("configurable") or {}
    proposal_id = await capture_pending_metric_clarification(
        configurable.get("db"),
        company_code=str(state.get("company_code") or ""),
        connection_id=state.get("connection_id"),
        user_id=state.get("user_id"),
        original_query=str(state.get("query") or ""),
        binding=binding,
        clarification_question=str(clarification["question"]),
        clarification_answer=chosen_label,
        session_id=state.get("db_session_id"),
    )
    _log.info(
        "[metric_clarification] metric=%r binding=%s proposal_id=%s",
        binding.get("metric_name"), binding, proposal_id,
    )
    return {
        "hints": updated_hints,
        "grounding_conflict": None,
        "grounding_failure": None,
        "commitment_choice": None,
        "runtime_metric_binding": binding,
        "clarification_pairs": clarification_pairs,
        "structured_intent": intent_update.get(
            "structured_intent", state.get("structured_intent")
        ),
        "session_goal": intent_update.get(
            "session_goal", state.get("session_goal", "")
        ),
    }


async def _handle_dimension_clarification(
    state: NLSQLState,
    hints: dict,
    failure_code: str,
    config: RunnableConfig | None,
) -> dict | None:
    clarification = build_dimension_clarification(state)
    if not clarification:
        return None
    answer, payload = await _request_clarification_choice(
        clarification=clarification,
        source="dimension_clarification",
        failure_code=failure_code,
        subject_key="dimension_name",
    )
    selected = select_dimension_clarification_option(answer, clarification)
    if selected is None:
        retry_payload = {
            **payload,
            "question": "Please choose one of the listed data fields.",
        }
        await adispatch_custom_event("clarification_request", retry_payload)
        answer = interrupt(retry_payload)
        selected = select_dimension_clarification_option(answer, clarification)
    if selected is None:
        return _invalid_clarification_result(
            state, hints, subject="breakdown", answer=answer
        )

    binding = dict(selected.get("binding") or {})
    chosen_label = str(selected.get("label") or "").strip()
    table = str(binding.get("table") or "")
    column = str(binding.get("column") or "")
    updated_hints = _apply_commitment_hints(hints, binding)
    clarification_pairs = list(state.get("clarification_pairs") or [])
    clarification_pairs.append({
        "question": str(clarification["question"]),
        "answer": chosen_label,
        "source": "dimension_clarification",
    })
    intent_update = await refresh_intent_after_clarification(
        state,
        "dimension_clarification",
        new_clarification=(
            f"For breakdown '{binding.get('dimension_name')}', user selected "
            f"{table}.{column}."
        ),
    )
    configurable = (config or {}).get("configurable") or {}
    proposal_id = await capture_pending_dimension_clarification(
        configurable.get("db"),
        company_code=str(state.get("company_code") or ""),
        connection_id=state.get("connection_id"),
        user_id=state.get("user_id"),
        original_query=str(state.get("query") or ""),
        binding=binding,
        clarification_question=str(clarification["question"]),
        clarification_answer=chosen_label,
        session_id=state.get("db_session_id"),
    )
    _log.info(
        "[dimension_clarification] dimension=%r binding=%s proposal_id=%s",
        binding.get("dimension_name"), binding, proposal_id,
    )
    return {
        "hints": updated_hints,
        "grounding_conflict": None,
        "grounding_failure": None,
        "commitment_choice": None,
        "runtime_dimension_bindings": [binding],
        "clarification_pairs": clarification_pairs,
        "structured_intent": intent_update.get(
            "structured_intent", state.get("structured_intent")
        ),
        "session_goal": intent_update.get(
            "session_goal", state.get("session_goal", "")
        ),
    }


async def _handle_grounding_empty(
    state: NLSQLState,
    hints: dict,
    failure: dict,
    config: RunnableConfig | None,
) -> dict:
    table_hints = list(hints.get("table_hints") or [])
    failure_code = str(failure.get("code") or "INSUFFICIENT_SEMANTIC_EVIDENCE")
    prior = state.get("grounding_resolution") or {}
    prior_tables = _required_table_keys(list(prior.get("required_tables") or []))
    if (
        failure_code in _JOIN_RESUME_CODES
        and prior_tables
        and prior.get("exclusive")
    ):
        _log.warning(
            "[conflict_interrupt] join resume already applied tables=%r code=%r",
            prior.get("required_tables"),
            failure_code,
        )
        return _terminal_join_failure(hints, prior)

    if failure_code == "AMBIGUOUS_METRIC":
        result = await _handle_metric_clarification(
            state, hints, failure_code, config
        )
        if result is not None:
            return result
    if failure_code == "COLUMN_NOT_FOUND":
        result = await _handle_dimension_clarification(
            state, hints, failure_code, config
        )
        if result is not None:
            return result

    question = str(failure.get("message") or (
        "I found possible data sources, but I need one more detail before I can generate safe SQL."
    ))
    found = _claimed_tables(state, failure)
    choices = found[:8]
    explicit_code = str(failure.get("code") or "").strip()
    special = explicit_code in _JOIN_RESUME_CODES or explicit_code in {
        "AMBIGUOUS_METRIC", "COLUMN_NOT_FOUND", "TABLE_NOT_FOUND",
    }
    if not choices and not special:
        _log.info("[conflict_interrupt] no claimed tables — terminal miss, not asking for a table name")
        return {
            "hints": hints,
            "grounding_conflict": None,
            "grounding_failure": None,
            "final_response": question,
            "response_mode": "data",
        }
    if choices:
        question = f"{question} Sources I found: {', '.join(found)}. Pick one, or say you don't know."
    await adispatch_custom_event("clarification_request", {
        "question": question,
        "source": "conflict_interrupt",
        "options": choices,
        "failure_code": failure_code,
    })
    answer = unwrap_resume_answer(interrupt({
        "type": "grounding_empty",
        "question": question,
        "options": choices,
        "source": "conflict_interrupt",
        "failure_code": failure_code,
    }))

    metric_bindings = _metric_bindings_from_answer(answer)
    if failure_code == "AMBIGUOUS_METRIC" and metric_bindings:
        return _apply_metric_bindings(state, hints, metric_bindings, failure)

    resolution = _parse_grounding_resolution(answer)
    if resolution is not None:
        required = [
            str(table).strip()
            for table in (resolution.get("required_tables") or [])
            if str(table).strip()
        ]
        new_tables = _required_table_keys(required)
        if new_tables and new_tables == prior_tables:
            _log.warning(
                "[conflict_interrupt] repeated grounding resolution with no new evidence "
                "failure_code=%r tables=%r",
                failure_code,
                required,
            )
            return _terminal_join_failure(hints, prior, answer=answer)
        for table in required:
            if table not in table_hints:
                table_hints.append(table)
        hints["table_hints"] = table_hints
        stored = {
            "required_tables": required,
            "failure_code": failure_code,
            "selected_relationship_ids": list(
                resolution.get("selected_relationship_ids") or []
            ),
            "exclusive": True,
        }
        _log.info(
            "[conflict_interrupt] grounding_resolution failure_code=%r tables=%r",
            failure_code,
            required,
        )
        return {
            "hints": hints,
            "grounding_resolution": stored,
            "grounding_conflict": None,
            "grounding_failure": None,
            "commitment_choice": None,
        }

    raw_answer = resume_answer_text(answer)
    if failure_code == "COLUMN_NOT_FOUND":
        column_hints = list(hints.get("column_hints") or [])
        if raw_answer and raw_answer not in column_hints:
            column_hints.append(raw_answer)
        hints["column_hints"] = column_hints
        intent_update = await refresh_intent_after_clarification(
            state,
            "dimension_clarification",
            new_clarification=f"User specified breakdown column: {raw_answer}",
        )
        return {
            "hints": hints,
            "grounding_conflict": None,
            "grounding_failure": None,
            "commitment_choice": None,
            "structured_intent": intent_update.get(
                "structured_intent", state.get("structured_intent")
            ),
            "session_goal": intent_update.get(
                "session_goal", state.get("session_goal", "")
            ),
        }
    available = list(state.get("available_tables") or [])
    named = (
        _plausible_table_names(raw_answer, available or choices)
        if (available or choices)
        else ([raw_answer] if raw_answer else [])
    )
    recovery_note = ""
    if not named and raw_answer and (
        _is_unsure(raw_answer) or _wants_tables(raw_answer) or (available and not named)
    ):
        if choices:
            retry_q = _offer_question(choices)
            await adispatch_custom_event("clarification_request", {
                "question": retry_q,
                "source": "conflict_interrupt",
                "options": choices,
            })
            answer = unwrap_resume_answer(interrupt({
                "type": "grounding_empty",
                "question": retry_q,
                "options": choices,
                "source": "conflict_interrupt",
            }))
            raw_answer = resume_answer_text(answer)
            named = _plausible_table_names(raw_answer, available or choices)
            if not named and raw_answer and (_is_unsure(raw_answer) or _wants_tables(raw_answer)):
                named = [choices[0]]
                recovery_note = f"You weren't sure, so I tried {named[0]}."
                _log.info("[conflict_interrupt] user unsure — trying %s", named[0])
        elif available:
            retry_q = (
                "That doesn't look like a database table name. "
                "Please enter the table name(s) to query."
            )
            await adispatch_custom_event("clarification_request", {
                "question": retry_q,
                "source": "conflict_interrupt",
                "options": [],
            })
            answer = unwrap_resume_answer(interrupt({
                "type": "grounding_empty",
                "question": retry_q,
                "options": [],
                "source": "conflict_interrupt",
            }))
            raw_answer = resume_answer_text(answer)
            named = _plausible_table_names(raw_answer, available)
    if not named and raw_answer and failure_code == "TABLE_NOT_FOUND":
        named = [raw_answer]
    named = _only_real_tables(named, available or choices)
    if named and found and named[0] in found and _is_unsure(raw_answer) and not recovery_note:
        recovery_note = f"You weren't sure, so I tried {named[0]}."

    replacement = ", ".join(named) if named else raw_answer
    prior_raw = str(prior.get("raw_answer") or "")
    if (
        failure_code in _JOIN_RESUME_CODES
        and replacement
        and replacement == prior_raw
    ):
        return _terminal_join_failure(hints, prior, answer=answer)

    available_keys = {str(table).strip().lower() for table in available if str(table).strip()}
    for name in named:
        if not name or name in table_hints:
            continue
        if failure_code == "TABLE_NOT_FOUND" or name.lower() in available_keys:
            table_hints.append(name)
    hints["table_hints"] = table_hints
    _log.info(
        "[conflict_interrupt] empty-resolved answer=%r tables=%s",
        raw_answer[:80], named,
    )
    intent_update = await refresh_intent_after_clarification(
        state,
        "conflict_interrupt",
        new_clarification=(
            f"User specified table: {replacement}"
            if named
            else f"User clarified {failure_code}: {raw_answer}"
            if raw_answer
            else ""
        ),
    )
    out = {
        "hints": hints,
        "grounding_conflict": None,
        "grounding_failure": None,
        "grounding_resolution": {
            "failure_code": failure_code,
            "raw_answer": replacement,
        },
        "structured_intent": intent_update.get(
            "structured_intent",
            state.get("structured_intent"),
        ),
        "session_goal": intent_update.get("session_goal", state.get("session_goal", "")),
    }
    if recovery_note:
        out["recovery_note"] = recovery_note
    return out


async def _handle_commitment_choice(state: NLSQLState) -> dict:
    conflict = state.get("grounding_conflict") or {}
    failure = state.get("grounding_failure") or {}
    hints = dict(state.get("hints") or {})
    slot_id, options = _commitment_options(state)
    signature = commitment_clarification_signature(slot_id, options)
    resolved = dict(state.get("resolved_commitments") or {})

    if slot_id and slot_id in resolved:
        chosen = match_choice_answer(resolved[slot_id], options)
        if chosen is not None:
            return await _apply_commitment_choice(state, chosen, slot_id, hints)
        return {
            "hints": hints,
            "grounding_conflict": None,
            "grounding_failure": _failure_payload(
                "REPEATED_COMMITMENT_INTERRUPT",
                (
                    "This schema choice was already resolved, but grounding raised "
                    "the same ambiguity again."
                ),
                slot_id=slot_id,
            ),
            "commitment_choice": None,
            "last_commitment_clarification_signature": signature,
            "final_response": (
                "This schema choice was already resolved, but grounding raised "
                "the same ambiguity again."
            ),
            "validation_errors": ["REPEATED_COMMITMENT_INTERRUPT"],
        }

    labels = [_qualified_option_label(option) for option in options]
    listed = "\n".join(
        f"{idx}. {label}" for idx, label in enumerate(labels, start=1) if label
    )
    question = str(failure.get("message") or (
        "I found more than one valid way to interpret this question. "
        "Please choose the intended business meaning."
    ))
    if listed:
        question = f"{question}\n{listed}"
    payload = {
        "type": "commitment_choice",
        "interrupt_type": "commitment_choice",
        "question": question,
        "options": options,
        "slot_id": slot_id,
        "source": "conflict_interrupt",
    }
    await adispatch_custom_event("clarification_request", payload)
    answer = interrupt(payload)
    normalized_answer = unwrap_resume_answer(answer)
    chosen = match_choice_answer(normalized_answer, options)
    kept_choice = {
        "slot_id": slot_id,
        "options": options,
    }
    if chosen is None:
        if is_malformed_commitment_answer(normalized_answer):
            _log.warning(
                "[conflict_interrupt] malformed commitment choice=%r",
                str(answer)[:120],
            )
            return {
                "hints": hints,
                "grounding_conflict": None,
                "grounding_failure": _failure_payload(
                    "MALFORMED_COMMITMENT_ANSWER",
                    (
                        "Resume answer must use a structured option_id or an "
                        "unambiguous table.column choice."
                    ),
                    slot_id=slot_id,
                    answer=normalized_answer,
                ),
                "commitment_choice": None,
                "last_commitment_clarification_signature": signature,
                "final_response": (
                    "Resume answer must use a structured option_id or an "
                    "unambiguous table.column choice."
                ),
                "validation_errors": ["MALFORMED_COMMITMENT_ANSWER"],
            }
        _log.info(
            "[conflict_interrupt] unrecognized commitment choice=%r; asking again",
            str(normalized_answer)[:80],
        )
        return {
            "hints": hints,
            "grounding_conflict": conflict,
            "grounding_failure": failure,
            "commitment_choice": kept_choice,
            "last_commitment_clarification_signature": signature,
        }

    return {
        **await _apply_commitment_choice(state, chosen, slot_id, hints),
        "last_commitment_clarification_signature": signature,
    }


async def conflict_interrupt_node(
    state: NLSQLState,
    config: RunnableConfig = None,
) -> dict:
    conflict = state.get("grounding_conflict") or {}
    failure = state.get("grounding_failure") or {}
    hints    = dict(state.get("hints") or {})

    entity         = conflict.get("entity", "?")
    hint_table     = conflict.get("hint_table") or ""
    semantic_table = conflict.get("semantic_table") or ""

    table_hints    = list(hints.get("table_hints") or [])
    exclude_tables = list(hints.get("exclude_tables") or [])

    # ── Degenerate case: empty resolved, no specific conflict ─────────────────
    if entity == "all" and not hint_table and not semantic_table:
        _, choice_options = _commitment_options(state)
        if choice_options:
            return await _handle_commitment_choice(state)
        return await _handle_grounding_empty(state, hints, failure, config)

    # ── Normal conflict: hint vs semantic ─────────────────────────────────────
    options  = [o for o in [hint_table, semantic_table] if o]
    question = (
        f"I found a conflict for '{entity}': "
        f"your saved settings suggest using the '{hint_table}' data, "
        f"but search results indicate '{semantic_table}' is more relevant. "
        f"Which source should I use?"
    )

    await adispatch_custom_event("clarification_request", {
        "question": question,
        "source":   "conflict_interrupt",
        "options":  options,
    })

    answer = unwrap_resume_answer(interrupt({
        "type":     "grounding_conflict",
        "question": question,
        "options":  options,
        "source":   "conflict_interrupt",
    }))

    chosen = resume_answer_text(answer)
    if _is_unsure(chosen) or _wants_tables(chosen):
        retry_q = _offer_question(options)
        await adispatch_custom_event("clarification_request", {
            "question": retry_q,
            "source":   "conflict_interrupt",
            "options":  options,
        })
        answer = unwrap_resume_answer(interrupt({
            "type":     "grounding_conflict",
            "question": retry_q,
            "options":  options,
            "source":   "conflict_interrupt",
        }))
        chosen = resume_answer_text(answer)
        if options and (_is_unsure(chosen) or _wants_tables(chosen) or chosen not in options):
            named = _plausible_table_names(chosen, options)
            chosen = named[0] if named else options[0]
    discarded = semantic_table if chosen == hint_table else hint_table

    # Winner stays in table_hints, loser excluded
    if hint_table in table_hints and hint_table != chosen:
        table_hints.remove(hint_table)
    if chosen and chosen not in table_hints and chosen in options:
        table_hints.append(chosen)
    if discarded and discarded not in exclude_tables:
        exclude_tables.append(discarded)

    hints["table_hints"]    = table_hints
    hints["exclude_tables"] = exclude_tables

    _log.info(
        "[conflict_interrupt] entity=%r chose=%r discarded=%r",
        entity, chosen, discarded,
    )
    intent_update = await refresh_intent_after_clarification(
        state,
        "conflict_interrupt",
        new_clarification=f"User chose data source '{chosen}' for '{entity}'",
    )
    return {
        "hints": hints,
        "grounding_conflict": None,
        "grounding_failure": None,
        "structured_intent": intent_update.get("structured_intent", state.get("structured_intent")),
        "session_goal": intent_update.get("session_goal", state.get("session_goal", "")),
    }
