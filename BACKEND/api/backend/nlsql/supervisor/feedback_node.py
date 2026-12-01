"""feedback_node — runs between phase1_breakdown and grounding.

Checks feedback collections before any KB retrieval or grounding happens:
  1. Searches for approved SQL records matching the current query.
  2. Searches for correction rules that apply to this query.
  3. LLM (lite) decides which of four outcomes applies:
       exact_match   → return approved SQL as-is → skip to validator
       filter_change → LLM adjusts approved SQL for new filters → skip to validator
       hints_only    → extract table/column/filter hints → grounding uses them
       no_match      → nothing found → flow continues unchanged

State written:
  early_sql        — set on exact_match or filter_change → supervisor routes to validator
  feedback_decision — one of the four strings above (observability)
  hints            — {table_hints, exclude_tables, column_hints, filter_hints}
                     grounding consumes table_hints as hard overrides
                     phase5 consumes filter_hints as mandatory filters
  join_proofs / join_conditions / grounded_tables — when early_sql is set, derived
                     from that SQL so the validator does not reuse prior-turn proofs
"""
from __future__ import annotations

import json
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.step_narration import narrate_step
from langchain_core.runnables import RunnableConfig

from nlsql.feedback_retrieval import fetch_feedback_context_traced
from nlsql.prompts_v2 import DECISION_PROMPT
from nlsql.state import NLSQLState
from services.llm_provider import get_llm_lite
from nlsql.agent_core.kb_adapter import transform_query_for_retrieval
from services.sql_guardrails import (
    extract_physical_tables_from_sql,
)

_log = logging.getLogger("nlsql.supervisor.feedback_node")

# ── Helpers ───────────────────────────────────────────────────────────────────

def _parse_connection_id(connection_id: str | int | None) -> int:
    try:
        return int(connection_id) if connection_id else 0
    except (ValueError, TypeError):
        return 0


def _empty_hints() -> dict:
    return {
        "table_hints": [],
        "exclude_tables": [],
        "column_hints": [],
        "filter_hints": [],
        "saved_rule_tables": [],
    }


def _strip_schema_prefix(name: str) -> str:
    """Reduce a qualified table reference to its bare table name.

    Grounding matches against langchain_db.get_usable_table_names(), which returns
    bare names. LLM-extracted hints may arrive schema/db-qualified (e.g.
    'mavenerp.proposals' or 'x.y.tablename'); keep only the segment after the last
    dot so the hint resolves directly instead of falling through to fuzzy/semantic
    search or a stale-hint interrupt. Unqualified names pass through unchanged.
    """
    cleaned = (name or "").strip().strip("`").strip('"').strip("'").strip()
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1].strip()
    return cleaned


def _hint_tokens(hints: dict) -> set[str]:
    tokens: set[str] = set()
    for key in ("table_hints", "exclude_tables", "column_hints"):
        for value in hints.get(key) or []:
            token = str(value).strip().lower()
            if len(token) >= 3:
                tokens.add(token)
    return tokens


def _text_hits_tokens(text: str, tokens: set[str]) -> bool:
    blob = (text or "").lower()
    return any(token in blob for token in tokens)


async def _load_connection_summary(company_code: str, connection_id: int) -> str:
    """Read precomputed connection summary from MySQL. Empty string if unavailable."""
    if not company_code or not connection_id:
        _log.info(
            "[FEEDBACK SUMMARY] feedback_node load skipped company=%r connection_id=%r",
            company_code, connection_id,
        )
        return ""
    try:
        from config.database import db_manager
        from services.feedback_summary_service import get_connection_feedback_summary

        if db_manager.SessionLocal is None:
            _log.warning(
                "[FEEDBACK SUMMARY] feedback_node load skipped — SessionLocal is None "
                "company=%s connection_id=%s",
                company_code, connection_id,
            )
            return ""
        _log.info(
            "[FEEDBACK SUMMARY] feedback_node load start company=%s connection_id=%s",
            company_code, connection_id,
        )
        async with db_manager.SessionLocal() as db:
            payload = await get_connection_feedback_summary(
                db, company_code=company_code, connection_id=connection_id,
            )
        if not payload:
            _log.info(
                "[FEEDBACK SUMMARY] feedback_node load miss company=%s connection_id=%s",
                company_code, connection_id,
            )
            return ""
        text = (payload.get("summary_text") or "").strip()
        _log.info(
            "[FEEDBACK SUMMARY] feedback_node load hit company=%s connection_id=%s "
            "feedback_count=%s feedback_ids=%s summary_chars=%d preview=%r",
            company_code,
            connection_id,
            payload.get("feedback_count"),
            (payload.get("feedback_ids") or [])[:20],
            len(text),
            text[:160].replace("\n", " "),
        )
        return text
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "[FEEDBACK SUMMARY] feedback_node load failed company=%s connection_id=%s error=%s",
            company_code, connection_id, exc,
        )
        return ""


def _keep_rules_for_decision(rules: list[dict], decision: str, hints: dict, early_sql: str | None) -> list[dict]:
    if not rules:
        return []
    always_apply = [rule for rule in rules if rule.get("always_apply")]
    if decision == "no_match":
        return always_apply
    tokens = _hint_tokens(hints)
    if early_sql:
        tokens.update(
            _strip_schema_prefix(t).lower()
            for t in re.findall(r"(?:FROM|JOIN)\s+([a-zA-Z0-9_`.\"']+)", early_sql, re.IGNORECASE)
            if _strip_schema_prefix(t)
        )
    if not tokens:
        return always_apply
    return [r for r in rules if r.get("always_apply") or _text_hits_tokens(r.get("text") or "", tokens)]


def _keep_examples_for_decision(
    examples: list[dict], decision: str, hints: dict, early_sql: str | None,
) -> list[dict]:
    if decision == "no_match" or not examples:
        return []
    if decision in ("exact_match", "filter_change") and early_sql:
        early = early_sql.strip()
        matched = [
            e for e in examples
            if (e.get("approved_sql") or "").strip()
            and ((e["approved_sql"].strip() in early) or (early in e["approved_sql"]))
        ]
        return matched or examples[:1]
    tokens = _hint_tokens(hints)
    if not tokens:
        return []
    return [
        e for e in examples
        if _text_hits_tokens(f"{e.get('source_question') or ''} {e.get('approved_sql') or ''}", tokens)
    ]


def _tables_from_sql(sql: str) -> list[str]:
    physical = extract_physical_tables_from_sql(sql)
    if physical:
        return physical
    raw_tables = re.findall(r'(?:FROM|JOIN)\s+([a-zA-Z0-9_`".]+)', sql or "", re.IGNORECASE)
    tables: list[str] = []
    seen: set[str] = set()
    for t in raw_tables:
        cleaned = _strip_schema_prefix(t)
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            tables.append(cleaned)
    return tables


def _early_sql_state_reset(sql: str) -> dict:
    """Clear checkpointed grounding artifacts for safe single-table reuse."""
    return {
        "join_proofs": {
            "status": "not_needed",
            "proofs": [],
        },
        "join_conditions": [],
        "grounded_tables": _tables_from_sql(sql),
        "requirement_slots": [],
        "schema_commitments": [],
        "grounding_candidates": [],
        "schema_catalog": None,
        "promotion_trace": [],
        "commitment_status": "not_needed",
        "assembled_context": None,
        "join_planning_failed": False,
    }


# ── Main node ─────────────────────────────────────────────────────────────────

async def feedback_node(state: NLSQLState, config: RunnableConfig = None) -> dict:
    """Look up approved SQL + feedback rules before grounding runs."""

    event_kwargs = {} if config is None else {"config": config}
    query        = state.get("query", "")
    company_code = state.get("company_code", "")
    connection_id = _parse_connection_id(state.get("connection_id"))
    intent       = state.get("structured_intent") or {}
    user_goal    = (intent.get("user_goal") or "").strip()
    is_dashboard_creation = state.get("is_dashboard_creation", False)

    # Transform is kept for grounding downstream; feedback retrieval uses the raw query.
    transformed = await transform_query_for_retrieval(query, record_types=["business_rule", "table"])

    _log.info(
        "[feedback_node] start query=%r user_goal=%r company=%s conn=%s",
        query[:80], user_goal[:80], company_code, connection_id,
    )

    await adispatch_custom_event(
        "feedback_start",
        {"message": "Searching tables and columns in the knowledge base..."},
        **event_kwargs,
    )

    # ── Fetch feedback records (traced — visible in LangSmith) ────────────────
    retrieval = await fetch_feedback_context_traced(
        search_text=query,
        raw_query=query,
        company_code=company_code,
        connection_id=connection_id,
        user_goal=user_goal,
        top_k=5,
    )
    approved_sql_records: list[dict] = list(retrieval.get("approved_sql") or [])
    rule_texts: list[dict] = list(retrieval.get("correction_rules") or [])
    instruction_texts: list[dict] = list(retrieval.get("instructions") or [])
    connection_summary = await _load_connection_summary(company_code, connection_id)

    # Combine both rule sources into one list; deduplicate by text, keep highest score.
    rules_by_text: dict[str, dict] = {}
    for r in (rule_texts + instruction_texts):
        if r and r.get("text"):
            text = r.get("text", "")
            score = r.get("score", 0.0)
            always_apply = r.get("always_apply", False)

            existing = rules_by_text.get(text)
            if existing is None or score > existing.get("score", 0):
                rules_by_text[text] = {
                    "text": text,
                    "score": score,
                    "always_apply": always_apply or bool(existing and existing.get("always_apply")),
                }
            elif always_apply:
                existing["always_apply"] = True

    all_feedback_rules: list[dict] = [
        r for r in sorted(
            rules_by_text.values(),
            key=lambda x: x.get("score", 0),
            reverse=True
        )
        if r.get("score", 0) >= 0.60 or r.get("always_apply")
    ][:5]  # Trim to top_k=5, score >= 0.60

    _log.info(
        "[feedback_node] fetched approved_sql=%d rules=%d instructions=%d combined=%d for query=%r",
        len(approved_sql_records), len(rule_texts), len(instruction_texts), len(all_feedback_rules), query[:80],
    )

    # Nothing found → fast exit, no LLM call needed
    if not approved_sql_records and not rule_texts and not instruction_texts:
        _log.info(
            "[FEEDBACK SUMMARY] feedback_node early no_match (empty retrieval) "
            "company=%s connection_id=%s summary=%s summary_chars=%d query=%r",
            company_code, connection_id, bool(connection_summary),
            len(connection_summary or ""), query[:80],
        )
        _fb_msg = "No close matches in prior examples or rules; continuing with schema search."
        await narrate_step("feedback", _fb_msg)
        await adispatch_custom_event("feedback_complete", {
            "decision": "no_match",
            "connection_summary": bool(connection_summary),
            "message": _fb_msg,
        }, **event_kwargs)
        return {
            "feedback_decision":    "no_match",
            "hints":                _empty_hints(),
            "feedback_examples":    [],
            "feedback_rules":       [],
            "feedback_connection_summary": connection_summary,
            "transformed_queries":  transformed,
        }

    # Low-quality records → skip LLM; returning empty hints + examples keeps state consistent.
    # feedback_examples populated only when score gate passes, so hints are always meaningful.
    max_score = max(
        [r.get("score", 0) for r in approved_sql_records] + [0]
    )
    if max_score < 0.60 and not all_feedback_rules:
        _log.info(
            "[feedback_node] max_score=%.3f < 0.60 → skipping LLM, returning no_match",
            max_score,
        )
        _log.info(
            "[FEEDBACK SUMMARY] feedback_node early no_match (low score) "
            "company=%s connection_id=%s max_score=%.3f summary=%s summary_chars=%d",
            company_code, connection_id, max_score,
            bool(connection_summary), len(connection_summary or ""),
        )
        _fb_msg = "No close matches in prior examples or rules; continuing with schema search."
        await narrate_step("feedback", _fb_msg)
        await adispatch_custom_event("feedback_complete", {
            "decision": "no_match",
            "connection_summary": bool(connection_summary),
            "message": _fb_msg,
        }, **event_kwargs)
        return {
            "feedback_decision":    "no_match",
            "hints":                _empty_hints(),
            "feedback_examples":    [],
            "feedback_rules":       [],
            "feedback_connection_summary": connection_summary,
            "transformed_queries":  transformed,
        }

    # ── Build records list for LLM ────────────────────────────────────────────
    combined_records = []
    for r in approved_sql_records:
        combined_records.append({
            "type":             "approved_sql",
            "source_question":  r.get("source_question", ""),
            "sql":              r.get("approved_sql", ""),
            "relevance_score":  r.get("score", 0.0),
        })
    for rule in all_feedback_rules:
        combined_records.append({
            "type": "correction_rule",
            "text": rule.get("text", ""),
            "relevance_score": rule.get("score", 0.0),
        })

    # ── LLM decision ─────────────────────────────────────────────────────────
    decision    = "no_match"
    early_sql   = None
    hints       = _empty_hints()
    data: dict = {}

    # Check for retry context (validation/reflection errors)
    val_errors = state.get("validation_errors") or []
    prev_sql = state.get("generated_sql") or state.get("early_sql")
    retry_context = ""
    if val_errors and prev_sql:
        retry_context = (
            "\n=== RETRY CONTEXT ===\n"
            "A previous SQL generated for this query was rejected by validation or reflection.\n"
            f"Attempted SQL:\n{prev_sql}\n\n"
            "Feedback/Errors from previous attempt:\n"
            + "\n".join(f"- {err}" for err in val_errors) + "\n\n"
            "CRITICAL: Do NOT choose 'exact_match' if it returns the exact same failed SQL. "
            "If the SQL can be corrected by modifying filter values or conditions (e.g. changing an ID, status, or date), "
            "choose 'filter_change' and provide the modified SQL in 'modified_sql'. Otherwise, select 'hints_only' or 'no_match'.\n"
            "=====================\n"
        )

    try:
        llm    = get_llm_lite()
        prompt = DECISION_PROMPT.format(
            query=query,
            retry_context=retry_context,
            intent_json=json.dumps(intent, indent=2),
            records_json=json.dumps(combined_records, indent=2),
        )
        response = await llm.ainvoke([
            {"role": "user", "content": prompt},
        ])
        content = getattr(response, "content", "") or ""

        # Parse JSON
        try:
            clean = re.sub(r"```[a-z]*", "", content).strip().strip("`")
            data  = json.loads(clean)
        except json.JSONDecodeError:
            m    = re.search(r"\{[\s\S]*\}", content)
            data = json.loads(m.group(0)) if m else {}

        decision = data.get("decision", "no_match")

        # Extract SQL for early-exit cases
        if decision == "exact_match":
            early_sql = (data.get("matched_sql") or "").strip() or None
            if not early_sql:
                decision = "no_match"  # LLM said match but gave no SQL — degrade gracefully

        elif decision == "filter_change":
            early_sql = (data.get("modified_sql") or "").strip() or None
            if not early_sql:
                decision = "hints_only"  # degrade gracefully

        # Validate early_sql columns using schema cache to prevent invalid early-exits
        if early_sql and decision in ("exact_match", "filter_change"):
            user_id_raw = state.get("user_id")
            user_id_int = None
            if user_id_raw and str(user_id_raw).isdigit():
                user_id_int = int(user_id_raw)

            tables = _tables_from_sql(early_sql)

            if tables:
                try:
                    from services.schema_cache import get_cached_columns_for_connection
                    from services.sql_guardrails import validate_sql_columns

                    cached_cols = await get_cached_columns_for_connection(
                        connection_id=connection_id,
                        table_names=tables,
                        user_id=user_id_int
                    )

                    if cached_cols:
                        column_context = {}
                        for entry in cached_cols:
                            t = entry.get("table")
                            c = entry.get("column")
                            if t and c:
                                if t not in column_context:
                                    column_context[t] = []
                                column_context[t].append(c)

                        dialect = str(
                            state.get("sql_dialect") or state.get("db_type") or "mysql"
                        ).lower()
                        unknown_cols = validate_sql_columns(
                            early_sql,
                            column_context,
                            dialect=dialect,
                        )
                        if unknown_cols:
                            _log.warning(
                                "[feedback_node] early_sql failed column validation: unknown columns %s. "
                                "Degrading decision from %s.",
                                unknown_cols,
                                decision
                            )
                            if decision == "filter_change":
                                decision = "hints_only"
                            else:
                                decision = "no_match"
                            early_sql = None
                except Exception as ex:
                    _log.error("[feedback_node] Failed to perform early_sql column validation: %s", ex)

        # Extract hints (available for any decision type)
        raw_hints = data.get("hints") or {}
        hints = {
            "table_hints":    [
                stripped
                for h in (raw_hints.get("table_hints") or [])
                if h and (stripped := _strip_schema_prefix(h))
            ],
            "exclude_tables": [h for h in (raw_hints.get("exclude_tables") or []) if h],
            "column_hints":   [h for h in (raw_hints.get("column_hints")   or []) if h],
            "filter_hints":   [h for h in (raw_hints.get("filter_hints")   or []) if h],
        }

        if early_sql and decision in ("exact_match", "filter_change"):
            early_sql_tables = _tables_from_sql(early_sql)
            if len(early_sql_tables) > 1:
                for table in early_sql_tables:
                    if table not in hints["table_hints"]:
                        hints["table_hints"].append(table)
                _log.info(
                    "[feedback_node] multi-table approved SQL requires governed re-grounding: tables=%s",
                    early_sql_tables,
                )
                early_sql = None
                decision = "hints_only"

        _log.info(
            "[feedback_node] decision=%s early_sql=%s hints=%s reasoning=%r",
            decision,
            bool(early_sql),
            {k: len(v) for k, v in hints.items()},
            (data.get("reasoning") or "")[:100],
        )

    except Exception as e:
        _log.warning("[feedback_node] LLM decision failed, defaulting no_match: %s", e)
        decision  = "no_match"
        early_sql = None

    # ── Feedback regeneration override ───────────────────────────────────────
    feedback_context = state.get("feedback_context")
    if feedback_context:
        new_rule_text = (feedback_context.get("rule_text") or feedback_context.get("user_comment") or "").strip()
        if new_rule_text:
            new_rule = {"text": new_rule_text, "score": 1.0, "always_apply": True}
            if not isinstance(all_feedback_rules, list):
                all_feedback_rules = []
            norm_new = re.sub(r"\s+", " ", new_rule_text.lower())
            exists = any(re.sub(r"\s+", " ", r.get("text", "").lower()) == norm_new for r in all_feedback_rules)
            if not exists:
                all_feedback_rules.append(new_rule)
            _log.info("[feedback_node] Injected new rule from feedback_context: %s", new_rule_text[:120])
        
        # Override early_sql to disable early-exit and run full planning
        early_sql = None

    if decision == "hints_only" and not any(hints.get(k) for k in ("table_hints", "column_hints", "filter_hints", "exclude_tables")):
        _log.info("[feedback_node] hints_only with empty hints → treating as no_match")
        decision = "no_match"

    kept_rules = _keep_rules_for_decision(all_feedback_rules, decision, hints, early_sql)
    kept_examples = _keep_examples_for_decision(approved_sql_records, decision, hints, early_sql)
    if decision == "no_match":
        kept_examples = []
        hints = _empty_hints()

    feedback_message = {
        "exact_match": "Found a similar approved query to adapt.",
        "filter_change": "Found a similar approved query to adapt.",
        "hints_only": "Applying hints from similar past queries.",
        "no_match": "No close matches in prior examples or rules; continuing with schema search.",
    }.get(decision, "Finished searching prior examples and rules.")
    reasoning = str((data or {}).get("reasoning") or "").strip() if decision != "no_match" else ""
    if reasoning and not reasoning.startswith(("{", "[")):
        feedback_message = reasoning

    await narrate_step("feedback", feedback_message)
    await adispatch_custom_event("feedback_complete", {
        "decision":  decision,
        "early_sql": bool(early_sql),
        "hints":     {k: len(v) for k, v in hints.items()},
        "connection_summary": bool(connection_summary),
        "message": feedback_message,
        "reasoning": reasoning,
    }, **event_kwargs)

    _log.info(
        "[FEEDBACK SUMMARY] feedback_node return decision=%s early_sql=%s "
        "top_k_rules=%d top_k_examples=%d connection_summary=%s summary_chars=%d "
        "company=%s connection_id=%s query=%r",
        decision,
        bool(early_sql),
        len(kept_rules),
        len([e for e in kept_examples if e.get("approved_sql")]),
        bool(connection_summary),
        len(connection_summary or ""),
        company_code,
        connection_id,
        query[:80],
    )

    update: dict = {
        "feedback_decision": decision,
        "hints":             hints,
        "feedback_examples": [
            {
                "question": r.get("source_question", ""),
                "sql":      r.get("approved_sql", ""),
                "score":    r.get("score", 0.0),
            }
            for r in kept_examples
            if r.get("approved_sql")
        ],
        "feedback_rules":       kept_rules,
        "feedback_connection_summary": connection_summary,
        "transformed_queries":  transformed,
    }
    if feedback_context:
        update["early_sql"] = None
        update["generated_sql"] = ""

    if early_sql and not is_dashboard_creation:
        # Write to both early_sql (routing signal) AND generated_sql (validator input).
        # Validator always reads generated_sql — without this it gets nothing to check.
        # But skip for dashboard creation queries — they should generate fresh SELECT, not reuse KB SQL
        update["early_sql"]     = early_sql
        update["generated_sql"] = early_sql
        update.update(_early_sql_state_reset(early_sql))
        _log.info(f"early_sql_set: decision={decision}")
    elif early_sql and is_dashboard_creation:
        _log.info(f"early_sql_skipped: dashboard_creation=True")
    else:
        update["early_sql"]     = None
        _log.info(
            "[feedback_node] early_sql NOT set decision=%s → grounding will run",
            decision,
        )

    return update
