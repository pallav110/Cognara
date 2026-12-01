from collections.abc import Mapping
import logging

import sqlglot
from sqlglot import exp
from langchain_core.callbacks.manager import adispatch_custom_event
from nlsql.state import NLSQLState
from nlsql.intent_refresh import refresh_intent_after_clarification
from nlsql.prompts_v2 import SQL_GEN_SYSTEM_PROMPT
from nlsql.supervisor.clarification import match_choice_answer, request_clarification
from nlsql.agent_core.memory import log_chat_history_debug
from services.llm_provider import get_llm
from services.sql_guardrails import extract_physical_tables_from_sql

_log = logging.getLogger("nlsql.supervisor.phase5_sql_gen")

# First-pass over-refusal recovery: missing neighbor / label / grain is not fatal
# when grounded tables can still express the measure.
_BEST_EFFORT_SQL_RETRY = (
    "Your previous output refused generation. That is only allowed when the "
    "grounded tables contain no column that can express the requested measure "
    "at any grain.\n"
    "A missing neighbor table, translation/lookup table, preferred timestamp, "
    "or preferred geographic grain is NOT a reason to refuse. Generate the "
    "best SQL from the grounded tables using the closest available columns "
    "(for example an item date instead of an order date, an identifier instead "
    "of a translated name, seller_id instead of customer_state).\n"
    "Do not FROM/JOIN any table that is not in the grounded table list.\n\n"
)


def _is_unable_sql(sql: str) -> bool:
    return bool(sql) and sql.upper().startswith("UNABLE_TO_GENERATE")


def _strip_sql_fences(sql: str) -> str:
    for fence in ("```sql", "```SQL", "```"):
        sql = sql.replace(fence, "").strip()
    return sql


def _live_columns_for_prompt(
    state: NLSQLState,
    assembled_raw: object,
    grounded_tables: list[str],
) -> dict[str, list[str]]:
    """Return committed live columns, including the phase3 fallback shape."""
    committed = {table.lower() for table in grounded_tables if table}
    columns: dict[str, list[str]] = {}

    def add(table: object, raw_columns: object) -> None:
        name = str(table or "")
        if not name or name.lower() not in committed:
            return
        names: list[str] = []
        for column in raw_columns or []:
            if isinstance(column, Mapping):
                column = column.get("name") or column.get("column")
            if column:
                names.append(str(column))
        if names:
            columns[name] = list(dict.fromkeys(names))

    for table, raw_columns in (state.get("column_context") or {}).items():
        add(table, raw_columns)
    if columns or not isinstance(assembled_raw, Mapping):
        return columns

    p2_grounded = assembled_raw.get("p2_grounded") or {}
    if isinstance(p2_grounded, Mapping):
        for table, raw_columns in (p2_grounded.get("columns") or {}).items():
            add(table, raw_columns)
    return columns


_ENGINE_NOISE_NORMALIZED = frozenset({
    "mysql", "mongodb", "mongo", "postgres", "postgresql", "sqlserver",
    "mssql", "oracle", "snowflake", "bigquery", "spice", "sqlite",
})


def _is_engine_noise_slot(raw_slot: Mapping) -> bool:
    """Dialect/engine tokens in intent are connection metadata, not SQL filters."""
    normalized = str(raw_slot.get("normalized") or "").strip().lower()
    value = str(raw_slot.get("value") or "").strip().lower()
    return normalized in _ENGINE_NOISE_NORMALIZED or value in _ENGINE_NOISE_NORMALIZED


def _bound_slot_prompt(raw_slots: object) -> str:
    """Mandate physical bindings already committed by grounding (e.g. dual-home)."""
    lines: list[str] = []
    for raw_slot in raw_slots or []:
        if not isinstance(raw_slot, Mapping):
            continue
        if _is_engine_noise_slot(raw_slot):
            continue
        covered_by = str(raw_slot.get("covered_by") or "").strip()
        covered_column = str(raw_slot.get("covered_column") or "").strip()
        if not covered_by:
            continue
        slot_type = str(raw_slot.get("slot_type") or "").strip() or "slot"
        value = str(raw_slot.get("value") or "").strip() or covered_column or covered_by
        if covered_column:
            lines.append(
                f'- {slot_type} "{value}": MUST use {covered_by}.{covered_column} '
                f"(JOIN {covered_by} if needed). Do not substitute a same-table "
                f"lookalike column such as customer_segment."
            )
        else:
            lines.append(
                f'- {slot_type} "{value}": MUST include table {covered_by} in FROM/JOIN.'
            )
    if not lines:
        return ""
    return (
        "\nBOUND REQUIREMENT SLOTS (mandatory — do not substitute other columns):\n"
        + "\n".join(lines)
        + "\n"
    )


def _required_joins_prompt(
    state: NLSQLState,
    assembled_raw: object,
) -> str:
    """Surface dual-home / grounded join edges so SQL gen cannot drop them."""
    joins: list[Mapping] = []
    for jc in state.get("join_conditions") or []:
        if isinstance(jc, Mapping):
            joins.append(jc)
    if isinstance(assembled_raw, Mapping):
        p2 = assembled_raw.get("p2_grounded") or {}
        if isinstance(p2, Mapping):
            for jp in p2.get("join_paths") or []:
                if isinstance(jp, Mapping):
                    joins.append(jp)

    lines: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for jc in joins:
        ft = str(jc.get("from_table") or "").strip()
        tt = str(jc.get("to_table") or "").strip()
        if not ft or not tt:
            continue
        fc = str(jc.get("from_col") or jc.get("from_field") or "").strip()
        tc = str(jc.get("to_col") or jc.get("to_field") or "").strip()
        condition = str(jc.get("condition") or "").strip()
        if not condition and fc and tc:
            condition = f"{ft}.{fc} = {tt}.{tc}"
        key = (ft.lower(), tt.lower(), condition.lower())
        if key in seen:
            continue
        seen.add(key)
        join_type = str(jc.get("join_type") or "LEFT JOIN").strip() or "LEFT JOIN"
        if condition:
            lines.append(f"- {join_type} {tt} ON {condition}")
        else:
            lines.append(f"- JOIN {ft} ↔ {tt}")
    if not lines:
        return ""
    return (
        "\nREQUIRED JOINS (must appear when the bound slots need them):\n"
        + "\n".join(lines)
        + "\n"
    )


def _engine_noise_prompt(raw_slots: object) -> str:
    noisy = [
        str(s.get("value") or s.get("normalized") or "").strip()
        for s in (raw_slots or [])
        if isinstance(s, Mapping) and _is_engine_noise_slot(s)
    ]
    if not noisy:
        return ""
    labels = ", ".join(dict.fromkeys(noisy))
    return (
        f"\nENGINE/DIALECT TOKENS ({labels}): these name the connection engine, "
        "NOT a column filter. Do not invent predicates like source='MySQL' / "
        "engine='mysql'. Orders already live on the MySQL connection.\n"
    )


def _unbound_slot_prompt(
    raw_slots: object,
    live_columns: Mapping[str, list[str]],
) -> str:
    """Render slots lacking a physical binding as explicit SQL-gen guidance."""
    hints: list[str] = []
    available_columns = "; ".join(
        f"{table} ({', '.join(columns)})"
        for table, columns in live_columns.items()
        if columns
    ) or "No column names were supplied; use only columns visible in SCHEMA."
    for raw_slot in raw_slots or []:
        if not isinstance(raw_slot, Mapping) or raw_slot.get("covered_column"):
            continue
        if raw_slot.get("covered_by") or _is_engine_noise_slot(raw_slot):
            continue
        slot_type = str(raw_slot.get("slot_type") or "").strip()
        value = str(raw_slot.get("value") or "").strip()
        if not slot_type or not value:
            continue
        details = []
        for key, label in (
            ("column_hint", "column hint"),
            ("aggregation_hint", "aggregation hint"),
            ("sql_fragment", "filter expression"),
        ):
            if raw_slot.get(key):
                details.append(f"{label}: {raw_slot[key]}")
        suffix = f" ({'; '.join(details)})" if details else ""
        hints.append(
            f'- {slot_type} "{value}": no covered_column was committed. '
            f"Choose the closest fitting live column from: {available_columns}.{suffix}"
        )
    if not hints:
        return ""
    return (
        "\nUNBOUND REQUIREMENT HINTS (guidance only — never retrieve another "
        "table or refuse because one is unbound):\n"
        + "\n".join(hints)
        + "\n"
    )


def _requirement_slots_for_prompt(state: NLSQLState, assembled_raw: object) -> object:
    """Prefer state slots, with phase3's assembled handoff as a checkpoint fallback."""
    slots = state.get("requirement_slots") or []
    if slots or not isinstance(assembled_raw, Mapping):
        return slots
    p4_intent = assembled_raw.get("p4_intent") or {}
    if isinstance(p4_intent, Mapping):
        return p4_intent.get("unbound_requirement_slots") or []
    return []


async def _request_clarification(state: NLSQLState, **kwargs):
    if state.get("bypass_interrupts"):
        _log.info("[phase5] clarification suppressed for isolated background arm")
        return "proceed"
    return await request_clarification(**kwargs)


def _sqlglot_read_dialect(dialect: str) -> str:
    read_dialect = str(dialect or "mysql").lower()
    return {"postgresql": "postgres", "sql": "mysql"}.get(read_dialect, read_dialect)


def _leaked_sql_tables(sql: str, grounded_tables: list[str], dialect: str) -> list[str]:
    """Physical FROM/JOIN tables that are not in the committed grounded set."""
    if not sql or _is_unable_sql(sql):
        return []
    used = extract_physical_tables_from_sql(sql, dialect=_sqlglot_read_dialect(dialect))
    if not used:
        return []
    leaked: list[str] = []
    for table in used:
        if not any(
            grounded
            and (
                grounded.lower() == table.lower()
                or grounded.rsplit(".", 1)[-1].lower() == table.lower()
            )
            for grounded in grounded_tables
        ):
            leaked.append(table)
    return leaked


def _grow_leaked_tables(state: NLSQLState, leaked: list[str]) -> dict | None:
    """Re-enter membership: grow a path to leaked tables. None if nothing grew."""
    catalog_payload = state.get("schema_catalog") or {}
    unproved_join = (
        state.get("commitment_status") == "unproved_join"
        or (isinstance(state.get("join_proofs"), dict)
            and state.get("join_proofs", {}).get("status") == "unproved_join")
        or bool(state.get("join_planning_failed"))
    )
    if unproved_join or not catalog_payload or not leaked:
        return None
    try:
        from nlsql.commitment.join_catalog import build_join_catalog
        from nlsql.commitment.solver import grow_named_tables
        from nlsql.commitment.types import (
            QuerySchemaCatalog,
            RequirementSlot,
            SchemaCandidate,
            SchemaCommitment,
        )

        catalog = QuerySchemaCatalog.model_validate(catalog_payload)
        join_index = build_join_catalog(catalog)
        candidates = [
            SchemaCandidate.model_validate(row)
            for row in (state.get("grounding_candidates") or [])
        ]
        commitments = [
            SchemaCommitment.model_validate(row)
            for row in (state.get("schema_commitments") or [])
        ]
        slots = [
            RequirementSlot.model_validate(row)
            for row in (state.get("requirement_slots") or [])
        ]
        trace = list(state.get("promotion_trace") or [])
        added = grow_named_tables(
            leaked,
            slots=slots,
            candidates=candidates,
            commitments=commitments,
            join_index=join_index,
            promotion_trace=trace,
        )
    except Exception as exc:
        _log.warning("[phase5] leak grow skipped: %s", exc)
        return None
    if not added:
        return None
    grounded = list(dict.fromkeys(item.table for item in commitments))
    return {
        "grounded_tables": grounded,
        "schema_commitments": [item.model_dump() for item in commitments],
        "grounding_candidates": [item.model_dump() for item in candidates],
        "requirement_slots": [item.model_dump() for item in slots],
        "promotion_trace": trace,
    }


def _match_ambiguous_answer(answer: str, candidates: list[dict]) -> str | None:
    """Map a free-text clarification answer back to one candidate value.

    Thin wrapper around ``match_choice_answer`` so existing phase5 tests keep
    importing this name. Returns the chosen option's ``value``, or None.
    """
    chosen = match_choice_answer(answer, candidates)
    if chosen is None:
        return None
    value = chosen.get("value")
    return str(value) if value else None


def _enforce_resolved_values(
    sql: str,
    resolved_values: list[dict],
    dialect: str = "mysql",
) -> str:
    """Rewrite grounded literals only inside filters for the matched column."""
    if not sql or not resolved_values:
        return sql

    read_dialect = str(dialect or "mysql").lower()
    read_dialect = {"postgresql": "postgres", "sql": "mysql"}.get(
        read_dialect,
        read_dialect,
    )
    try:
        tree = sqlglot.parse_one(sql, read=read_dialect)
    except Exception as exc:
        _log.warning("[phase5] value enforcement skipped; SQL parse failed: %s", exc)
        return sql

    alias_to_table: dict[str, str] = {}
    for table_expr in tree.find_all(exp.Table):
        table_name = (table_expr.name or "").lower()
        if not table_name:
            continue
        alias_to_table[table_name] = table_name
        alias = (table_expr.alias_or_name or "").lower()
        if alias:
            alias_to_table[alias] = table_name

    def _column_matches(column_expr: exp.Column, correction: dict) -> bool:
        expected_column = str(correction.get("column") or "").lower()
        expected_table = str(correction.get("table") or "").split(".")[-1].lower()
        if not expected_column or column_expr.name.lower() != expected_column:
            return False
        qualifier = (column_expr.table or "").lower()
        if not qualifier:
            return True
        actual_table = alias_to_table.get(qualifier, qualifier)
        return not expected_table or actual_table == expected_table

    replacements = 0
    for correction in resolved_values:
        question_value = str(correction.get("question_value") or "").strip()
        db_value = str(correction.get("db_value") or "").strip()
        if not question_value or not db_value or question_value.lower() == db_value.lower():
            continue

        for predicate in tree.find_all(exp.EQ):
            column_expr = None
            literal_expr = None
            if isinstance(predicate.this, exp.Column) and isinstance(predicate.expression, exp.Literal):
                column_expr, literal_expr = predicate.this, predicate.expression
            elif isinstance(predicate.expression, exp.Column) and isinstance(predicate.this, exp.Literal):
                column_expr, literal_expr = predicate.expression, predicate.this
            if (
                column_expr is not None
                and literal_expr is not None
                and literal_expr.is_string
                and _column_matches(column_expr, correction)
                and str(literal_expr.this).strip().lower() == question_value.lower()
            ):
                literal_expr.replace(exp.Literal.string(db_value))
                replacements += 1

        for predicate in tree.find_all(exp.In):
            column_expr = predicate.this
            if not isinstance(column_expr, exp.Column) or not _column_matches(column_expr, correction):
                continue
            for literal_expr in list(predicate.expressions):
                if (
                    isinstance(literal_expr, exp.Literal)
                    and literal_expr.is_string
                    and str(literal_expr.this).strip().lower() == question_value.lower()
                ):
                    literal_expr.replace(exp.Literal.string(db_value))
                    replacements += 1

    if not replacements:
        return sql
    _log.info("[phase5] structurally enforced %d grounded value literal(s)", replacements)
    return tree.sql(dialect=read_dialect)


async def phase5_sql_gen_node(state: NLSQLState) -> dict:
    assembled_raw = state.get("assembled_context", "")
    # assembled_context is now a priority-ordered JSON dict from phase3_assembler.
    # Serialize to indented JSON string so the LLM can read it as structured text.
    import json as _json
    if isinstance(assembled_raw, dict):
        assembled = _json.dumps(assembled_raw, indent=2, default=str)
        _log.info("[phase5] assembled_context is dict — serialized to JSON string (%d chars)", len(assembled))
    else:
        assembled = assembled_raw or ""
        _log.info("[phase5] assembled_context is string (%d chars)", len(assembled))
    intent = state.get("structured_intent") or {}
    val_errors = state.get("validation_errors") or []
    retry = state.get("sql_retry_count") or 0
    connection_id = state.get("connection_id", "")

    await adispatch_custom_event("phase5_start", {"message": "Generating SQL...", "retry": retry})

    # Get DB dialect
    dialect = "SQL"
    try:
        from nlsql.agent_core.tools import get_langchain_db
        conn_id_int = int(connection_id) if str(connection_id).isdigit() else 0
        db_tool = get_langchain_db(conn_id_int)
        dialect = getattr(db_tool, "dialect", "SQL") or "SQL"
    except Exception:
        pass

    error_ctx = ""
    if val_errors:
        error_ctx = "\n\nFIX THESE ERRORS FROM PREVIOUS ATTEMPT:\n" + "\n".join(f"- {e}" for e in val_errors)

    # Ambiguous value-grounding matches (two close, distinct candidates) are never
    # auto-corrected by grounding_node — ask the user instead of guessing, same as the
    # UNABLE_TO_GENERATE clarification path below reuses request_clarification.
    resolved_values = list(state.get("resolved_values") or [])
    ambiguous_values = state.get("ambiguous_values") or []
    clarification_pairs = list(state.get("clarification_pairs") or [])
    ambiguity_ctx = ""
    for amb in ambiguous_values:
        candidates = amb.get("candidates") or []
        options = " or ".join(f"'{c['value']}'" for c in candidates)
        question = (
            f"For {amb['table']}.{amb['column']}, you said '{amb['question_value']}' — "
            f"did you mean {options}?"
        )
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification required",
            {
                "query": state.get("query", ""),
                "clarification_question": question,
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )
        answer = await _request_clarification(
            state,
            question=question, source="phase5_sql_gen",
            context={"query": state.get("query", ""), "db_session_id": state.get("db_session_id")},
        )
        clarification_pairs.append({"question": question, "answer": str(answer)})
        chosen = _match_ambiguous_answer(str(answer), candidates)
        if chosen:
            resolved_values.append({
                "table": amb["table"], "column": amb["column"],
                "question_value": amb["question_value"], "db_value": chosen,
                "score": None,
            })
            ambiguity_ctx += (
                f"\nUser confirmed: {amb['table']}.{amb['column']} = '{chosen}' "
                f"(not '{amb['question_value']}').\n"
            )

    # #6: include the investigation plan the arch says phase5 consumes
    plan = state.get("investigation_plan") or {}
    plan_ctx = ""
    if plan.get("subcomponents"):
        plan_ctx = (
            "\n\nINVESTIGATION PLAN (follow these steps in order):\n"
            + "\n".join(f"- {s}" for s in plan.get("subcomponents", []))
        )
        if plan.get("join_strategy"):
            plan_ctx += f"\nJoin strategy: {plan['join_strategy']}"
        if plan.get("aggregation") and plan["aggregation"] != "none":
            plan_ctx += f"\nAggregation: {plan['aggregation']}"

    grounded_tables = state.get("grounded_tables") or []
    if not grounded_tables:
        _log.warning(
            "[phase5] no grounded tables — refusing schema-free SQL generation"
        )
        return {
            "generated_sql": "",
            "sql_explanation": "SQL generation stopped because no schema was grounded.",
            "validation_errors": ["GROUNDING_REQUIRED"],
            "validation_passed": False,
            "join_guardrail_blocked": True,
        }

    grounded_rule = (
        "\nGROUNDED TABLES (use ONLY these — do not FROM/JOIN any other table): "
        f"{_json.dumps(grounded_tables)}\n"
    )
    slots_for_prompt = _requirement_slots_for_prompt(state, assembled_raw)
    bound_slot_ctx = _bound_slot_prompt(slots_for_prompt)
    required_joins_ctx = _required_joins_prompt(state, assembled_raw)
    engine_noise_ctx = _engine_noise_prompt(slots_for_prompt)
    unbound_slot_ctx = _unbound_slot_prompt(
        slots_for_prompt,
        _live_columns_for_prompt(state, assembled_raw, grounded_tables),
    )
    unproved_join = (
        state.get("commitment_status") == "unproved_join"
        or (isinstance(state.get("join_proofs"), dict)
            and state.get("join_proofs", {}).get("status") == "unproved_join")
        or bool(state.get("join_planning_failed"))
    )
    if unproved_join:
        grounded_rule += (
            "JOIN EVIDENCE: unproved. Join ONLY the supplied grounded tables and "
            "known columns. Prefer identifier, code, or key roles. Do not add "
            "tables. Do not invent free-text predicates.\n"
        )
    mandate_ctx = f"{bound_slot_ctx}{required_joins_ctx}{engine_noise_ctx}{unbound_slot_ctx}"
    spice_federation = bool(
        state.get("group_id")
        and state.get("group_execution_mode") == "multi_hop"
    )
    spice_dialect_ctx = ""
    if spice_federation:
        spice_dialect_ctx = (
            "\nFEDERATED SPICE DIALECT: Do NOT use correlated EXISTS / NOT EXISTS "
            "subqueries (Spice/DataFusion fails outer alias refs across engines). "
            "For 'at least one matching row' filters prefer:\n"
            "  outer.key IN (SELECT DISTINCT inner.key FROM ... WHERE <local predicates>)\n"
            "or INNER JOIN a DISTINCT subquery on the shared key.\n"
        )
    if isinstance(assembled, str) and len(assembled) < 100:
        compact_schema = state.get("schema_catalog") or {}
        compact_columns = state.get("column_context") or {}
        prompt = (
            f"Database dialect: {dialect}\n\n"
            f"{grounded_rule}"
            f"{mandate_ctx}"
            f"{spice_dialect_ctx}"
            f"Validated schema catalog: {_json.dumps(compact_schema, default=str)}\n"
            f"Validated columns: {_json.dumps(compact_columns, default=str)}\n\n"
            f"Generate SQL for the following user query using only this validated schema:\n"
            f"{state.get('query', '')}"
            f"{error_ctx}"
            f"{ambiguity_ctx}"
        )
    else:
        prompt = (
            f"Database dialect: {dialect}\n\n"
            f"{grounded_rule}"
            f"{mandate_ctx}"
            f"{spice_dialect_ctx}"
            f"{assembled}"
            f"{plan_ctx}"
            f"{error_ctx}"
            f"{ambiguity_ctx}\n\n"
            f"Generate SQL for: {intent.get('metric') or state.get('query', '')}"
        )

    llm = get_llm()
    full_sql = ""

    async for chunk in llm.astream([
        {"role": "system", "content": SQL_GEN_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]):
        content = getattr(chunk, "content", "")
        if content:
            full_sql += content
            await adispatch_custom_event("reasoning_token", {"content": content, "node": "phase5"})

    sql = _strip_sql_fences(full_sql.strip())
    sql = _enforce_resolved_values(sql, resolved_values, dialect=dialect)

    intent_update: dict | None = None

    if _is_unable_sql(sql):
        _log.info("[phase5] first pass refused SQL — retrying best-effort from grounded tables")
        result_be = await llm.ainvoke([
            {"role": "system", "content": SQL_GEN_SYSTEM_PROMPT},
            {"role": "user", "content": _BEST_EFFORT_SQL_RETRY + prompt},
        ])
        retry_sql = _strip_sql_fences((result_be.content or "").strip())
        retry_sql = _enforce_resolved_values(retry_sql, resolved_values, dialect=dialect)
        if not _is_unable_sql(retry_sql):
            sql = retry_sql

    if _is_unable_sql(sql):
        reason = sql.split(":", 1)[1].strip() if ":" in sql else sql
        _log.warning("[phase5] cannot generate SQL: %s", reason)
        log_chat_history_debug(
            state.get("db_session_id") or 0,
            "Clarification required",
            {
                "query": state.get("query", ""),
                "clarification_question": f"I need more information to answer this query. {reason}",
                "session_id": state.get("db_session_id"),
                "conversation_id": f"sess_{state.get('db_session_id')}",
                "state_id": id(state),
            },
        )
        answer = await _request_clarification(
            state,
            question=f"I need more information to answer this query. {reason}",
            source="phase5_sql_gen",
            context={
                "query": state.get("query", ""),
                "db_session_id": state.get("db_session_id"),
            },
        )
        clarification_pairs.append({
            "question": f"I need more information to answer this query. {reason}",
            "answer": str(answer),
        })
        intent_update = await refresh_intent_after_clarification(
            state,
            "phase5_sql_gen",
            new_clarification=str(answer),
        )
        intent = intent_update.get("structured_intent") or intent
        prompt2 = (
            f"User clarification: {answer}\n\n"
            "If the clarification names tables that are not in GROUNDED TABLES, "
            "ignore those tables. Generate the best SQL from the grounded tables. "
            "Do not refuse because a preferred neighbor, translation table, date, "
            "or geographic grain is missing.\n\n"
            f"{prompt}"
        )
        result2 = await llm.ainvoke([
            {"role": "system", "content": SQL_GEN_SYSTEM_PROMPT},
            {"role": "user", "content": prompt2},
        ])
        sql = _strip_sql_fences(result2.content.strip())
        sql = _enforce_resolved_values(sql, resolved_values, dialect=dialect)

    leak_update: dict | None = None
    leaked = _leaked_sql_tables(sql, grounded_tables, dialect)
    if leaked and not state.get("sql_leak_retried"):
        leak_update = _grow_leaked_tables(state, leaked)
        if leak_update:
            grounded_tables = leak_update["grounded_tables"]
            _log.info(
                "[phase5] SQL leaked %s — grew grounded to %s and regenerating once",
                leaked,
                grounded_tables,
            )
            retry_prompt = (
                f"GROUNDED TABLES (use ONLY these — do not FROM/JOIN any other table): "
                f"{_json.dumps(grounded_tables)}\n\n{prompt}"
            )
            result2 = await llm.ainvoke([
                {"role": "system", "content": SQL_GEN_SYSTEM_PROMPT},
                {"role": "user", "content": retry_prompt},
            ])
            sql = _strip_sql_fences((result2.content or "").strip())
            sql = _enforce_resolved_values(sql, resolved_values, dialect=dialect)
            leaked = _leaked_sql_tables(sql, grounded_tables, dialect)

    if leaked:
        leak_msg = f"SQL_LEAKED_TABLE: {', '.join(leaked)}"
        _log.warning("[phase5] rejecting leaked tables %s (grounded=%s)", leaked, grounded_tables)
        result = {
            "generated_sql": "",
            "sql_explanation": "SQL generation used a table that was not committed.",
            "validation_errors": [leak_msg],
            "validation_passed": False,
            "join_guardrail_blocked": True,
            "sql_leak_retried": True,
            "ambiguous_values": [],
        }
        if leak_update:
            result.update(leak_update)
        if intent_update:
            result["structured_intent"] = intent_update.get("structured_intent", intent)
            if intent_update.get("session_goal") is not None:
                result["session_goal"] = intent_update["session_goal"]
        if len(clarification_pairs) > len(state.get("clarification_pairs") or []):
            result["clarification_pairs"] = clarification_pairs
        return result

    tables = grounded_tables
    explanation = f"SQL for: {intent.get('metric', 'query')}. Tables: {', '.join(tables)}."

    # Audit trail: for every accepted value-grounding correction, record whether the
    # final SQL actually carries db_value — the product-observability gap noted in the
    # CHESS value-grounding review (was: prompt-only hint, no way to verify it landed).
    for correction in resolved_values:
        db_value = correction.get("db_value") or ""
        applied = bool(db_value) and db_value.lower() in sql.lower()
        _log.info(
            "[phase5] value correction audit: %s.%s %r -> %r score=%s "
            "company=%s connection=%s session=%s applied_in_sql=%s",
            correction.get("table"), correction.get("column"),
            correction.get("question_value"), db_value, correction.get("score"),
            state.get("company_code"), connection_id, state.get("db_session_id"), applied,
        )

    await adispatch_custom_event("phase5_complete", {"sql_length": len(sql)})
    _log.info("[phase5] generated %d chars", len(sql))

    # #15: post-ainvoke output mapping. The supervisor subgraph shares NLSQLState
    # with the outer graph, so these keys ARE the outer-state handoff. Phase5 is
    # the supervisor's terminal node — it returns the canonical SQL contract the
    # outer validator/executer/reflector consume. Clearing stale validation_errors
    # here ensures a regenerated SQL is re-validated fresh, not against old errors.
    result = {
        "generated_sql": sql,
        "sql_explanation": explanation,
        "validation_errors": [],
        "join_guardrail_blocked": False,
        # ambiguous_values are consumed (resolved via clarification) or exhausted by this
        # point — clear so a retry doesn't re-prompt for the same ambiguity.
        "ambiguous_values": [],
    }
    if leak_update:
        result.update(leak_update)
        result["sql_leak_retried"] = True
    if intent_update:
        result["structured_intent"] = intent_update.get("structured_intent", intent)
        if intent_update.get("session_goal") is not None:
            result["session_goal"] = intent_update["session_goal"]
    if len(clarification_pairs) > len(state.get("clarification_pairs") or []):
        result["clarification_pairs"] = clarification_pairs
    return result
