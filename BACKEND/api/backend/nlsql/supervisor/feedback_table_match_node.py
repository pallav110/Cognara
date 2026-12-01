"""feedback_table_match_node — runs after grounding, before planner.

feedback_node's semantic search runs once, globally, against the raw query text —
so feedback tied to a table the query actually depends on (e.g. a "jobs" table
rule for a "top salesperson" query) can be missed when the wording doesn't line
up. Grounding already knows the real tables (grounded_tables); this node re-runs
the *same* semantic search feedback_node already uses, once per grounded table,
with a table-scoped retrieval phrase instead of one global one.

Design (per team discussion — not a scroll/regex/tag-based approach):
  - For each grounded table, build a retrieval phrase = that table's stored
    business_purpose (from the KB table collection, already curated, no new LLM
    call) + the user's original query. This keeps the search business-friendly
    (matches how feedback embeddings were written) while staying anchored to a
    specific table.
  - Run that phrase through the existing search_feedback_instructions /
    search_feedback_sql_examples / get_relevant_rules functions — same top_k and
    score_threshold the rest of the pipeline already trusts. feedback_node pulls
    from all three of these (approved SQL, correction rules, instructions); this
    node re-runs all three per table so table-scoped correction rules (stored as
    free-text "WHEN ... DO ..." records, indistinguishable in shape from
    instructions) aren't left out. No scroll, no substring/regex matching,
    no singular/plural normalization (deliberately — some real tables are
    singular/plural pairs with unrelated schemas, so stemming would be wrong).
  - Per-table searches run concurrently (same pattern grounding_node uses for
    its own per-table column fetch).

Purely additive — merges into feedback_examples/feedback_rules (deduped by
feedback_id, falling back to sql/text; highest score wins on overlap) so
planner/phase3_assembler see the union. Does not touch feedback_decision/
early_sql — the pre-grounding early-exit path in feedback_node is unaffected.
"""
from __future__ import annotations

import asyncio
import logging

from langsmith import traceable

from nlsql.state import NLSQLState
from nlsql.agent_core.kb_adapter import KBAdapter
from services.vector_db import search_feedback_instructions, search_feedback_sql_examples
from services.feedback_rules import get_relevant_rules

_log = logging.getLogger("nlsql.supervisor.feedback_table_match_node")

_TOP_K_PER_TABLE = 5
_INSTRUCTION_SCORE_THRESHOLD = 0.65
_SQL_EXAMPLE_SCORE_THRESHOLD = 0.60


def _parse_connection_id(connection_id):
    """Return connection_id as int, or None if missing/invalid.

    Returning None (rather than 0) lets the KBAdapter's _require_connection_id
    guard raise a ValueError (fail-closed) when the state is missing a scope,
    instead of silently searching against a connection_id=0 collection.
    """
    try:
        return int(connection_id) if connection_id else None
    except (TypeError, ValueError):
        return None


@traceable(run_type="retriever", name="feedback_table_match_node")
async def feedback_table_match_node(state: NLSQLState) -> dict:
    grounded_tables = state.get("grounded_tables") or []
    query = state.get("query", "")
    company_code = state.get("company_code", "")
    if not grounded_tables or not query or not company_code:
        return {}

    connection_id = _parse_connection_id(state.get("connection_id"))

    try:
        purposes = await KBAdapter().get_table_business_purposes(company_code, connection_id)
    except Exception as e:
        _log.warning("[feedback_table_match] business_purpose lookup failed: %s", e)
        purposes = {}
    # KB payload casing and grounded_tables casing aren't guaranteed to match —
    # look up case-insensitively so a purpose hit isn't silently lost.
    purposes_lower = {k.lower(): v for k, v in purposes.items() if k}

    @traceable(run_type="retriever", name="feedback_table_match_search_table")
    async def _search_table(table: str) -> tuple[list[dict], list[dict], list[dict]]:
        purpose = purposes_lower.get(table.lower(), "")
        retrieval_text = f"{purpose} {query}".strip() if purpose else f"{table} {query}"
        _log.info("[feedback_table_match] table=%r retrieval_text=%r", table, retrieval_text[:200])
        results = await asyncio.gather(
            search_feedback_instructions(
                query=retrieval_text,
                company_code=company_code,
                connection_id=connection_id,
                top_k=_TOP_K_PER_TABLE,
                score_threshold=_INSTRUCTION_SCORE_THRESHOLD,
            ),
            search_feedback_sql_examples(
                query=retrieval_text,
                company_code=company_code,
                connection_id=connection_id,
                top_k=_TOP_K_PER_TABLE,
                score_threshold=_SQL_EXAMPLE_SCORE_THRESHOLD,
            ),
            get_relevant_rules(
                query=retrieval_text,
                company_id=company_code,
                connection_id=connection_id,
                top_k=_TOP_K_PER_TABLE,
            ),
            return_exceptions=True,
        )
        labels = ("instructions", "sql_examples", "correction_rules")
        clean: list[list[dict]] = []
        for label, r in zip(labels, results):
            if isinstance(r, Exception):
                _log.warning("[feedback_table_match] %s search failed for table=%r: %s", label, table, r)
                clean.append([])
            else:
                clean.append(r)
        _log.info(
            "[feedback_table_match] table=%r instructions=%d sql_examples=%d correction_rules=%d",
            table, len(clean[0]), len(clean[1]), len(clean[2]),
        )
        return clean[0], clean[1], clean[2]

    per_table_results = await asyncio.gather(*[_search_table(t) for t in grounded_tables])

    # ── Merge instructions + correction rules across tables — highest score wins ──
    best_rules: dict[str, dict] = {}
    for instructions, _, correction_rules in per_table_results:
        for r in instructions:
            text = (r.get("rule_text") or "").strip()
            if not text:
                continue
            score = r.get("score", 0.0)
            if text not in best_rules or score > best_rules[text].get("score", 0.0):
                best_rules[text] = {
                    "text": text,
                    "score": score,
                    "always_apply": r.get("always_apply", False),
                }
        for r in correction_rules or []:
            if isinstance(r, str):
                text, score = r.strip(), 1.0
            else:
                text = (r.get("text") or "").strip()
                score = float(r.get("score") or 0.0)
            if not text:
                continue
            if text not in best_rules or score > best_rules[text].get("score", 0.0):
                best_rules[text] = {"text": text, "score": score, "always_apply": False}

    # ── Merge SQL examples across tables — highest score wins on overlap ──────
    best_examples: dict[str, dict] = {}
    for _, sql_examples, _ in per_table_results:
        for r in sql_examples:
            sql = (r.get("approved_sql") or "").strip()
            if not sql:
                continue
            score = r.get("score", 0.0)
            if sql not in best_examples or score > best_examples[sql].get("score", 0.0):
                best_examples[sql] = {
                    "question": r.get("user_question", ""),
                    "sql": sql,
                    "score": score,
                }

    existing_examples = list(state.get("feedback_examples") or [])
    existing_rules = list(state.get("feedback_rules") or [])
    seen_example_keys = {(e.get("sql") or "").strip() for e in existing_examples if e.get("sql")}
    seen_rule_texts = {(r.get("text") or "").strip() for r in existing_rules if r.get("text")}

    added_examples = [e for sql, e in best_examples.items() if sql not in seen_example_keys]
    added_rules = [r for text, r in best_rules.items() if text not in seen_rule_texts]

    if not added_examples and not added_rules:
        _log.info("[feedback_table_match] no additional table-matched feedback for grounded_tables=%s", grounded_tables)
        return {}

    _log.info(
        "[feedback_table_match] added examples=%d rules=%d via grounded_tables=%s",
        len(added_examples), len(added_rules), grounded_tables,
    )

    return {
        "feedback_examples": existing_examples + added_examples,
        "feedback_rules": existing_rules + added_rules,
    }
