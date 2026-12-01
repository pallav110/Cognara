import asyncio
import logging
import re
from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.state import NLSQLState
from nlsql.supervisor.phase2_agents.schema_agent import build_schema_agent
from nlsql.supervisor.phase2_agents.kb_agent import build_kb_agent
from nlsql.supervisor.phase2_agents.feedback_agent import build_feedback_agent

_log = logging.getLogger("nlsql.supervisor.phase2_parallel")

# snake_case identifier (e.g. order_total, customer_id) — high-precision proxy
# for a DB column/table reference inside a feedback rule.
_IDENTIFIER_RE = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")


def _schema_identifier_set(schema_data: dict) -> set:
    """Collect known table + column identifiers (lowercased) from schema_agent output."""
    idents = set()
    for table_name, data in (schema_data or {}).items():
        idents.add(str(table_name).lower())
        for col in (data.get("columns") or []):
            name = col.get("column") or col.get("column_name") or col.get("name") or col.get("field_name")
            if name:
                idents.add(str(name).lower())
    return idents


def _validate_feedback_against_schema(feedback_data: list, schema_data: dict):
    """Verify each feedback rule's referenced identifiers exist in the schema.

    Returns (annotated_feedback, conflicts). Rules referencing a snake_case
    identifier absent from the schema are marked is_valid=False and produce a
    conflict string — phase4 turns conflicts into a replan/interrupt decision.
    When schema is empty we cannot validate, so all rules pass unchanged.
    """
    known = _schema_identifier_set(schema_data)
    if not known:
        return feedback_data, []

    conflicts = []
    annotated = []
    for fb in (feedback_data or []):
        rule = fb.get("rule_text", "") or ""
        referenced = set(_IDENTIFIER_RE.findall(rule.lower()))
        unknown = {r for r in referenced if r not in known}
        if unknown:
            fb = {**fb, "is_valid": False}
            conflicts.append(
                f"Feedback rule references unknown column/table {sorted(unknown)}: {rule[:80]}"
            )
        annotated.append(fb)
    if conflicts:
        _log.info("[phase2] %d feedback rule(s) failed schema consistency", len(conflicts))
    return annotated, conflicts

_schema_agent = None
_kb_agent = None
_feedback_agent = None


def _get_schema_agent():
    global _schema_agent
    if _schema_agent is None:
        _schema_agent = build_schema_agent()
    return _schema_agent


def _get_kb_agent():
    global _kb_agent
    if _kb_agent is None:
        _kb_agent = build_kb_agent()
    return _kb_agent


def _get_feedback_agent():
    global _feedback_agent
    if _feedback_agent is None:
        _feedback_agent = build_feedback_agent()
    return _feedback_agent


async def phase2_parallel_node(state: NLSQLState) -> dict:
    gap_fill = state.get("gap_fill_instructions", "")
    if gap_fill:
        _log.info("[phase2] replan run, gap_fill: %s", gap_fill[:100])

    await adispatch_custom_event("phase2_start", {"message": "Retrieving schema and knowledge base..."})

    investigation_plan = state.get("investigation_plan") or {}
    schema_input = {
        "grounded_tables": state.get("grounded_tables") or [],
        "company_code": state.get("company_code", ""),
        "connection_id": state.get("connection_id", ""),
        "structured_intent": state.get("structured_intent") or {},
        "gap_fill_instructions": gap_fill,
        "investigation_plan": investigation_plan,
    }
    kb_input = {
        "grounded_tables": state.get("grounded_tables") or [],
        "company_code": state.get("company_code", ""),
        "connection_id": state.get("connection_id", ""),
        "structured_intent": state.get("structured_intent") or {},
        "gap_fill_instructions": gap_fill,
        "investigation_plan": investigation_plan,
    }
    feedback_input = {
        "query": state.get("query", ""),
        "company_code": state.get("company_code", ""),
        "connection_id": state.get("connection_id", ""),
        "db": None,
    }

    schema_result, kb_result, feedback_result = await asyncio.gather(
        _get_schema_agent().ainvoke(schema_input),
        _get_kb_agent().ainvoke(kb_input),
        _get_feedback_agent().ainvoke(feedback_input),
        return_exceptions=False,
    )

    schema_data = (schema_result or {}).get("schema_agent_result", {})
    kb_data = (kb_result or {}).get("kb_agent_result", {})
    feedback_data = (feedback_result or {}).get("feedback_agent_result", [])

    # ── #7: Feedback rule-to-schema consistency validation ────────────────────
    # The arch's Feedback Agent must "verify rule-to-schema consistency" and
    # trigger replanning on failure. Schema + feedback are both available only
    # here (post-gather), so we validate here. We collect the known identifier
    # set (table + column names) and flag any rule that references a snake_case
    # identifier absent from the schema — high precision, avoids generic words.
    feedback_data, feedback_conflicts = _validate_feedback_against_schema(feedback_data, schema_data)

    # Detect merge conflicts
    schema_tables = set(schema_data.keys())
    join_tables = set()
    for j in kb_data.get("joins", []):
        join_tables.add(j.get("from_table", ""))
        join_tables.add(j.get("to_table", ""))
        join_tables.add(j.get("left_table", ""))
        join_tables.add(j.get("right_table", ""))
    join_tables.discard("")

    conflicts = []
    if len(schema_tables) > 1:
        missing = schema_tables - join_tables
        if missing:
            conflicts.append(f"Tables with no join path: {', '.join(sorted(missing))}")

    # Merge feedback-rule conflicts so phase4 can act on them.
    conflicts.extend(feedback_conflicts)

    await adispatch_custom_event("phase2_complete", {
        "schema_tables": len(schema_data),
        "kb_joins": len(kb_data.get("joins", [])),
        "feedback_rules": len(feedback_data),
        "conflicts": len(conflicts),
    })

    return {
        "schema_agent_result": schema_data,
        "kb_agent_result": kb_data,
        "feedback_agent_result": feedback_data,
        "merge_conflicts": conflicts,
    }
