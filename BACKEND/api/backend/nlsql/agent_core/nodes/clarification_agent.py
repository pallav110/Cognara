"""Clarification agent node — schema-grounded question generation for complex queries.

Performs a lightweight KB lookup to ground questions in actual schema, then asks
the LLM to generate the minimum set of clarifying questions. If the LLM decides
nothing is ambiguous (0 questions), returns immediately without calling interrupt().
Otherwise dispatches the questions as an SSE event and calls interrupt() to pause
the graph and wait for the user's answers.
"""
import asyncio
import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_adapter import KBAdapter
from nlsql.agent_core.kb_types import ClarificationQuestionsOutput
from nlsql.agent_core.prompts import CLARIFICATION_AGENT_PROMPT
from nlsql.agent_core.tools import get_langchain_db, parse_column_map_from_ddl
from services.large_db_planning import rank_table_names_for_query
from services.llm_provider import get_llm
from services.schema_cache import get_cached_table_schema

_log = logging.getLogger("nlsql.agent_core.nodes.clarification_agent")


def _format_schema_for_clarification(
    tables: list[dict], columns: list[dict], extra_table_names: list[str]
) -> str:
    """Produce a compact schema snapshot that the LLM can reference when writing questions.

    KB-enriched profiles (table + purpose + columns) appear first. Any table names
    from extra_table_names not already covered by KB profiles are appended as a
    compact list so the LLM has full schema breadth even when KB is sparse.
    """
    table_col_map: dict[str, list[str]] = {}
    for col in columns:
        t = col.get("table", "")
        if t:
            table_col_map.setdefault(t, []).append(col.get("column", ""))

    kb_covered: set[str] = set()
    profile_lines: list[str] = []
    for tbl in tables:
        name = tbl.get("table", "")
        if not name:
            continue
        kb_covered.add(name.lower())
        purpose = tbl.get("business_purpose", "")
        cols = table_col_map.get(name, [])
        col_str = ", ".join(cols[:15]) + ("..." if len(cols) > 15 else "") if cols else "(no columns loaded)"
        profile_lines.append(f"Table: {name} — {purpose}\n  Columns: {col_str}")

    remaining = [t for t in extra_table_names if t.lower() not in kb_covered]

    sections: list[str] = []
    if profile_lines:
        sections.append("KB-enriched profiles:\n" + "\n\n".join(profile_lines))
    if remaining:
        sections.append(
            "Additional available tables (names only):\n"
            + ", ".join(remaining)
        )

    return "\n\n".join(sections) if sections else "No schema information available."


async def clarification_agent_node(state: SQLAgentState) -> dict:
    """Generate schema-grounded clarification questions; interrupt if any exist."""
    # ── Resume-idempotency guard ─────────────────────────────────────────
    # On Command(resume=...), LangGraph re-executes this node from the top.
    # If we re-run KB lookups + the LLM, a non-deterministic 0-question
    # response would short-circuit BEFORE interrupt() is reached and the
    # user's resume payload would be silently dropped — losing answers.
    # When clarification_questions is already populated, we know we're on
    # the resume pass: skip regeneration and route the resume payload to
    # the FIRST interrupt() call so answers are always captured.
    existing_questions = state.get("clarification_questions") or []
    if existing_questions:
        _log.info(
            f"[clarification_agent] Resume pass detected "
            f"({len(existing_questions)} stored question(s)) — skipping KB/LLM regeneration"
        )
        resume_payload = interrupt({
            "type": "clarification",
            "questions": existing_questions,
        })

        answers: list = []
        if isinstance(resume_payload, dict):
            answers = resume_payload.get("answers", []) or []
        elif isinstance(resume_payload, list):
            answers = resume_payload

        _log.info(f"[clarification_agent] Resumed with {len(answers)} answer(s) (idempotent path)")
        return {
            "clarification_questions": existing_questions,
            "clarification_answers": answers,
        }

    # No deterministic bypass: the LLM clarification call below is the single
    # authority on whether to ask. Heuristic shortcuts (metric/entity/temporal
    # checks) silently overruled CLARIFICATION_AGENT_PROMPT's own rules —
    # notably the TIME PERIOD RULE — for queries the LLM would have caught
    # (e.g. "top 5 most sold products" with no time scope and is_temporal=False).
    # When nothing is ambiguous, the LLM returns 0 questions and we fall
    # through the same way; the cost is one cheap LLM call per query.
    query = state["query"]
    structured_intent = state.get("structured_intent") or {}
    company_code = state["company_code"]
    effective_tables = state.get("effective_tables", [])

    await adispatch_custom_event("clarification_agent_start", {
        "message": "Checking schema to formulate targeted questions...",
    })

    # Lexical ranking over all live database tables — guarantees breadth even when KB is sparse.
    # Fall back to the full list when no table name lexically matches any query token; the
    # clarification agent just needs table names for context, not grounding decisions.
    ranked_tables = rank_table_names_for_query(effective_tables, search_terms=query, limit=60)
    if not ranked_tables:
        ranked_tables = list(effective_tables[:60])

    # Lightweight KB lookup — enriches top candidates with business_purpose + column names.
    # Also fetches global mandatory filters to discover authoritative entity tables, then
    # pulls actual DDL for any business table not covered by KB profiles. This ensures the
    # clarification LLM can reference real column names even when the KB is sparsely indexed.
    kb = KBAdapter(connection_id=state.get("connection_id"))
    candidate_tables: list[dict] = []
    columns: list[dict] = []
    try:
        kb_tables_result, mandatory_filters_result = await asyncio.gather(
            kb.get_tables(query, company_code, state["connection_id"], top_k=8),
            kb.get_mandatory_filters([], company_code, state["connection_id"], allow_global=True),
            return_exceptions=True,
        )
        candidate_tables = kb_tables_result if isinstance(kb_tables_result, list) else []
        mandatory_filter_records = mandatory_filters_result if isinstance(mandatory_filters_result, list) else []

        table_names = [t["table"] for t in candidate_tables]
        if table_names:
            columns = await kb.get_columns(table_names, company_code, state["connection_id"])
    except Exception as e:
        _log.warning(f"[clarification_agent] KB lookup failed: {e} — proceeding without KB profiles")
        mandatory_filter_records = []

    # Build a richer DDL-backed schema for tables not covered by KB profiles.
    # Sources in priority order:
    #   1. Mandatory-filter primary tables — most authoritative business entities
    #   2. Top lexically-ranked tables — broadest coverage
    effective_set = {t.lower() for t in effective_tables}
    kb_covered_lower = {t["table"].lower() for t in candidate_tables}
    mf_entity_tables = [
        mf["primary_table"]
        for mf in mandatory_filter_records
        if mf.get("primary_table", "").lower() in effective_set
           and mf["primary_table"].lower() not in kb_covered_lower
    ]
    # Deduplicate while preserving order
    seen_ddl: set[str] = set(kb_covered_lower)
    ddl_targets: list[str] = []
    for t in mf_entity_tables + ranked_tables:
        tl = t.lower()
        if tl not in seen_ddl and tl in effective_set:
            seen_ddl.add(tl)
            ddl_targets.append(t)
        if len(ddl_targets) >= 12:
            break

    if ddl_targets:
        langchain_db = get_langchain_db(state["connection_id"])
        try:
            extra_ddl = await get_cached_table_schema(
                state["connection_id"], ddl_targets, langchain_db, state["user_id"]
            )
            col_map = parse_column_map_from_ddl(extra_ddl)
            for tbl_name, cols in col_map.items():
                tbl_lower = tbl_name.lower()
                if tbl_lower not in kb_covered_lower:
                    candidate_tables.append({"table": tbl_name, "business_purpose": ""})
                    kb_covered_lower.add(tbl_lower)
                for col in cols[:20]:
                    columns.append({"table": tbl_name, "column": col})
        except Exception as e:
            _log.warning(f"[clarification_agent] DDL augment failed: {e}")

    schema_snapshot = _format_schema_for_clarification(candidate_tables, columns, ranked_tables)

    # Parallel KB inference context — lets the LLM resolve ambiguity WITHOUT asking the user.
    # If the KB knows how gross profit is computed, or which date column is canonical, the agent
    # can infer those answers rather than exposing schema details in clarification questions.
    all_candidate_names = [t["table"] for t in candidate_tables]
    inference_parts: list[str] = []
    try:
        metrics_r, derived_r, rules_r = await asyncio.gather(
            kb.get_metrics(query, company_code, state["connection_id"], all_candidate_names),
            kb.get_derived_logic(query, all_candidate_names, company_code, state["connection_id"]),
            kb.get_business_rules(query, company_code, state["connection_id"]),
            return_exceptions=True,
        )
        metrics  = metrics_r  if isinstance(metrics_r,  list) else []
        derived  = derived_r  if isinstance(derived_r,  list) else []
        rules    = rules_r    if isinstance(rules_r,    list) else []

        if metrics:
            inference_parts.append("Business Metrics (how key figures are computed):\n" + "\n".join(
                f"- {m['metric_name']}: {m['aggregation']}({m['column']})"
                for m in metrics[:6]
            ))
        if derived:
            inference_parts.append("Business Formulas:\n" + "\n".join(
                f"- {d.get('output_column', 'formula')}: {d['bound'][:200]}" for d in derived[:5]
            ))
        if rules:
            rule_lines = [r["bound"][:150] for r in rules[:5] if r.get("bound")]
            if rule_lines:
                inference_parts.append("Business Rules:\n" + "\n".join(f"- {l}" for l in rule_lines))
    except Exception as e:
        _log.warning(f"[clarification_agent] KB inference fetch failed: {e}")

    kb_inference_context = "\n\n".join(inference_parts) or "(none available)"

    tables_preview = ", ".join(ranked_tables) + ("..." if len(effective_tables) > 60 else "")

    # ── DETERMINISTIC CLARIFICATION RELEVANCE GATE ─────────────────────────────
    # Check if prior clarifications are still relevant using deterministic rules
    already_answered = []
    session_digest = state.get("session_digest")
    current_intent = state.get("structured_intent", {})
    
    if session_digest and current_intent:
        from nlsql.agent_core.utils.intent_similarity import is_clarification_still_relevant
        
        for turn in session_digest.recent_turns:
            if turn.clarifications and turn.outcome == "success":
                prior_intent = turn.structured_intent
                if is_clarification_still_relevant(prior_intent, current_intent):
                    for clarification in turn.clarifications:
                        already_answered.append({
                            "question": clarification.question,
                            "answer": clarification.answer
                        })
    
    already_answered_text = ""
    if already_answered:
        qa_lines = [f"Q: {qa['question']}\nA: {qa['answer']}" for qa in already_answered]
        already_answered_text = f"""
ALREADY ANSWERED IN THIS SESSION (do NOT re-ask these):
{chr(10).join(qa_lines)}

"""
        _log.info(f"[clarification_agent] Found {len(already_answered)} already answered clarifications")

    user_message = f"""User Query: {query}

Structured Intent:
  Metric: {structured_intent.get('metric', '(not extracted)')}
  Dimensions: {structured_intent.get('dimensions', [])}
  Filters: {structured_intent.get('filters', [])}
  Time Range: {structured_intent.get('time_range', '(none)')}
  Entities: {structured_intent.get('key_entities', [])}
  Summary: {structured_intent.get('intent_summary', '')}

Available tables ({len(effective_tables)} total, most relevant shown):
{tables_preview}

Schema Snapshot (actual tables and columns from the knowledge base):
{schema_snapshot}

KB Context for Inference (use this to resolve ambiguity WITHOUT asking the user):
{kb_inference_context}

{already_answered_text}Generate clarification questions if needed, or return an empty list if the query is unambiguous."""

    questions_output: ClarificationQuestionsOutput | None = None
    try:
        clarification_llm = get_llm().with_structured_output(
            ClarificationQuestionsOutput, method="function_calling"
        )
        questions_output = await clarification_llm.ainvoke([
            {"role": "system", "content": CLARIFICATION_AGENT_PROMPT},
            {"role": "user", "content": user_message},
        ])
    except Exception as e:
        _log.error(f"[clarification_agent] LLM call failed: {e} — skipping clarification")

    questions = (questions_output.questions if questions_output else []) or []
    _log.info(f"[clarification_agent] Generated {len(questions)} question(s)")

    # Short-circuit: if no questions generated, proceed directly to plan_generator
    if not questions:
        _log.info("[clarification_agent] No questions needed — proceeding to plan_generator")
        return {
            "clarification_questions": [],
            "clarification_answers": [],
        }

    questions_payload = [q.model_dump() for q in questions]

    # Dispatch questions to SSE BEFORE interrupt so the client receives them
    await adispatch_custom_event("clarification_questions_ready", {
        "questions": questions_payload,
    })
    await asyncio.sleep(0)

    # interrupt() pauses the graph, saves checkpoint, stream ends naturally
    # Resume: POST /nl-sql/stream with same session_id + resume_value={"answers": [...]}
    resume_payload = interrupt({
        "type": "clarification",
        "questions": questions_payload,
    })

    answers = []
    if isinstance(resume_payload, dict):
        answers = resume_payload.get("answers", [])
    elif isinstance(resume_payload, list):
        answers = resume_payload

    _log.info(f"[clarification_agent] Resumed with {len(answers)} answer(s)")

    return {
        "clarification_questions": questions_payload,
        "clarification_answers": answers,
    }
