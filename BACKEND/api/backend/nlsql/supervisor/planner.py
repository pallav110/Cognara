"""planner.py — KB-aware query planner (full rewrite).

Reads all outputs from phase1 (breakdown), feedback_node, and grounding_node.

Flow:
  1. Tool selection  — LLM picks which KB tools are relevant to the query
  2. Query decompose — transform_query_for_retrieval for selected record types
  3. KB retrieval    — concurrent KBAdapter calls for selected tools
  4. Plan synthesis  — LLM produces investigation_plan + clarification questions
  5. Plan preview    — simple: silent; medium/complex: SSE + interrupt
  6. Clarification   — up to 3 correction loops, re-runs from step 1 each time

State written:
  investigation_plan          — consumed by kb_agent (retrieval_targets) and assembler
  planner_context             — rich technical JSON for assembler / debugging
  plan_approved               — True when ready to proceed to phase2
  planner_clarification_count — tracks loop depth
  planner_clarification_notes — accumulated user corrections
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import interrupt

from nlsql.clarification_defaults import should_suppress_defaultable_clarification
from nlsql.step_narration import narrate_step
from nlsql.grounding_routing import grounding_inputs_changed, reground_state_updates
from nlsql.intent_refresh import refresh_intent_after_clarification
from nlsql.prompts_v2 import (
    GAP_FILL_DELTA_PROMPT,
    PLAN_SYNTHESIS_PROMPT,
    QUERY_PLAN_FORMATTING_PROMPT,
    TOOL_SELECTION_PROMPT,
)
from nlsql.commitment.types import QuerySchemaCatalog
from nlsql.state import NLSQLState
from nlsql.agent_core.memory import log_chat_history_debug
from nlsql.agent_core.kb_adapter import KBAdapter
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.supervisor.planner")

MAX_CLARIFICATIONS = 3
MAX_CLARIFICATION_QUESTIONS_PER_TURN = 1

_DATASOURCE_CLARIFICATION_RE = re.compile(
    r"no usable data source|connect a (data )?source|provide or connect|"
    r"data source is (currently )?(not |un)available|"
    r"grounded context.*(?:connect|source)",
    re.IGNORECASE,
)

_AFFIRMATIVE_PREVIEW_RE = re.compile(
    r"^(?:yes|yep|yeah|yup|approve|approved|ok|okay|k|proceed|confirm|go ahead|"
    r"looks good|looks great|sounds good|all good|fine|sure|continue|run|run it|"
    r"generate|generate sql|do it|please proceed|anything|whatever|any)\b",
    re.IGNORECASE,
)


def _is_affirmative_preview_answer(answer: object) -> bool:
    if isinstance(answer, dict):
        return bool(answer.get("approved", False))
    raw = str(answer or "").strip().lower()
    if not raw:
        return False
    if raw in {
        "yes", "approve", "approved", "ok", "okay", "proceed",
        "looks good", "confirm", "go ahead", "sure", "fine",
        "continue", "run", "run it", "do it", "all good", "sounds good",
        "anything", "whatever", "any", "please proceed", "generate",
    }:
        return True
    return bool(_AFFIRMATIVE_PREVIEW_RE.match(raw))

# ── Tool registry ─────────────────────────────────────────────────────────────
# Maps tool name → KBAdapter method name + Qdrant record type for query transform.

# mandatory_filters has no record_type (uses table list, not query embedding).
_TOOL_CONFIG: dict[str, dict] = {
    "search_metrics":           {"method": "get_metrics",           "record_type": "metric",        "needs_tables": True},
    "search_kpis":              {"method": "get_kpis",              "record_type": "kpi",           "needs_tables": False},
    "search_business_rules":    {"method": "get_business_rules",    "record_type": "business_rule", "needs_tables": False},
    "search_constraints":       {"method": "get_constraints",       "record_type": "constraint",    "needs_tables": True},
    "search_derived_logic":     {"method": "get_derived_logic",     "record_type": "derived_logic", "needs_tables": True},
    "search_role_mapping":      {"method": "get_role_mappings",     "record_type": "role_mapping",  "needs_tables": False},
    "search_flows":             {"method": "get_flows",             "record_type": "flow",          "needs_tables": False},
    "search_mandatory_filters": {"method": "get_mandatory_filters", "record_type": None,            "needs_tables": True},
}

# ── Helpers ───────────────────────────────────────────────────────────────────

def _column_sample(column_context: dict, max_per_table: int = 8) -> dict:
    return {t: cols[:max_per_table] for t, cols in column_context.items()}


def _committed_table_scope(
    state: NLSQLState,
    grounded_tables: list[str],
) -> list[str]:
    """Use commitments as the authoritative planner/KB table scope.

    The pinned query-time catalog (``schema_catalog.committed_tables``) is
    the most authoritative statement of what this turn may read. A table
    that is only in ``grounded_tables`` may be a stale projection from an
    earlier turn, so it is not scoped in on its own.

    Spice dual-home may add ``c{id}_{table}`` after solve; those appear in
    ``grounded_tables`` / ``column_context`` but not in
    ``schema_commitments``. They are kept only when the catalog is silent
    about them.
    """
    raw_commitments = state.get("schema_commitments")
    if raw_commitments is None:
        return list(grounded_tables)

    tables: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            tables.append(name)

    # The pinned catalog's committed slice wins over everything else.
    catalog_tables = _catalog_committed_tables(state)

    for item in raw_commitments:
        if hasattr(item, "table"):
            table = str(item.table or "").strip()
        elif isinstance(item, dict):
            table = str(item.get("table") or "").strip()
        else:
            continue
        if catalog_tables is not None and table.lower() not in catalog_tables:
            # Not part of the committed slice -- a stale projection.
            continue
        _add(table)

    for table in grounded_tables or []:
        name = str(table or "").strip()
        if catalog_tables is not None:
            # Only catalog-known extras (Spice dual-home) are admitted.
            if name.lower() not in catalog_tables:
                continue
        _add(name)
    return tables


def _catalog_committed_tables(state: NLSQLState) -> set[str] | None:
    """The committed table names from the pinned catalog, or None if absent."""
    raw_catalog = state.get("schema_catalog")
    if not raw_catalog:
        return None
    try:
        catalog = QuerySchemaCatalog.model_validate(raw_catalog)
    except Exception:
        return None
    names = {str(t or "").strip().lower() for t in catalog.committed_tables if t}
    return names or None


def _planner_column_context(
    state: NLSQLState,
    tables: list[str],
    fallback: dict,
) -> dict:
    """Prefer typed columns from the query-time catalog over name-only context.

    Tables missing from the MySQL-pinned catalog (Spice dual-home Mongo tables)
    fall back to ``column_context`` so the planner still sees ``loyalty_tier``.
    """
    raw_catalog = state.get("schema_catalog")
    if not raw_catalog:
        return fallback
    try:
        catalog = QuerySchemaCatalog.model_validate(raw_catalog)
    except Exception as exc:
        _log.warning("[planner] invalid schema_catalog; using column_context: %s", exc)
        return fallback

    columns: dict[str, list[dict]] = {}
    for table_name in tables:
        table = catalog.get_table(table_name)
        if table is None:
            raw_cols = fallback.get(table_name) or fallback.get(str(table_name))
            if raw_cols:
                columns[table_name] = [
                    {
                        "name": (c if isinstance(c, str) else str(c.get("name") or "")),
                        "type": None if isinstance(c, str) else c.get("type"),
                        "type_family": None,
                        "role": None,
                        "aggregation": None,
                        "semantic_label": None,
                    }
                    for c in raw_cols
                    if (c if isinstance(c, str) else c.get("name"))
                ]
            continue
        columns[table.name] = [
            {
                "name": column.name,
                "type": column.data_type,
                "type_family": column.type_family,
                "role": column.role,
                "aggregation": column.aggregation,
                "semantic_label": column.semantic_label,
            }
            for column in table.columns.values()
        ]
    return columns if columns else fallback


def _to_list(items) -> list:
    result = []
    for i in (items or []):
        if hasattr(i, "model_dump"):
            result.append(i.model_dump())
        elif isinstance(i, dict):
            result.append(i)
        else:
            result.append({"value": str(i)})
    return result


def _guard_mandatory_filter_join_membership(
    mandatory_filters: list[dict],
    state: NLSQLState,
    grounded_tables: list[str],
) -> None:
    """Log incomplete handoffs without letting planner grow the table set."""
    raw_commitments = state.get("schema_commitments")
    if raw_commitments is None:
        committed_tables = list(grounded_tables)
    else:
        committed_tables = [
            str(item.get("table") or "")
            for item in raw_commitments
            if isinstance(item, dict) and item.get("table")
        ]
    committed_keys = {table.lower() for table in committed_tables}
    for mandatory_filter in mandatory_filters:
        join_table = str(mandatory_filter.get("join_table") or "").strip()
        if (
            mandatory_filter.get("requires_join")
            and join_table
            and join_table.lower() not in committed_keys
        ):
            # Grounding is the sole commitment writer. Keep the filter text for
            # p3_planner, but never append its join table to grounded_tables here.
            _log.warning(
                "[planner] mandatory filter join table %r is not schema-committed; "
                "leaving grounded_tables unchanged",
                join_table,
            )


def _parse_json(content: str) -> dict:
    try:
        clean = re.sub(r"```[a-z]*", "", content).strip().strip("`")
        return json.loads(clean)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", content)
        return json.loads(m.group(0)) if m else {}


# ── Clarification / fingerprint helpers (Phase 1) ────────────────────────────

def _format_hard_constraints(clarification_notes: list) -> str:
    """Format answered clarifications as structured DECIDED lines for LLM prompts.

    Converts raw Q&A notes ("Questions asked: ...\nUser answered: ...") into
    "DECIDED: <question> → <answer>" lines so the LLM treats them as explicit
    decisions rather than advisory context.
    """
    if not clarification_notes:
        return "none"
    lines = []
    for note in clarification_notes:
        note = str(note or "").strip()
        if not note:
            continue
        if "User answered:" in note:
            q_part, _, a_part = note.partition("User answered:")
            q_text = q_part.replace("Questions asked:", "").strip().rstrip(";").strip()
            a_text = a_part.strip()
            lines.append(f"DECIDED: {q_text} → {a_text}")
        else:
            lines.append(f"DECIDED: {note}")
    return "\n".join(lines) if lines else "none"


def _question_signature(question: str) -> str:
    return " ".join(str(question or "").lower().split())


def _normalize_clarification_question(question) -> str:
    if isinstance(question, str):
        return question.strip()
    if isinstance(question, dict):
        return str(question.get("question_text") or question.get("question") or "").strip()
    return str(question or "").strip()


def _is_false_datasource_clarification(question: str, grounded_tables: list) -> bool:
    if not grounded_tables or not question:
        return False
    return bool(_DATASOURCE_CLARIFICATION_RE.search(question))


def _sanitize_planner_clarifications(
    questions: list,
    *,
    query: str,
    grounded_tables: list,
    kb_degraded: bool,
) -> list[str]:
    """Drop bogus/defaultable prompts and keep at most one business question per turn."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in questions or []:
        q = _normalize_clarification_question(raw)
        if not q:
            continue
        sig = _question_signature(q)
        if sig in seen:
            continue
        if _is_false_datasource_clarification(q, grounded_tables):
            _log.info("[planner] dropping false datasource clarification: %s", q[:100])
            continue
        if should_suppress_defaultable_clarification(q, query):
            _log.info("[planner] dropping defaultable clarification: %s", q[:100])
            continue
        seen.add(sig)
        cleaned.append(q)

    if kb_degraded and grounded_tables and not cleaned:
        _log.warning(
            "[planner] KB retrieval degraded but tables grounded — skipping clarification"
        )

    return cleaned[:MAX_CLARIFICATION_QUESTIONS_PER_TURN]


def _kb_retrieval_degraded(kb_results: dict) -> bool:
    meta = kb_results.get("_kb_meta") if isinstance(kb_results, dict) else None
    if not isinstance(meta, dict):
        return False
    return bool(meta.get("failed_tools"))


def _format_asked_questions(asked_questions: list) -> str:
    """Format planner_asked_questions as Q+A pairs for the synthesis prompt."""
    lines = []
    for item in asked_questions or []:
        if not isinstance(item, dict):
            continue
        q = (item.get("question") or "").strip()
        a = (item.get("answer") or "").strip()
        if not q:
            continue
        lines.append(f"- Q: {q}")
        lines.append(f"  A: {a if a else '(no answer yet)'}")
    return "\n".join(lines) if lines else "none"


def _existing_question_signatures(asked_questions: list) -> set[str]:
    signatures: set[str] = set()
    for item in asked_questions or []:
        if isinstance(item, dict) and item.get("signature"):
            signatures.add(str(item["signature"]))
        elif item and not isinstance(item, dict):
            signatures.add(str(item))
    return signatures


def _normalize_for_fingerprint(obj):
    if hasattr(obj, "model_dump"):
        return _normalize_for_fingerprint(obj.model_dump())
    if isinstance(obj, dict):
        return {k: _normalize_for_fingerprint(v) for k, v in sorted(obj.items())}
    if isinstance(obj, set):
        normalized = [_normalize_for_fingerprint(i) for i in obj]
        return sorted(normalized, key=lambda x: json.dumps(x, default=str))
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_fingerprint(i) for i in obj]
    return obj


def _plan_fingerprint(
    investigation_plan: dict,
    grounded_tables: list,
    join_conditions: list,
    mandatory_filters: list,
    clarification_notes: list,
) -> str:
    # Hash only deterministic structural decisions — exclude LLM prose fields
    # (investigation_plan narrative, execution_checklist) that get reworded on every
    # re-synthesis and would produce a different hash for semantically identical plans.
    payload = _normalize_for_fingerprint({
        "grounded_tables":    grounded_tables,
        "join_conditions":    join_conditions,
        "aggregation":        (investigation_plan or {}).get("aggregation", "none"),
        "is_multi_step":      (investigation_plan or {}).get("is_multi_step", False),
        "mandatory_filters":  mandatory_filters,
        "clarification_notes": clarification_notes,
    })
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:16]


# ── Step 1: Tool selection ────────────────────────────────────────────────────

async def _select_tools(
    query: str,
    intent: dict,
    grounded_tables: list,
    column_context: dict,
    clarification_notes: list,
    feedback_rules: list[str] | None = None,
) -> list[str]:
    rules_block = "\n".join(f"- {r}" for r in (feedback_rules or [])) or "none"
    try:
        llm = get_llm_lite()
        prompt = TOOL_SELECTION_PROMPT.format(
            query=query,
            intent_json=json.dumps(intent, indent=2),
            tables=grounded_tables,
            column_sample=json.dumps(_column_sample(column_context), indent=2),
            corrections=_format_hard_constraints(clarification_notes),
            feedback_rules=rules_block,
        )
        response = await llm.ainvoke([
            {"role": "system", "content": "Return JSON only."},
            {"role": "user",   "content": prompt},
        ])
        data  = _parse_json(getattr(response, "content", "") or "")
        tools = [t for t in (data.get("tools") or []) if t in _TOOL_CONFIG]
        _log.info("[planner] selected tools: %s", tools)
        return tools
    except Exception as e:
        _log.warning("[planner] tool selection failed, using defaults: %s", e)
        return ["search_metrics", "search_business_rules"]


# ── Step 2: Build pure natural language retrieval phrases ────────────────────

def _nl_phrase(
    record_type: str,
    query: str,
    intent: dict,
    grounded_tables: list,
    feedback_rules: list[str] | None = None,
) -> str:
    """Pure English retrieval phrase — no SQL operators, no schema references.

    Qdrant dense search works on semantic similarity, so plain NL phrases that
    describe WHAT we're looking for retrieve better than SQL-pattern mimicry.
    feedback_rules are injected into the constraint phrase so Qdrant can match
    rules the admin has distilled from past corrections.
    """
    metric     = (intent.get("metric") or "").strip()
    entities   = " ".join(intent.get("key_entities") or []).strip()
    dimensions = " ".join(intent.get("dimensions") or []).strip()
    tables_str = ", ".join(grounded_tables[:4]) if grounded_tables else "relevant tables"
    subject    = entities or metric or query

    if record_type == "constraint":
        rules_ctx = ""
        if feedback_rules:
            # Include first 2 rules as context so the vector query captures
            # the business domain described in past corrections.
            rules_ctx = " " + " ".join([r.get("text", "") for r in feedback_rules[:2] if r.get("text")])
        return (
            f"data restrictions and filter rules for {tables_str}. "
            f"Mandatory conditions, exclusion rules, allowed values, "
            f"data governance filters, required business conditions. {query}{rules_ctx}"
        )
    if record_type == "metric":
        return (
            f"business metric or calculation: {metric or subject}. "
            f"Aggregation, total, count, or sum for {dimensions or tables_str}"
        )
    if record_type == "business_rule":
        return (
            f"business governance rule or policy for {subject}. "
            f"Eligibility conditions, data classification, tiers, access logic"
        )
    if record_type == "derived_logic":
        return (
            f"calculated column or conditional expression for {subject}. "
            f"Transformation, case when logic, computed field"
        )
    if record_type == "role_mapping":
        return f"role or access level mapping for {subject}"
    if record_type == "flow":
        return f"process flow or workflow stages for {subject}"
    if record_type == "kpi":
        return (
            f"key performance indicator or target for {metric or subject}. "
            f"Performance goal, threshold, benchmark"
        )
    return query


def _build_retrieval_phrases(
    query: str,
    selected_tools: list[str],
    intent: dict,
    grounded_tables: list,
    existing_phrases: dict,
    feedback_rules: list[str] | None = None,
) -> dict:
    # Always include constraint — needed for mandatory filter semantic pass even
    # when search_constraints was not selected.
    needed_types = list({
        _TOOL_CONFIG[t]["record_type"]
        for t in selected_tools
        if _TOOL_CONFIG[t].get("record_type")
    })
    if "constraint" not in existing_phrases and "constraint" not in needed_types:
        needed_types.append("constraint")

    new_phrases = {
        rt: _nl_phrase(rt, query, intent, grounded_tables, feedback_rules)
        for rt in needed_types
        if rt not in existing_phrases
    }
    return {**existing_phrases, **new_phrases}


# ── Step 3: KB retrieval ──────────────────────────────────────────────────────

_JOIN_PRED_RE = re.compile(r'^\s*\w+\.\w+\s*=\s*\w+\.\w+\s*$')


def _looks_like_sql_filter(s: str) -> bool:
    """True if string is a real SQL filter condition (not a join predicate)."""
    if not s or s.lstrip().startswith("--"):
        return False
    if _JOIN_PRED_RE.match(s):
        return False
    return bool(re.search(
        r'\bIS\s+(NOT\s+)?NULL\b|'
        r'\bIN\s*\(|'
        r'(?<![a-zA-Z])(!=|<>|<=|>=|<(?!<)|>(?!>))(?![a-zA-Z])|'
        r"(?<![a-zA-Z])=\s*['\d]",
        s, re.IGNORECASE,
    ))


async def _fetch_kb_results(
    selected_tools: list[str],
    retrieval_phrases: dict,
    grounded_tables: list,
    company_code: str,
    connection_id: str,
) -> dict:
    adapter = KBAdapter()
    failed_tools: list[str] = []

    async def _safe_call(tool_name: str):
        cfg    = _TOOL_CONFIG[tool_name]
        method = getattr(adapter, cfg["method"])
        record_type = cfg["record_type"]
        try:
            if tool_name == "search_mandatory_filters":
                raw = await method(
                    tables=grounded_tables, company_code=company_code, connection_id=connection_id,
                )
            else:
                search_q = retrieval_phrases.get(record_type, "")
                kwargs = dict(
                    query=search_q, company_code=company_code, connection_id=connection_id, top_k=8,
                )
                if cfg.get("needs_tables"):
                    kwargs["tables"] = grounded_tables
                raw = await method(**kwargs)
            return tool_name, _to_list(raw)
        except Exception as e:
            failed_tools.append(tool_name)
            _log.warning("[planner] %s failed: %s", tool_name, e)
            return tool_name, []

    pairs = await asyncio.gather(*[_safe_call(t) for t in selected_tools])
    results: dict = {}
    for tool_name, data in pairs:
        key = tool_name.replace("search_", "")
        results[key] = data

    if failed_tools:
        results["_kb_meta"] = {
            "failed_tools": failed_tools,
            "total_tools": len(selected_tools),
        }

    return results


# ── Step 4: Plan synthesis ────────────────────────────────────────────────────

_DEFAULT_PLAN = {
    "subcomponents":         [],
    "join_strategy":         "",
    "retrieval_targets":     [],
    "aggregation":           "none",
    "is_multi_step":         False,
    "clarification_questions": [],
    "execution_checklist":   [],
}


async def _synthesize_plan(
    query: str,
    intent: dict,
    grounded_tables: list,
    join_conditions: list,
    column_context: dict,
    retrieval_phrases: dict,
    kb_results: dict,
    filter_hints: list,
    clarification_notes: list,
    feedback_rules: list[str] | None = None,
    gap_fill_instructions: str = "",
    asked_questions: list | None = None,
) -> tuple[dict, list]:
    """Returns (investigation_plan, execution_checklist).

    investigation_plan — consumed by kb_agent (retrieval_targets) and assembler.
    execution_checklist — consumed by phase4_context_validator to verify assembled
    context covers every step before SQL generation starts.
    """
    rules_block = "\n".join(f"- {r}" for r in (feedback_rules or [])) or "none"
    kb_for_prompt = dict(kb_results or {})
    kb_meta = kb_for_prompt.pop("_kb_meta", None) or {}
    kb_degraded = bool(kb_meta.get("failed_tools"))
    datasource_note = "none"
    if grounded_tables:
        datasource_note = (
            "A database connection is ACTIVE. Grounded tables are already connected — "
            "NEVER ask the user to connect or provide a data source."
        )
    kb_retrieval_note = "none"
    if kb_degraded and grounded_tables:
        kb_retrieval_note = (
            "KB retrieval had transient failures (e.g. embedding rate limits). "
            "Empty KB context does NOT mean the data source is disconnected. "
            "Proceed with grounded tables and column context; only ask genuine business ambiguities."
        )
    try:
        llm    = get_llm_lite()
        prompt = PLAN_SYNTHESIS_PROMPT.format(
            query=query,
            intent_json=json.dumps(intent, indent=2),
            tables=grounded_tables,
            joins_json=json.dumps(join_conditions, indent=2),
            columns_json=json.dumps(_column_sample(column_context), indent=2),
            kb_json=json.dumps(kb_for_prompt, indent=2),
            filter_hints=filter_hints or "none",
            corrections=_format_hard_constraints(clarification_notes),
            already_asked=_format_asked_questions(asked_questions),
            feedback_rules=rules_block,
            gap_fill_instructions=gap_fill_instructions or "none",
            datasource_note=datasource_note,
            kb_retrieval_note=kb_retrieval_note,
        )
        response = await llm.ainvoke([
            {"role": "system", "content": "Return JSON only."},
            {"role": "user",   "content": prompt},
        ])
        data = _parse_json(getattr(response, "content", "") or "")
        plan = {**_DEFAULT_PLAN, **{k: v for k, v in data.items() if v is not None}}

        # Pull execution_checklist out of plan — it's validator-side data, not assembler-side.
        execution_checklist = plan.pop("execution_checklist", []) or []
        if not isinstance(execution_checklist, list):
            execution_checklist = []

        _log.info(
            "[planner] plan: subcomponents=%d aggregation=%s multi_step=%s clarq=%d checklist=%d",
            len(plan.get("subcomponents", [])),
            plan.get("aggregation"),
            plan.get("is_multi_step"),
            len(plan.get("clarification_questions", [])),
            len(execution_checklist),
        )
        return plan, execution_checklist
    except Exception as e:
        _log.warning("[planner] plan synthesis failed: %s", e)
        return dict(_DEFAULT_PLAN), []


def _clean_fallback_name(name: str) -> str:
    """Fallback helper to capitalize and format table/column names."""
    if not name:
        return ""
    # Remove technical suffixes
    for suffix in ["_fk", "_id", "_tbl", "_table"]:
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    words = name.replace("_", " ").split()
    # If a word is 2 letters (like po, kb, id), make it uppercase. Otherwise Title Case.
    return " ".join([w.upper() if len(w) <= 2 else w.capitalize() for w in words])


async def _build_markdown_doc(
    query: str,
    grounded_tables: list,
    join_conditions: list,
    kb_results: dict,
    investigation_plan: dict,
    clarification_questions: list,
) -> str:
    biz_rules = kb_results.get("business_rules") or []
    mand_filters = kb_results.get("mandatory_filters") or []
    metrics = kb_results.get("metrics") or []
    subcomponents = investigation_plan.get("subcomponents") or []
    join_strategy = (investigation_plan.get("join_strategy") or "").strip()
    agg = investigation_plan.get("aggregation") or "none"

    # 1. Try LLM for generalized, context-aware semi-technical formatting
    try:
        llm = get_llm_lite()
        prompt = QUERY_PLAN_FORMATTING_PROMPT.format(
            query=query,
            tables=json.dumps(grounded_tables),
            joins=json.dumps(join_conditions),
            computations=json.dumps(subcomponents),
            join_strategy=join_strategy,
            aggregation=agg,
            business_rules=json.dumps(biz_rules),
            filters=json.dumps(mand_filters),
            metrics=json.dumps(metrics),
        )
        response = await llm.ainvoke([
            {"role": "system", "content": "Return Markdown only. Do not wrap in markdown code blocks."},
            {"role": "user", "content": prompt}
        ])
        markdown_doc = (getattr(response, "content", "") or "").strip()
    except Exception as e:
        _log.warning("[planner] fallback to local semi-technical plan formatting due to LLM failure: %s", e)
        # 2. Local fallback semi-technical formatting (robust rules)
        lines = [f"## Query Plan\n**Your query:** {query}\n", "### Data sources used"]
        for t in grounded_tables:
            lines.append(f"- **{_clean_fallback_name(t)}**")

        if join_conditions:
            lines.append("\n### How the data is connected")
            for j in join_conditions:
                from_t = _clean_fallback_name(j.get('from_table', ''))
                from_c = _clean_fallback_name(j.get('from_col', ''))
                to_t = _clean_fallback_name(j.get('to_table', ''))
                to_c = _clean_fallback_name(j.get('to_col', ''))
                lines.append(f"- **{from_t}** connects to **{to_t}** via {from_c}")

        if subcomponents:
            lines.append("\n### What will be computed")
            for s in subcomponents:
                lines.append(f"- {s}")

        if join_strategy:
            lines.append(f"\n**Path strategy:** {join_strategy}")

        if agg and agg != "none":
            agg_map = {
                "group": "Grouped breakdown",
                "sum": "Total (Sum)",
                "count": "Total Count",
                "avg": "Average",
                "min": "Minimum value",
                "max": "Maximum value"
            }
            lines.append(f"**Aggregation format:** {agg_map.get(agg.lower(), agg)}")

        if biz_rules:
            lines.append("\n### Business rules that apply")
            for r in biz_rules[:3]:
                desc = r.get("description") or r.get("rule_text") or str(r)
                lines.append(f"- {desc}")

        # Filter out system housekeeping soft-delete filters
        non_housekeeping_filters = []
        for f in mand_filters:
            desc = f.get("description") or f.get("filter_text") or str(f)
            if "deleted_at is null" not in desc.lower() and "deleted_at" not in desc.lower():
                non_housekeeping_filters.append(desc)

        if non_housekeeping_filters:
            lines.append("\n### Filters applied")
            for f in non_housekeeping_filters[:5]:
                lines.append(f"- {f}")

        if metrics:
            lines.append("\n### Metrics / definitions found")
            for m in metrics[:3]:
                name = m.get("name") or m.get("metric_name") or ""
                desc = m.get("description") or ""
                lines.append(f"- **{name}**: {desc}" if name else f"- {desc}")

        markdown_doc = "\n".join(lines)

    # 3. Append clarification questions if any
    if clarification_questions:
        lines = [markdown_doc, "\n### Questions for you"]
        for q in clarification_questions:
            lines.append(f"- {q}")
        lines.append(
            "\nPlease answer the questions above, or reply **approve** to proceed as-is."
        )
        markdown_doc = "\n".join(lines)
    else:
        markdown_doc = markdown_doc + "\n\n---\nDoes this look right? Reply **approve** to proceed or describe any corrections."

    return markdown_doc


def _build_questions_doc(query: str, clarification_questions: list) -> str:
    """Questions-only message shown before the plan when the planner is uncertain."""
    q = _normalize_clarification_question(
        clarification_questions[0] if clarification_questions else ""
    )
    if not q:
        return ""
    return (
        f"**Your query:** {query}\n\n"
        f"Before I build the plan, one quick question:\n\n"
        f"{q}\n\n"
        f"Please answer so I can build the right plan for you."
    )


# ── Gap-fill delta helper (Fix 2) ────────────────────────────────────────────

async def _apply_gap_fill_delta(
    investigation_plan: dict,
    execution_checklist: list,
    gap_fill_instructions: str,
    feedback_rules: list[str] | None = None,
) -> tuple[dict, list]:
    """Targeted delta: amend only the checklist steps that cover the identified gap."""
    try:
        llm    = get_llm_lite()
        prompt = GAP_FILL_DELTA_PROMPT.format(
            checklist_json=json.dumps(execution_checklist, indent=2),
            aggregation=investigation_plan.get("aggregation", "none"),
            is_multi_step=investigation_plan.get("is_multi_step", False),
            join_strategy=(investigation_plan.get("join_strategy") or ""),
            gap_fill_instructions=gap_fill_instructions,
        )
        response = await llm.ainvoke([
            {"role": "system", "content": "Return JSON only."},
            {"role": "user",   "content": prompt},
        ])
        data = _parse_json(getattr(response, "content", "") or "")
        updated = data.get("execution_checklist")
        if updated and isinstance(updated, list):
            _log.info("[planner] gap_fill_delta applied: %d checklist steps", len(updated))
            return investigation_plan, updated
    except Exception as e:
        _log.warning("[planner] gap_fill_delta failed, keeping original checklist: %s", e)
    return investigation_plan, execution_checklist


# ── Main node ─────────────────────────────────────────────────────────────────

async def planner_node(state: NLSQLState) -> dict:
    query           = state.get("query", "")
    intent          = state.get("structured_intent") or {}
    company_code    = state.get("company_code", "")
    connection_id   = state.get("connection_id", "")
    grounded_projection = state.get("grounded_tables") or []
    grounded_tables = _committed_table_scope(state, grounded_projection)
    join_conditions = state.get("join_conditions") or []
    column_context  = _planner_column_context(
        state,
        grounded_tables,
        state.get("column_context") or {},
    )
    hints           = state.get("hints") or {}
    filter_hints    = hints.get("filter_hints") or []
    transformed_queries = state.get("transformed_queries") or {}
    feedback_rules  = list(state.get("feedback_rules") or [])
    _log.info("[planner] feedback_rules received: count=%d rules=%s", len(feedback_rules), feedback_rules)
    complexity      = intent.get("complexity", "simple")

    clarification_count = state.get("planner_clarification_count") or 0
    clarification_notes = list(state.get("planner_clarification_notes") or [])
    gap_fill_instructions = state.get("gap_fill_instructions") or ""
    asked_questions = [dict(r) if isinstance(r, dict) else r for r in (state.get("planner_asked_questions") or [])]
    clarification_pairs = list(state.get("clarification_pairs") or [])

    # Synchronize any clarifications recorded from mini_explainer or validator
    existing_sigs = _existing_question_signatures(asked_questions)
    for pair in clarification_pairs:
        if isinstance(pair, dict) and pair.get("question") and pair.get("answer"):
            q_text = str(pair["question"]).strip()
            a_text = str(pair["answer"]).strip()
            qa_note = f"Questions asked: {q_text}\nUser answered: {a_text}"
            if qa_note not in clarification_notes:
                clarification_notes.append(qa_note)
            sig = _question_signature(q_text)
            if sig not in existing_sigs:
                existing_sigs.add(sig)
                asked_questions.append({"signature": sig, "question": q_text, "answer": a_text})

    # ── Pending clarification: handle user answer before any LLM/KB work ─────────
    pending_clarification = state.get("planner_pending_clarification")
    if pending_clarification:
        pend_markdown   = pending_clarification.get("markdown", "")
        pend_questions  = pending_clarification.get("questions", [])
        pend_signatures = set(pending_clarification.get("signatures", []))
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification required",
            {
                "query": query,
                "clarification_question": " | ".join(str(q) for q in pend_questions),
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )

        pend_questions = pend_questions[:MAX_CLARIFICATION_QUESTIONS_PER_TURN]
        primary_question = _normalize_clarification_question(
            pend_questions[0] if pend_questions else ""
        )

        raw_answer = interrupt({
            "type":                    "plan_clarification",
            "question":                primary_question,
            "markdown":                pend_markdown,
            "source":                  "planner",
            "clarification_count":     clarification_count,
            "clarification_questions": pend_questions,
            "has_clarifications":      bool(pend_questions),
        })

        if isinstance(raw_answer, dict):
            clar_answer = (raw_answer.get("correction") or raw_answer.get("message") or "").strip()
        else:
            clar_answer = str(raw_answer).strip()
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification response received",
            {
                "original_query": query,
                "clarification_answer": clar_answer,
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )

        updated_notes = clarification_notes
        updated_count = clarification_count
        updated_asked = [dict(r) if isinstance(r, dict) else r for r in asked_questions]
        clarification_pairs = list(state.get("clarification_pairs") or [])

        if clar_answer:
            q_block = " | ".join(pend_questions)
            qa_note = f"Questions asked: {q_block}\nUser answered: {clar_answer}"
            updated_notes = clarification_notes + [qa_note]
            updated_count = clarification_count + 1
            clarification_pairs.append({
                "question": q_block,
                "answer": clar_answer,
            })
            for rec in updated_asked:
                if isinstance(rec, dict) and rec.get("signature") in pend_signatures:
                    rec["answer"] = clar_answer

        si = dict(state.get("structured_intent") or {})
        intent_update: dict = {}
        if clar_answer:
            refresh_state = {
                **state,
                "planner_clarification_notes": updated_notes,
            }
            intent_update = await refresh_intent_after_clarification(
                refresh_state,
                "planner",
                new_clarification=clar_answer,
            )
        refreshed_intent = intent_update.get("structured_intent", si)
        reground = bool(clar_answer) and grounding_inputs_changed(si, refreshed_intent)
        result = {
            "planner_pending_clarification": None,
            "planner_clarification_count":   updated_count,
            "planner_clarification_notes":   updated_notes,
            "planner_asked_questions":       updated_asked,
            "clarification_pairs":           clarification_pairs,
            "structured_intent":             refreshed_intent,
            "session_goal":                  intent_update.get("session_goal", state.get("session_goal", "")),
            "plan_approved":                 False,
        }
        if reground:
            _log.info(
                "[planner] clarification expanded grounding inputs → replan_grounding"
            )
            result.update(reground_state_updates(
                {**state, "structured_intent": refreshed_intent},
                extra_notes=[clar_answer] if clar_answer else None,
            ))
        return result

    # ── Pending preview: handle user response before any LLM/KB work ─────────
    pending_preview = state.get("planner_pending_preview")
    if pending_preview:
        pend_markdown   = pending_preview.get("markdown", "")
        pend_complexity = pending_preview.get("complexity", complexity)

        await adispatch_custom_event("plan_preview", {
            "type":       "plan_preview",
            "markdown":   pend_markdown,
            "complexity": pend_complexity,
        })

        prev_answer = interrupt({
            "type":                    "plan_preview",
            "markdown":                pend_markdown,
            "complexity":              pend_complexity,
            "source":                  "planner",
            "clarification_count":     clarification_count,
            "clarification_questions": [],
            "has_clarifications":      False,
        })

        if isinstance(prev_answer, dict):
            prev_approved   = prev_answer.get("approved", False)
            prev_correction = (prev_answer.get("correction") or prev_answer.get("message") or "").strip()
        else:
            prev_approved = _is_affirmative_preview_answer(prev_answer)
            prev_correction = str(prev_answer).strip() if not prev_approved else ""

        if prev_approved:
            fingerprint = pending_preview.get("fingerprint", "")
            _log.info("[planner] plan preview approved — committing stored plan (fingerprint=%s)", fingerprint)
            return {
                "investigation_plan":                pending_preview["investigation_plan"],
                "execution_checklist":               pending_preview["execution_checklist"],
                "planner_context":                   pending_preview["planner_context"],
                "plan_approved":                     True,
                "context_decision":                  None,
                "planner_reviewed_plan_fingerprint": fingerprint,
                "planner_pending_preview":           None,
                "planner_clarification_count":       clarification_count,
                "planner_clarification_notes":       clarification_notes,
            }

        # User provided correction — route back for re-synthesis without inline LLM call
        updated_notes_prev = clarification_notes
        updated_count_prev = clarification_count
        si_prev = dict(state.get("structured_intent") or {})
        intent_update_prev: dict = {}
        if prev_correction:
            updated_notes_prev = clarification_notes + [prev_correction]
            updated_count_prev = clarification_count + 1
            refresh_state = {
                **state,
                "planner_clarification_notes": updated_notes_prev,
            }
            intent_update_prev = await refresh_intent_after_clarification(
                refresh_state,
                "planner_preview",
                new_clarification=prev_correction,
            )

        _log.info(
            "[planner] plan correction=%r — routing back for re-synthesis",
            prev_correction[:120] if prev_correction else "",
        )
        return {
            "planner_pending_preview":         None,
            "planner_clarification_notes":     updated_notes_prev,
            "planner_clarification_count":     updated_count_prev,
            "structured_intent":               intent_update_prev.get("structured_intent", si_prev),
            "session_goal":                    intent_update_prev.get("session_goal", state.get("session_goal", "")),
            "plan_approved":                   False,
            "context_decision":                None,
        }

    await adispatch_custom_event("planner_start", {
        "complexity":          complexity,
        "grounded_tables":     grounded_tables,
        "clarification_loop":  clarification_count,
        "feedback_rules":      len(feedback_rules),
        "gap_fill_present":    bool(gap_fill_instructions),
        "message":             "Planning how to answer using your knowledge base...",
    })
    if gap_fill_instructions:
        _log.info("[planner] gap_fill_instructions from phase4: %r", gap_fill_instructions[:200])

    # ── Fix 2: Reuse committed plan on phase4 re-entry ───────────────────────
    # When the planner re-enters from phase4 after a plan was already approved,
    # skip full synthesis (which re-runs LLM and invents new clarification questions).
    # Instead, reuse the committed plan and apply only a targeted delta if phase4
    # flagged a specific missing context item.
    context_decision     = state.get("context_decision") or ""
    reviewed_fingerprint = state.get("planner_reviewed_plan_fingerprint") or ""
    came_from_phase4     = bool(reviewed_fingerprint) and context_decision in ("replan", "replan_planner")

    has_resolved_clarifications = bool(clarification_notes) or any(
        isinstance(pair, dict) and str(pair.get("answer") or "").strip()
        for pair in clarification_pairs
    )

    _log.debug(
        "[planner] entry: came_from_phase4=%s context_decision=%r reviewed_fp=%r "
        "replan_count=%d clar_count=%d clar_notes=%d gap_fill=%s",
        came_from_phase4, context_decision, reviewed_fingerprint or "—",
        state.get("replan_count") or 0,
        clarification_count, len(clarification_notes),
        bool(gap_fill_instructions),
    )

    if came_from_phase4:
        _log.info(
            "[planner] phase4 re-entry (decision=%s, reviewed_fp=%s) — "
            "reusing committed plan, skipping synthesis",
            context_decision, reviewed_fingerprint,
        )
        investigation_plan  = dict(state.get("investigation_plan") or {})
        execution_checklist = list(state.get("execution_checklist") or [])
        committed_ctx       = dict(state.get("planner_context") or {})
        kb_results          = dict(committed_ctx.get("kb_results") or {})
        selected_tools      = list(committed_ctx.get("selected_tools") or [])
        retrieval_phrases   = dict(committed_ctx.get("retrieval_queries") or {})

        if gap_fill_instructions:
            investigation_plan, execution_checklist = await _apply_gap_fill_delta(
                investigation_plan, execution_checklist, gap_fill_instructions, feedback_rules
            )
            _log.info(
                "[planner] FIX2 came_from_phase4: gap_fill_delta applied → checklist now %d steps",
                len(execution_checklist),
            )
        else:
            _log.info(
                "[planner] FIX2 came_from_phase4: no gap_fill — committed plan reused unchanged "
                "(tables=%s aggregation=%s is_multi_step=%s)",
                list((state.get("planner_context") or {}).get("grounded_tables") or investigation_plan.get("subcomponents") or []),
                investigation_plan.get("aggregation"),
                investigation_plan.get("is_multi_step"),
            )

        clarification_questions = list(investigation_plan.pop("clarification_questions", []) or [])
        clarification_questions = _sanitize_planner_clarifications(
            clarification_questions,
            query=query,
            grounded_tables=grounded_tables,
            kb_degraded=_kb_retrieval_degraded(kb_results),
        )
        if has_resolved_clarifications and clarification_questions:
            _log.info(
                "[planner] prior clarifications present — suppressing %d follow-up question(s)",
                len(clarification_questions),
            )
            clarification_questions = []
        planner_context = {
            **committed_ctx,
            "investigation_plan":      investigation_plan,
            "clarification_count":     clarification_count,
            "clarification_notes":     clarification_notes,
            "clarification_questions": clarification_questions,
        }

        _plan_msg = f"Planned {len(execution_checklist)} execution step(s)."
        await narrate_step("planner", _plan_msg)
        await adispatch_custom_event("planner_complete", {
            "selected_tools":        selected_tools,
            "kb_keys":               list(kb_results.keys()),
            "subcomponents":         len(investigation_plan.get("subcomponents") or []),
            "checklist_steps":       len(execution_checklist),
            "complexity":            complexity,
            "has_clarifications":    bool(clarification_questions),
            "message":               _plan_msg,
            "reused_committed_plan": True,
        })

    else:
        # ── Step 1: Tool selection ────────────────────────────────────────────
        _constraints = _format_hard_constraints(clarification_notes)
        if _constraints != "none":
            _log.info("[planner] FIX3a hard constraints → LLM: %s", _constraints)
        else:
            _log.debug("[planner] FIX3a hard constraints: none (no prior clarifications)")

        selected_tools = await _select_tools(
            query, intent, grounded_tables, column_context, clarification_notes,
            feedback_rules=feedback_rules,
        )
        # Always fetch all KB categories — LLM selection is advisory only.
        # search_mandatory_filters prepended (highest priority); rest appended if missing.
        _ALWAYS_FETCH = [
            "search_metrics",
            "search_kpis",
            "search_business_rules",
            "search_constraints",
            "search_derived_logic",
            "search_role_mapping",
            "search_flows",
        ]
        if "search_mandatory_filters" not in selected_tools:
            selected_tools = ["search_mandatory_filters"] + selected_tools
        for tool in _ALWAYS_FETCH:
            if tool not in selected_tools:
                selected_tools = selected_tools + [tool]

        # ── Step 2: Query decompose ───────────────────────────────────────────
        retrieval_phrases = _build_retrieval_phrases(
            query, selected_tools, intent, grounded_tables, transformed_queries,
            feedback_rules=feedback_rules,
        )

        # ── Step 3: KB retrieval ──────────────────────────────────────────────
        kb_results = await _fetch_kb_results(
            selected_tools, retrieval_phrases, grounded_tables, company_code, connection_id
        )
        _guard_mandatory_filter_join_membership(
            list(kb_results.get("mandatory_filters") or []),
            state,
            grounded_tables,
        )

        # ── Step 4: Plan synthesis ────────────────────────────────────────────
        investigation_plan, execution_checklist = await _synthesize_plan(
            query, intent, grounded_tables, join_conditions, column_context,
            retrieval_phrases, kb_results, filter_hints, clarification_notes,
            feedback_rules=feedback_rules,
            gap_fill_instructions=gap_fill_instructions,
            asked_questions=asked_questions,
        )
        clarification_questions = investigation_plan.pop("clarification_questions", []) or []
        clarification_questions = _sanitize_planner_clarifications(
            clarification_questions,
            query=query,
            grounded_tables=grounded_tables,
            kb_degraded=_kb_retrieval_degraded(kb_results),
        )
        if has_resolved_clarifications and clarification_questions:
            _log.info(
                "[planner] prior clarifications present — suppressing %d follow-up question(s)",
                len(clarification_questions),
            )
            clarification_questions = []

        # Technical JSON passed downstream to assembler
        planner_context = {
            "grounded_tables":    grounded_tables,
            "join_conditions":    join_conditions,
            "column_context":     column_context,
            "selected_tools":     selected_tools,
            "retrieval_queries":  retrieval_phrases,
            "kb_results":         kb_results,
            "filter_hints":       filter_hints,
            "investigation_plan": investigation_plan,
            "clarification_count": clarification_count,
            "clarification_notes": clarification_notes,
            "clarification_questions": clarification_questions,
        }

        _plan_msg = (
            f"Planned {len(execution_checklist)} execution step(s) "
            f"using {len(selected_tools)} knowledge lookup(s)."
        )
        await narrate_step("planner", _plan_msg)
        await adispatch_custom_event("planner_complete", {
            "selected_tools":        selected_tools,
            "kb_keys":               list(kb_results.keys()),
            "subcomponents":         len(investigation_plan.get("subcomponents") or []),
            "checklist_steps":       len(execution_checklist),
            "complexity":            complexity,
            "has_clarifications":    bool(clarification_questions),
            "message":               _plan_msg,
        })

    # ── Step 5: Simple queries ────────────────────────────────────────────────
    # If no clarification questions → silent proceed (mini_explainer handles basic ambiguity).
    # If planner found deeper KB-based ambiguity (e.g. multiple matching metrics) → ask user.
    if complexity == "simple" and not clarification_questions:
        _log.info("[planner] simple query, no clarification questions — silent proceed")
        return {
            "investigation_plan":          investigation_plan,
            "execution_checklist":         execution_checklist,
            "planner_context":             planner_context,
            "plan_approved":               True,
            "context_decision":            None,
            "planner_clarification_count": clarification_count,
            "planner_clarification_notes": clarification_notes,
        }

    if has_resolved_clarifications and not state.get("bypass_interrupts"):
        fingerprint = _plan_fingerprint(
            investigation_plan, grounded_tables, join_conditions,
            (kb_results or {}).get("mandatory_filters") or [],
            clarification_notes,
        )
        _log.info(
            "[planner] prior clarifications resolved — auto-approving plan (fingerprint=%s)",
            fingerprint,
        )
        return {
            "investigation_plan":                investigation_plan,
            "execution_checklist":               execution_checklist,
            "planner_context":                   planner_context,
            "plan_approved":                     True,
            "context_decision":                  None,
            "planner_reviewed_plan_fingerprint": fingerprint,
            "planner_clarification_count":       clarification_count,
            "planner_clarification_notes":       clarification_notes,
        }

    # ── Clarification questions: store as pending, return without interrupt ───
    if clarification_questions and not state.get("bypass_interrupts"):
        # Feedback regeneration is non-interactive (background Celery task with no
        # frontend). Bypass all clarifications and the subsequent preview interrupt
        # so the plan proceeds to phase3_assembler → sql_n_best_generator pipeline.
        if state.get("feedback_context"):
            _fc = state.get("feedback_context", {})
            _log.info(
                "[planner] Clarification block FIRED — clearing %d clarification(s), "
                "feedback_id=%s original_query=%.80r",
                len(clarification_questions),
                _fc.get('feedback_id'),
                _fc.get('original_query', ''),
            )
            clarification_questions = []
        else:
            existing_sigs = _existing_question_signatures(asked_questions)
            new_questions = [q for q in clarification_questions if _question_signature(q) not in existing_sigs]

            if new_questions and clarification_count < MAX_CLARIFICATIONS:
                _log.info(
                    "[planner] %d new clarification question(s) — storing pending, returning for next pass",
                    len(new_questions),
                )
                log_chat_history_debug(
                    state.get("db_session_id") or 0,
                    "Early return detected",
                    {
                        "location": "nlsql.supervisor.planner",
                        "reason": "stored planner clarification pending and returned before SQL generation",
                        "query": query,
                        "clarification_question": " | ".join(str(q) for q in new_questions),
                        "session_id": state.get("db_session_id"),
                        "conversation_id": f"sess_{state.get('db_session_id')}",
                    },
                )
                new_sigs = [_question_signature(q) for q in new_questions]
                questions_md = _build_questions_doc(query, new_questions)
                new_asked = asked_questions + [
                    {"signature": sig, "question": q, "answer": None}
                    for sig, q in zip(new_sigs, new_questions)
                ]
                return {
                    "planner_pending_clarification": {
                        "questions":  new_questions,
                        "signatures": new_sigs,
                        "markdown":   questions_md,
                    },
                    "planner_asked_questions":       new_asked,
                    "planner_clarification_count":   clarification_count,
                    "planner_clarification_notes":   clarification_notes,
                    "plan_approved":                 False,
                    "context_decision":              None,
                }
            elif not new_questions:
                _log.info("[planner] all clarification questions already asked — continuing to preview")
                clarification_questions = []
            # else: max clarifications reached → fall through to force-proceed

    # ── Show confident plan, wait for user approve / correction ──────────────
    markdown_doc = await _build_markdown_doc(
        query, grounded_tables, join_conditions,
        kb_results, investigation_plan, [],
    )

    # Force-proceed after max clarification loops
    if clarification_count >= MAX_CLARIFICATIONS:
        _log.info("[planner] max clarifications (%d) reached — force proceeding", clarification_count)
        return {
            "investigation_plan":          investigation_plan,
            "execution_checklist":         execution_checklist,
            "planner_context":             planner_context,
            "plan_approved":               True,
            "context_decision":            None,
            "planner_clarification_count": clarification_count,
            "planner_clarification_notes": clarification_notes,
        }

    # Compute fingerprint; skip duplicate preview if plan unchanged from last reviewed
    mandatory_filters = (kb_results or {}).get("mandatory_filters") or []
    fingerprint = _plan_fingerprint(
        investigation_plan, grounded_tables, join_conditions,
        mandatory_filters, clarification_notes,
    )
    _log.debug(
        "[planner] FIX1 fingerprint: fp=%s tables=%s aggregation=%s is_multi_step=%s "
        "filters=%d notes=%d (prose excluded)",
        fingerprint, grounded_tables,
        investigation_plan.get("aggregation"), investigation_plan.get("is_multi_step"),
        len(mandatory_filters), len(clarification_notes),
    )
    reviewed_fingerprint = state.get("planner_reviewed_plan_fingerprint") or ""
    if fingerprint == reviewed_fingerprint:
        _log.info("[planner] plan unchanged (fingerprint=%s) — silent proceed", fingerprint)
        return {
            "investigation_plan":          investigation_plan,
            "execution_checklist":         execution_checklist,
            "planner_context":             planner_context,
            "plan_approved":               True,
            "context_decision":            None,
            "planner_clarification_count": clarification_count,
            "planner_clarification_notes": clarification_notes,
        }

    # Feedback regeneration is non-interactive; auto-approve plan without preview
    # interrupt so the graph proceeds to phase3_assembler → sql_n_best_generator.
    if state.get("feedback_context"):
        _fc = state.get("feedback_context", {})
        _log.info(
            "[planner] Preview block FIRED — auto-approving plan. "
            "feedback_id=%s original_query=%.80r",
            _fc.get('feedback_id'),
            _fc.get('original_query', ''),
        )
        return {
            "investigation_plan":          investigation_plan,
            "execution_checklist":         execution_checklist,
            "planner_context":             planner_context,
            "plan_approved":               True,
            "context_decision":            None,
            "planner_clarification_count": clarification_count,
            "planner_clarification_notes": clarification_notes,
        }

    # Store pending preview — next planner pass will emit the event and interrupt
    if state.get("bypass_interrupts"):
        _log.info("[planner] bypass_interrupts is True — silent proceed (fingerprint mismatch ignored)")
        return {
            "investigation_plan":          investigation_plan,
            "execution_checklist":         execution_checklist,
            "planner_context":             planner_context,
            "plan_approved":               True,
            "context_decision":            None,
            "planner_clarification_count": clarification_count,
            "planner_clarification_notes": clarification_notes,
        }

    _log.info(
        "[planner] FIX1 fingerprint mismatch — storing new preview: fp=%s prev_reviewed_fp=%s",
        fingerprint, reviewed_fingerprint or "—",
    )
    return {
        "planner_pending_preview": {
            "markdown":            markdown_doc,
            "complexity":          complexity,
            "investigation_plan":  investigation_plan,
            "execution_checklist": execution_checklist,
            "planner_context":     planner_context,
            "fingerprint":         fingerprint,
        },
        "plan_approved":               False,
        "planner_clarification_count": clarification_count,
        "planner_clarification_notes": clarification_notes,
        "context_decision":            None,
    }
