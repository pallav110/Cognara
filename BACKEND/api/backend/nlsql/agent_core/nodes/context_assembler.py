"""Context assembler node — deterministic final step before SQL generation.

Extracted from executor.py's _run_context_builder. Runs once after all
investigation steps complete. Takes accumulated KB data and assembles the
9-section assembled_context string for the SQL generator.
"""
import asyncio
import re
import logging
from typing import Any
from pydantic import BaseModel, Field
from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import Command, interrupt

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.kb_adapter import KBAdapter
from nlsql.agent_core.kb_types import KBBusinessRuleResult
from nlsql.agent_core.tools import get_langchain_db, parse_column_map_from_ddl
from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.agent_core.prompts import CONTEXT_SYNTHESIS_PROMPT
from nlsql.agent_core.graph_join_planner import plan_join_paths, get_cached_graph
from services.llm_provider import get_llm_lite
from services.large_db_planning import rank_table_names_for_query
from services.schema_cache import get_cached_table_schema

_log = logging.getLogger("nlsql.agent_core.nodes.context_assembler")


class ContextSynthesisOutput(BaseModel):
    synthesis_text: str = Field(description="Full SQL generation brief")
    required_join_tables: list[str] = Field(default_factory=list)


def _build_dialect_rules_block(dialect: str) -> str:
    d = dialect.lower()
    if d == "mysql":
        return """=== DIALECT RULES (MANDATORY) ===
1. **MANDATORY QUOTING**: Enclose every table and column name in backticks (`).
   Example: SELECT `customer_id`, `total_amount` FROM `orders`

2. **CASE-INSENSITIVE TEXT SEARCH (single value)**: Use LOWER() on BOTH the column and the value.
   Example: WHERE LOWER(`status`) = LOWER('active')

3. **CASE-INSENSITIVE TEXT SEARCH (multiple values)**: Use LOWER() with IN clause.
   Example: WHERE LOWER(`status`) IN ('completed', 'pending', 'cancelled')

4. **JOIN COLUMN QUALIFICATION**: Always prefix every column with its table alias in JOINs.
   Good: SELECT o.`createdAt`, u.`firstName` FROM `orders` AS o JOIN `users` AS u ON o.`userId` = u.`id`

5. **COMPUTED COLUMN ALIASING**: Every CASE WHEN, CONCAT, CONCAT_WS, COALESCE, NULLIF, IF, or arithmetic expression in SELECT MUST have a short snake_case alias using AS.
   Bad:  SELECT CASE WHEN `show_display_name` = 1 THEN `display_name` ELSE `email` END FROM `contacts`
   Good: SELECT CASE WHEN `show_display_name` = 1 THEN `display_name` ELSE `email` END AS contact_name FROM `contacts`"""
    elif d == "postgresql":
        return """=== DIALECT RULES (MANDATORY) ===
1. **MANDATORY QUOTING**: Enclose every table and column name in double quotes (").
   Example: SELECT "customer_id", "total_amount" FROM "orders"

2. **CASE-INSENSITIVE TEXT SEARCH**: Use ILIKE.
   Example: WHERE "status" ILIKE 'active'

3. **JOIN COLUMN QUALIFICATION**: Always prefix columns with table aliases in JOINs.

4. **DATE/TIME CASTING**: ALL date/time columns MUST be cast to ::timestamptz before use in ANY date function or comparison. These columns are stored as TEXT and will fail without an explicit cast.
   Bad:  date_trunc('month', "createdAt")
   Good: date_trunc('month', "createdAt"::timestamptz)

   Bad:  DATE_PART('year', "updatedAt")
   Good: DATE_PART('year', "updatedAt"::timestamptz)

   Bad:  EXTRACT(MONTH FROM "createdAt")
   Good: EXTRACT(MONTH FROM "createdAt"::timestamptz)

   Bad:  WHERE "createdAt" >= '2025-01-01'
   Good: WHERE "createdAt"::timestamptz >= '2025-01-01'

   Bad:  WHERE "createdAt" BETWEEN '2025-01-01' AND '2025-12-31'
   Good: WHERE "createdAt"::timestamptz BETWEEN '2025-01-01' AND '2025-12-31'

5. **COMPUTED COLUMN ALIASING**: Every CASE WHEN, CONCAT, COALESCE, NULLIF, or arithmetic expression in SELECT MUST have a short snake_case alias using AS.
   Bad:  SELECT CASE WHEN "show_display_name" = 1 THEN "display_name" ELSE "email" END FROM "contacts"
   Good: SELECT CASE WHEN "show_display_name" = 1 THEN "display_name" ELSE "email" END AS contact_name FROM "contacts"

6. **BOOLEAN COLUMNS**: PostgreSQL does NOT allow comparing boolean columns with integers. Use `true`/`false` literals only.
   Bad:  WHERE "isDeleted" = 0   OR  "isDeleted" = 1
   Good: WHERE "isDeleted" = false   OR  "isDeleted" = true
   For soft-delete checks: WHERE ("isDeleted" IS NULL OR "isDeleted" = false)

7. **COLUMN NAME CASE**: Double-quoted identifiers are case-sensitive. Use the EXACT column name from the schema. If schema shows "firstName" use "firstName" — not "firstname" or "FirstName".
"""
    else:
        return f"""=== DIALECT RULES (MANDATORY) ===
1. Ensure correct quoting for {dialect}.
2. Apply case-insensitive operators for text filtering.
3. Always prefix columns with table aliases in multi-table queries.
4. **COMPUTED COLUMN ALIASING**: Every computed expression (CASE WHEN, CONCAT, COALESCE, etc.) in SELECT MUST have a short snake_case alias using AS."""


def _rewrite_join_condition(
    join_condition: str,
    join_table: str,
    grounded_tables: list[str],
    column_map: dict,
) -> str:
    """Rewrite a stale mandatory-filter join condition to use the actual queried table.

    KB stores join conditions relative to the table they were originally documented
    against (e.g. "oim_projects.group_fk = groups.group_id"). When a different table
    that shares the same FK column is being queried (e.g. proposals.group_fk), the
    stored condition's driving table is not in scope and the SQL generator drops the
    join. This function detects that mismatch and rewrites the driving side to the
    matching grounded table.
    """
    m = re.match(r'(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)', join_condition.strip())
    if not m:
        return join_condition
    left_tbl, left_col, right_tbl, right_col = m.groups()

    join_tbl_lower = join_table.lower()
    if right_tbl.lower() == join_tbl_lower:
        driving_tbl, driving_col = left_tbl, left_col
        static_expr = f"{right_tbl}.{right_col}"
        fmt = lambda d: f"{d}.{driving_col} = {static_expr}"
    elif left_tbl.lower() == join_tbl_lower:
        driving_tbl, driving_col = right_tbl, right_col
        static_expr = f"{left_tbl}.{left_col}"
        fmt = lambda d: f"{static_expr} = {d}.{driving_col}"
    else:
        return join_condition

    grounded_lower = {t.lower() for t in grounded_tables}
    if driving_tbl.lower() in grounded_lower:
        return join_condition  # already correct — driving table is grounded

    for tbl_name in grounded_tables:
        cols = column_map.get(tbl_name) or column_map.get(tbl_name.lower()) or []
        if driving_col.lower() in [c.lower() for c in cols]:
            rewritten = fmt(tbl_name)
            _log.info(
                f"[context_assembler] Rewrote mandatory join: '{join_condition}' → '{rewritten}' "
                f"(driving table '{driving_tbl}' not grounded; '{tbl_name}' has '{driving_col}')"
            )
            return rewritten

    return join_condition  # no grounded table owns the FK column — return as-is


def _format_join_line(j: dict) -> str:
    """Format one KB join record as a JOIN ... ON ...  -- <annotations> line.

    Appends origin and confidence annotations so the SQL generator can judge
    reliability: DDL-confirmed FKs get no extra noise; heuristic/LLM joins
    are flagged with their origin, confidence score, and "unverified" tag.
    """
    comment_parts = [j.get("cardinality_ratio", "?/?")]
    origin = j.get("origin", "")
    if origin and origin != "unknown":
        comment_parts.append(f"origin={origin}")
    conf = j.get("confidence", 1.0)
    if isinstance(conf, (int, float)) and conf < 0.75:
        comment_parts.append(f"conf={conf:.2f}")
    if j.get("flagged_for_review"):
        comment_parts.append("unverified")
        reason = (j.get("confidence_reason") or "").strip()
        if reason:
            comment_parts.append(f"reason={reason[:80]}")
    return f"JOIN {j['right_table']} ON {j['join_sql']}  -- {', '.join(comment_parts)}"


def _is_constraint(c: dict) -> bool:
    return (c.get("record_type") == "constraint" or
            (c.get("table", "*") not in ("*", "") and c.get("operator", "global") != "global"))


_METRIC_GAP_PATTERN = re.compile(
    r"(metric\s+not\s+found|cannot\s+be\s+confidently\s+mapped|no\s+suitable\s+column\s+found|none\s+of\s+the\s+available\s+tables)",
    re.IGNORECASE,
)

_CREATE_TABLE_RE = re.compile(
    r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"]?(\w+)[`"]?',
    re.IGNORECASE,
)


def _prune_ddl_to_tables(ddl: str, keep_tables: set[str]) -> str:
    """Return only the CREATE TABLE blocks for the specified tables.

    Splits the DDL string on CREATE TABLE boundaries; each block runs from its
    own CREATE TABLE header up to (but not including) the next one.  Tables not
    in keep_tables are silently dropped.  If the regex finds no matches the
    original DDL is returned unchanged (safe fallback).
    """
    if not keep_tables or not ddl:
        return ddl
    keep_lower = {t.lower() for t in keep_tables}
    matches = list(_CREATE_TABLE_RE.finditer(ddl))
    if not matches:
        return ddl
    blocks = []
    for i, m in enumerate(matches):
        tbl = m.group(1).lower()
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(ddl)
        if tbl in keep_lower:
            blocks.append(ddl[start:end].rstrip())
    return '\n\n'.join(blocks) if blocks else ddl


def format_rich_ddl(
    schema_ddl: str,
    table_profiles: list[dict],
    columns: list[dict],
    joins: list[dict],
) -> str:
    """Rebuild DDL with per-column comments (SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 4).

    Given the raw schema DDL plus KB table profiles, column records (which may
    carry a Phase 2 statistical fingerprint) and join records, emit a DDL block
    whose columns carry human/business description, FK targets, value ranges and
    low-cardinality sample values:

        -- Table: orders (Transactional)
        CREATE TABLE `orders` (
          -- A customer's once per order; FK->customers.customer_id; range: 1-9999, avg: 420.0; distinct: 1200
          `customer_id` int(11),
          -- order lifecycle state; distinct: 6; values: cancelled, completed, draft, pending, processing, shipped
          `status` varchar(20),
        );

    Returns "" when the DDL cannot be re-parsed (caller falls back to the pruned
    DDL unchanged).
    """
    if not schema_ddl:
        return ""
    from knowledge_base.agents.agent1_tables import parse_tables_from_ddl

    parsed = parse_tables_from_ddl(schema_ddl)
    if not parsed:
        return ""

    column_by_key: dict[tuple[str, str], dict] = {}
    for col in columns:
        t = str(col.get("table") or "").strip().casefold()
        c = str(col.get("column") or "").strip().casefold()
        if t and c:
            column_by_key[(t, c)] = col

    fk_by_key: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for j in joins:
        lt = str(j.get("left_table") or "").strip()
        lc = str(j.get("left_column") or "").strip()
        rt = str(j.get("right_table") or "").strip()
        rc = str(j.get("right_column") or "").strip()
        if lt and lc and rt and rc:
            fk_by_key.setdefault((lt.casefold(), lc.casefold()), []).append((rt, rc))
            fk_by_key.setdefault((rt.casefold(), rc.casefold()), []).append((lt, lc))

    profile_by_lower = {str(p.get("table") or "").casefold(): p for p in table_profiles}
    lines: list[str] = []
    for table in parsed:
        t_name = str(table.get("table_name") or "").strip()
        if not t_name:
            continue
        profile = profile_by_lower.get(t_name.casefold(), {})
        type_label = profile.get("entity_type") or profile.get("table_type") or "GenericTable"
        lines.append(f"-- Table: {t_name} ({type_label})")
        lines.append(f"CREATE TABLE `{t_name}` (")
        cols = table.get("columns") or []
        for i, col in enumerate(cols):
            col_name = str(col.get("name") or "").strip()
            datatype = str(col.get("type") or "UNKNOWN")
            comments: list[str] = []
            rec = column_by_key.get((t_name.casefold(), col_name.casefold()))
            if rec:
                description = str(rec.get("description") or "").strip()
                if description:
                    comments.append(description)
            if rec is None and col.get("comment"):
                comments.append(str(col["comment"]))
            fp = (rec or {}).get("fingerprint") or {}
            if not isinstance(fp, dict):
                fp = {}
            for right_table, right_column in fk_by_key.get(
                (t_name.casefold(), col_name.casefold()), []
            ):
                comments.append(f"FK->{right_table}.{right_column}")
            numeric_range = fp.get("numeric_range")
            if isinstance(numeric_range, (list, tuple)) and len(numeric_range) == 2:
                rng = f"range: {numeric_range[0]}-{numeric_range[1]}"
                numeric_avg = fp.get("numeric_avg")
                if numeric_avg is not None:
                    rng += f", avg: {numeric_avg}"
                comments.append(rng)
            elif fp.get("temporal_range"):
                tr = fp["temporal_range"]
                if isinstance(tr, (list, tuple)) and len(tr) == 2:
                    comments.append(f"range: {tr[0]} to {tr[1]}")
            distinct_count = fp.get("distinct_count")
            if distinct_count is not None:
                comments.append(f"distinct: {distinct_count}")
            sample_values = fp.get("sample_values") or []
            if sample_values and len(sample_values) <= 6:
                comments.append(f"values: {', '.join(str(v) for v in sample_values)}")
            comment_str = f"  -- {'; '.join(comments)}\n" if comments else ""
            comma = "," if i < len(cols) - 1 else ""
            lines.append(f"{comment_str}  `{col_name}` {datatype}{comma}")
        lines.append(");")
        lines.append("")
    return "\n".join(lines)


_MAX_GAP_REROUTES = 1

_RULE_TABLE_PREF = re.compile(
    r'\b(?:use\s+(?:the\s+)?|prefer\s+|base\s+(?:table\s+)?(?:on\s+)?|source\s+from\s+|anchor\s+on\s+)'
    r'(\w+)'
    r'(?:\s+table|\s+as\s+the\s+base|\s+for)?',
    re.IGNORECASE,
)


class ConflictVerdict(BaseModel):
    has_conflict: bool = Field(description="True if a feedback rule steers toward a table that is a worse fit than another available table — either it lacks the metric columns directly, or it requires a multi-hop indirect path while a more direct fact/items table exists")
    conflicting_rule_text: str = Field(default="", description="Exact text of the conflicting rule")
    rule_preferred_table: str = Field(default="", description="Table the rule is pushing toward")
    schema_preferred_table: str = Field(default="", description="Table that actually has the required metric columns")
    plain_english_explanation: str = Field(default="", description="One sentence explaining the conflict in business terms")
    user_question: str = Field(default="", description="Conversational, specific question to ask the user — reference the actual query intent and the specific rule. Do NOT use generic filler phrases.")
    choice_follow_rule: str = Field(default="", description="Context-aware label for applying the stored rule — say specifically what that means for this query")
    choice_use_schema: str = Field(default="", description="Context-aware label for using schema evidence — say specifically what that means for this query")


def _regex_candidate_rules(feedback_rules: list[str], effective_tables_set: set[str]) -> list[dict]:
    """Cheap pre-filter: find feedback rules that name a table preference. No LLM."""
    candidates = []
    for rule in feedback_rules:
        for m in _RULE_TABLE_PREF.finditer(rule):
            tbl = m.group(1).lower()
            if tbl in effective_tables_set:
                candidates.append({"rule_text": rule, "candidate_table": tbl})
                break
    return candidates


async def _llm_verify_conflict(
    query: str,
    candidate_rules: list[dict],
    grounded_tables: list[str],
    column_map: dict,
    intent_summary: str,
    company_code: str = "",
    connection_id: int | None = None,
    effective_tables_set: set | None = None,
    intent: dict | None = None,
) -> ConflictVerdict:
    """LLM verification — only called when regex found candidates. Uses get_llm_lite() for speed."""
    grounded_lower = {t.lower() for t in grounded_tables}
    col_summary_lines = [
        f"{tbl}: [{', '.join(cols[:8])}{'…' if len(cols) > 8 else ''}]"
        for tbl, cols in column_map.items()
        if tbl.lower() in grounded_lower
    ]

    # Proactively search KB for columns relevant to this query's metric.
    # This surfaces alternative tables that aren't grounded yet — without this,
    # the LLM only sees grounded tables and can't detect a conflict when the
    # correct table (e.g. sales_order_items) was never seeded.
    extra_col_lines: list[str] = []
    if company_code and connection_id:
        try:
            adapter = KBAdapter(connection_id=connection_id)

            def _collect_ungrounded(kb_cols: list) -> list[str]:
                lines = []
                for r in kb_cols:
                    tbl_lower = (r.get("table") or "").lower()
                    col = r.get("column", "")
                    dtype = r.get("datatype", "")
                    if (
                        tbl_lower
                        and col
                        and tbl_lower not in grounded_lower
                        and (effective_tables_set is None or tbl_lower in effective_tables_set)
                    ):
                        hints = []
                        role = r.get("role", "")
                        if role:
                            hints.append(f"role={role}")
                        if r.get("is_primary"):
                            hints.append("PK")
                        if r.get("is_foreign"):
                            hints.append("FK")
                        agg = r.get("aggregation") or "NONE"
                        if agg not in ("NONE", ""):
                            hints.append(f"agg={agg}")
                        hint_str = f", {', '.join(hints)}" if hints else ""
                        lines.append(
                            f"  {r.get('table', tbl_lower)}.{col} ({dtype}{hint_str})"
                        )
                return lines

            # Build an entity-focused search query from structured_intent so that
            # fact tables like sales_order_items surface even when the full NL query
            # doesn't embed close enough to their column descriptions.
            # e.g. metric="top 5 most sold products" + entities=["products","sales orders/jobs"]
            # → "sold products sales orders quantity items"
            _intent = intent or {}
            _metric = (_intent.get("metric") or "").strip()
            _entities = " ".join(
                str(e).replace("/", " ").replace("_", " ")
                for e in (_intent.get("key_entities") or [])
            ).strip()
            entity_query = f"{_metric} {_entities}".strip() or query

            # Run NL query search and entity-focused search concurrently; merge results.
            kb_cols_nl, kb_cols_entity = await asyncio.gather(
                adapter.get_columns_by_query(query, company_code, connection_id, top_k=30),
                adapter.get_columns_by_query(entity_query, company_code, connection_id, top_k=30),
            )
            # Deduplicate by (table, column); entity results come second so they fill gaps.
            seen: set[tuple[str, str]] = set()
            merged: list = []
            for r in kb_cols_nl + kb_cols_entity:
                key = ((r.get("table") or "").lower(), r.get("column", ""))
                if key not in seen:
                    seen.add(key)
                    merged.append(r)

            extra_col_lines = _collect_ungrounded(merged)

            _log.debug(
                f"[context_assembler] Conflict KB search: found {len(extra_col_lines)} "
                f"ungrounded column signals (nl+entity) for query={query!r} "
                f"entity_query={entity_query!r}"
            )
        except Exception as e:
            _log.debug(f"[context_assembler] Conflict KB column search failed: {e}")

    rules_text = "\n".join(f"- {r['rule_text']}" for r in candidate_rules)
    col_summary = "; ".join(col_summary_lines) or "(no grounded columns)"
    extra_section = (
        "\n\nAdditional columns found by KB search (tables NOT yet grounded — "
        "may be better alternatives for this query):\n" + "\n".join(extra_col_lines)
    ) if extra_col_lines else ""

    prompt = f"""You are checking whether a stored feedback rule conflicts with schema evidence for a specific query.

User query: "{query}"
Query intent: {intent_summary}

Feedback rules that name a table preference:
{rules_text}

Currently grounded tables and their columns:
{col_summary}{extra_section}

Task: Does any rule push toward a table that is a WORSE FIT for this query than another available table? A conflict exists when:
- The rule's table lacks the metric columns directly, OR
- The rule's table requires an indirect multi-hop path (e.g. parent → line-item → product) while another table has those columns directly (e.g. sales_order_items.qty, sales_order_items.product_fk), OR
- The rule's table is a job/order header table but the query aggregates line-item level data that lives in a dedicated fact/items table.
Flag the conflict if a more direct and reliable table exists — even if the rule's table could technically answer the query via joins.

If has_conflict is true, also fill in:
- user_question: a natural, direct question to the user — mention the specific query topic and the exact rule, so the user immediately understands what you're asking. No generic phrasing.
- choice_follow_rule: a specific label that says what applying the rule means for THIS query (e.g. "Use oim_jobs as before — even though it may not have quantity columns")
- choice_use_schema: a specific label that says what the schema-based path means for THIS query (e.g. "Use sales_order_items — it has the quantity data this question needs")

Do not flag a conflict if the rule's table is actually correct or if both tables are equivalent."""

    try:
        llm = get_llm_lite().with_structured_output(ConflictVerdict, method="function_calling")
        result = await llm.ainvoke([{"role": "user", "content": prompt}])
        _log.info(
            f"[context_assembler] Conflict LLM verdict: has_conflict={result.has_conflict} "
            f"rule_table={result.rule_preferred_table!r} "
            f"schema_table={result.schema_preferred_table!r} "
            f"user_question={result.user_question!r} "
            f"choice_follow_rule={result.choice_follow_rule!r} "
            f"choice_use_schema={result.choice_use_schema!r}"
        )
        return result
    except Exception as e:
        _log.warning(f"[context_assembler] conflict LLM check failed: {e}")
        return ConflictVerdict(has_conflict=False)


def _format_conflict_question(query: str, verdict: ConflictVerdict) -> dict:
    """Format the interrupt payload. Question and choices are LLM-generated for conversational feel."""
    question = verdict.user_question or (
        f"For your question \"{query}\" — I noticed your earlier feedback "
        f"(\"{verdict.conflicting_rule_text}\") might not apply here. "
        f"{verdict.plain_english_explanation} How should I handle this?"
    )
    choices = [
        verdict.choice_follow_rule or "Apply my previous preference as-is",
        verdict.choice_use_schema or "Use what the schema shows is most appropriate for this question",
        "You decide — pick whichever fits this specific question best",
    ]
    return {
        "type": "conflict_detected",
        "question": question,
        "choices": choices,
        "rule_preferred_table": verdict.rule_preferred_table,
        "schema_preferred_table": verdict.schema_preferred_table,
        "conflicting_rule_text": verdict.conflicting_rule_text,
    }


async def context_assembler_node(state: SQLAgentState) -> Command:
    """Assemble the final SQL generation context from all accumulated KB data."""
    await adispatch_custom_event("context_assembler_start", {
        "message": "Analyzing business rules and assembling query context...",
    })
    await stream_reasoning("context_assembler", "assembly",
        "All investigation steps are complete. Now I'm pulling everything together — "
        "the schema definitions, join paths, business rules, mandatory filters, and "
        "any computed column logic — into a structured context the SQL generator can use directly. "
        "This is the last preparation step before writing the actual query."
    )

    intent = state.get("structured_intent") or {}
    grounded_tables = list(state.get("grounded_tables", []))
    schema_ddl = state.get("schema_ddl", "")
    column_map = dict(state.get("column_map", {}))
    effective_tables = state.get("effective_tables", [])
    effective_tables_map = {t.lower(): t for t in effective_tables}
    grounded_lower = {t.lower() for t in grounded_tables}

    # Re-parse column_map from accumulated DDL if column_map is sparse
    if schema_ddl and len(column_map) < len(grounded_tables):
        column_map = parse_column_map_from_ddl(schema_ddl)

    kb_tables = state.get("kb_tables", [])
    kb_constraints_raw = state.get("kb_constraints", [])
    kb_business_rules: list[KBBusinessRuleResult] = state.get("kb_business_rules", [])
    mandatory_filters = state.get("mandatory_filters", [])
    feedback_rules = state.get("feedback_rules", [])
    approved_feedback_rules = state.get("approved_feedback_rules", []) or []
    feedback_instructions = state.get("feedback_instructions", []) or []
    feedback_sql_examples = state.get("feedback_sql_examples", []) or []
    feedback_context = state.get("feedback_context")

    # ── DEBUG: Log feedback context availability ──────────────────────────────
    _log.info(
        f"[context_assembler] Feedback context loaded: "
        f"feedback_rules={len(feedback_rules)}, "
        f"approved_feedback_rules={len(approved_feedback_rules)}, "
        f"feedback_instructions={len(feedback_instructions)}, "
        f"feedback_sql_examples={len(feedback_sql_examples)}"
    )
    if feedback_instructions:
        for i, instr in enumerate(feedback_instructions):
            rule_text = (instr.get("rule_text") or "").strip()[:100]
            _log.info(f"  [FI-{i+1}] {rule_text}...")
    if feedback_sql_examples:
        for i, ex in enumerate(feedback_sql_examples):
            q = (ex.get("user_question") or "").strip()[:80]
            _log.info(f"  [FSE-{i+1}] Q: {q}...")

    column_map_str = "\n".join(
        f"{tbl}: {', '.join(cols)}" for tbl, cols in column_map.items()
    )
    def _fmt_table_profile(r: dict) -> str:
        _type_label = r.get('table_type', 'unknown')
        if r.get('entity_type'):
            _type_label = f"{_type_label} | {r['entity_type']}"
        if r.get('is_cruft'):
            return f"- {r['table']} [{_type_label}]: FRAMEWORK/INTERNAL TABLE — NOT a business table; do not use in SQL"
        parts = [f"- {r['table']} [{_type_label}]: {r['business_purpose']}"]
        if r.get("primary_key"):
            parts.append(f"  PK: {', '.join(r['primary_key'])} ({r.get('pk_source', 'ddl')})")
        if r.get("foreign_keys"):
            fk_strs = [f"{fk['column']} → {fk['ref_table']}.{fk['ref_column']}" for fk in r["foreign_keys"]]
            parts.append(f"  FK: {', '.join(fk_strs)}")
        hints = []
        if r.get("has_status_column"):
            hints.append("has status column")
        if r.get("has_time_columns"):
            hints.append("has time columns")
        if hints:
            parts.append(f"  Hints: {', '.join(hints)}")
        return "\n".join(parts)

    kb_tables_summary = "\n".join(
        _fmt_table_profile(r)
        for r in kb_tables
        if r.get("table") and r.get("business_purpose")
    ) or "No KB table profiles available"
    feedback_rules_str = (
        "\n".join(f"{i + 1}. {r}" for i, r in enumerate(feedback_rules)) if feedback_rules else "No feedback rules"
    )
    query_str = (intent.get("intent_summary") or state.get("query", ""))
    effective_tables_str = ", ".join(
        rank_table_names_for_query(effective_tables, search_terms=query_str, limit=80)
    )

    # ── Pre-enrichment: surface metric-carrying tables missed by orchestrator ────
    # Before conflict detection, do a lightweight KB column search for this query.
    # This catches the case where the orchestrator never grounded the table that
    # stores the requested metric (e.g. sales_order_items.qty when the query asks
    # for "most sold products") — either because feedback rules anchored exploration
    # to the wrong table, or because graph expansion missed the FK neighbour.
    # Running this BEFORE conflict detection ensures the conflict LLM can see the
    # correct metric table when it evaluates rule vs schema evidence.
    if feedback_rules or state.get("replan_count", 0) > 0:
        try:
            _pre_cols = await KBAdapter().get_columns_by_query(
                state.get("query", ""), state.get("company_code", ""), state["connection_id"]
            )
            _pre_new: list[str] = []
            for _rc in _pre_cols:
                _rtbl = (_rc.get("table") or "").lower()
                if _rtbl and _rtbl not in grounded_lower and _rtbl in effective_tables_map:
                    _canonical = effective_tables_map[_rtbl]
                    if _canonical not in _pre_new:
                        _pre_new.append(_canonical)
            if _pre_new:
                _pre_new = _pre_new[:5]  # cap at 5 to limit DDL growth
                grounded_tables.extend(_pre_new)
                grounded_lower.update(t.lower() for t in _pre_new)
                _pre_ldb = get_langchain_db(state["connection_id"])
                _pre_ddl = await get_cached_table_schema(
                    state["connection_id"], _pre_new, _pre_ldb, state["user_id"]
                )
                schema_ddl += "\n\n" + _pre_ddl
                column_map.update(parse_column_map_from_ddl(_pre_ddl))
                # Rebuild column_map_str so synthesis_input sees the new tables
                column_map_str = "\n".join(
                    f"{tbl}: {', '.join(cols)}" for tbl, cols in column_map.items()
                )
                _log.info(
                    f"[context_assembler] Pre-enriched grounding with {len(_pre_new)} "
                    f"KB-column-search tables: {_pre_new}"
                )
        except Exception as _pre_exc:
            _log.debug(f"[context_assembler] Pre-enrichment failed (non-fatal): {_pre_exc}")

    # ── Conflict detection: feedback rule vs schema evidence ─────────────────
    # Idempotent across interrupt/resume: verdict and resolution are persisted in
    # state so the LLM is called exactly once and the user's choice survives the
    # graph checkpoint/resume cycle.
    _conflict_resolution: str | None = state.get("conflict_resolution")
    _cached_verdict = state.get("conflict_verdict")
    _verdict: ConflictVerdict | None = (
        ConflictVerdict(**_cached_verdict) if _cached_verdict else None
    )

    if _verdict is not None:
        # Already ran before interrupt — skip LLM entirely on this resume execution
        _log.debug(
            f"[context_assembler] Conflict detection: restoring cached verdict "
            f"has_conflict={_verdict.has_conflict!r} from state (resume path)"
        )
    elif feedback_rules and grounded_tables:
        # Stage 1: cheap regex pre-filter (no LLM cost)
        effective_set = {t.lower() for t in effective_tables}
        _candidates = _regex_candidate_rules(feedback_rules, effective_set)
        _log.debug(
            f"[context_assembler] Conflict pre-filter: {len(feedback_rules)} rule(s), "
            f"{len(_candidates)} candidate(s): "
            f"{[c['candidate_table'] for c in _candidates]}"
        )
        if _candidates:
            # Stage 2: LLM verification (small model, structured output).
            # Passes company_code so the verifier can do a proactive KB column
            # search for ungrounded alternative tables.
            _verdict = await _llm_verify_conflict(
                query=state.get("query", ""),
                candidate_rules=_candidates,
                grounded_tables=grounded_tables,
                column_map=column_map,
                intent_summary=query_str,
                company_code=state.get("company_code", ""),
                connection_id=state.get("connection_id"),
                effective_tables_set=effective_set,
                intent=intent,
            )
        else:
            _log.debug("[context_assembler] Conflict detection: no regex candidates — skipped LLM check")
    else:
        _log.debug(
            f"[context_assembler] Conflict detection skipped: "
            f"feedback_rules={bool(feedback_rules)}, grounded_tables={bool(grounded_tables)}"
        )

    if _verdict is not None and _verdict.has_conflict and _conflict_resolution is None:
        _conflict_payload = _format_conflict_question(state.get("query", ""), _verdict)
        _log.info(
            f"[context_assembler] Sending interrupt to frontend: "
            f"question={_conflict_payload.get('question', '')!r} "
            f"choices={_conflict_payload.get('choices', [])}"
        )
        # interrupt() pauses the graph here on first run; returns user's choice on resume.
        # resume_value may arrive as a bare string "2" or a dict {"choice": "2"}.
        _resume = interrupt(_conflict_payload)
        if isinstance(_resume, dict):
            _conflict_resolution = str(_resume.get("choice", "")).strip()
        else:
            _conflict_resolution = str(_resume).strip()
        _log.info(
            f"[context_assembler] Conflict resolved by user: choice={_conflict_resolution!r}"
        )
    elif _verdict is not None and not _verdict.has_conflict:
        _log.debug(
            f"[context_assembler] LLM found no conflict: "
            f"rule_table={_verdict.rule_preferred_table!r} "
            f"schema_table={_verdict.schema_preferred_table!r}"
        )

    mandatory_filter_lines_ctx = [
        f"- {c['bound']}  — {c['business_context']}"
        for c in kb_constraints_raw
        if _is_constraint(c) and c.get("bound")
    ]
    # Business rules — agent4 records with record_type="business_rule" are converted
    # and routed to kb_business_rules at tool time; agent7 rules land there directly.
    # Both arrive in the same KBBusinessRuleResult format.
    _rule_entries: list[str] = []
    for r in kb_business_rules:
        desc = r.get("description", "")
        if not desc:
            continue
        rule_type = r.get("rule_type", "other")
        rule_id = r.get("rule_id", "rule")
        parts = [f"[{rule_type}] {rule_id}: {desc}"]
        if r.get("sql_hint"):
            parts.append(f"   SQL: {r['sql_hint']}")
        if r.get("affected_tables"):
            parts.append(f"   Tables: {', '.join(r['affected_tables'])}")
        if r.get("affected_columns"):
            parts.append(f"   Columns: {', '.join(r['affected_columns'])}")
        _rule_entries.append("\n".join(parts))
    business_rule_lines_ctx = [
        f"{i + 1}. {entry}"
        for i, entry in enumerate(_rule_entries)
    ]
    kb_mandatory_filters_str = "\n".join(mandatory_filter_lines_ctx[:15]) or "None"
    kb_business_rules_str = "\n".join(business_rule_lines_ctx[:10]) or "None"

    # Expand schema for cross-table mandatory filter joins BEFORE synthesis
    new_tables: list[str] = []
    for mf in mandatory_filters:
        jt = mf.get("join_table", "")
        if mf.get("requires_join") and jt and jt.lower() not in grounded_lower and jt.lower() in effective_tables_map:
            exact = effective_tables_map[jt.lower()]
            new_tables.append(exact)
            grounded_tables.append(exact)
            grounded_lower.add(jt.lower())

    if new_tables:
        langchain_db = get_langchain_db(state["connection_id"])
        try:
            extra_ddl = await get_cached_table_schema(
                state["connection_id"], new_tables, langchain_db, state["user_id"]
            )
            schema_ddl += "\n\n" + extra_ddl
            column_map.update(parse_column_map_from_ddl(extra_ddl))
        except Exception as e:
            _log.error(f"[context_assembler] DDL fetch for mandatory join tables failed: {e}")

    mandatory_sql_lines = [
        f"- {mf['sql_fragment']}  ({mf['description']})"
        for mf in mandatory_filters
        if mf.get("sql_fragment")
    ]
    mandatory_join_lines = []
    for mf in mandatory_filters:
        if mf.get("requires_join") and mf.get("join_table") and mf.get("join_condition"):
            condition = _rewrite_join_condition(
                mf["join_condition"], mf["join_table"], grounded_tables, column_map
            )
            mandatory_join_lines.append(f"- JOIN {mf['join_table']} ON {condition}")
    mandatory_sql_block = "\n".join(mandatory_sql_lines) if mandatory_sql_lines else "None"
    mandatory_joins_block = "\n".join(mandatory_join_lines) if mandatory_join_lines else "None"

    _override_note = ""
    if _conflict_resolution == "1" and _verdict:
        _override_note = (
            f"\n⚠️  USER DECISION: The user confirmed the rule "
            f"'{_verdict.conflicting_rule_text}' applies to this query. Enforce it exactly.\n"
        )
    elif _conflict_resolution == "2" and _verdict:
        _override_note = (
            f"\n⚠️  USER DECISION: The user chose to OVERRIDE the rule "
            f"'{_verdict.conflicting_rule_text}' for this specific query. "
            f"Use '{_verdict.schema_preferred_table}' as the primary source instead. "
            f"Do NOT apply the overridden rule anywhere in this query.\n"
        )
    # choice "3" or None: no override note; synthesis LLM decides freely

    # When the user overrides a feedback rule, remove it from downstream context so
    # the SQL generator doesn't re-apply it via the PRIORITY RULES block. The rule
    # stays in the stored feedback_rules list (not mutated here) — it just doesn't
    # appear in this query's assembled context or synthesis input.
    _effective_feedback_rules = list(feedback_rules)
    if _conflict_resolution == "2" and _verdict and _verdict.conflicting_rule_text:
        _ct = _verdict.conflicting_rule_text.strip()
        _effective_feedback_rules = [r for r in _effective_feedback_rules if r.strip() != _ct]
        if len(_effective_feedback_rules) < len(feedback_rules):
            feedback_rules_str = (
                "\n".join(f"{i + 1}. {r}" for i, r in enumerate(_effective_feedback_rules))
                if _effective_feedback_rules else "No feedback rules"
            )
            _log.info(
                f"[context_assembler] Overridden rule stripped from context: {_ct!r}; "
                f"{len(_effective_feedback_rules)} rule(s) remain"
            )

    synthesis_input = f"""{_override_note}⚡ HIGH PRIORITY — FIRST SOURCE OF TRUTH — You MUST apply these before everything below, no exceptions:
Rules are numbered newest-first. Rule #1 ALWAYS has ABSOLUTE PRECEDENCE. If rules conflict, the lower-numbered rule wins.

STRICT USER CORRECTIONS (past user feedback — ABSOLUTE OVERRIDE — you MUST follow these exactly):
{feedback_rules_str}

MANDATORY BUSINESS GOVERNANCE (KB Business Rules — MANDATORY, apply to every query without exception):
{kb_business_rules_str}

---

Query Intent:
Metric: {intent.get('metric', 'N/A')}
Dimensions: {', '.join(intent.get('dimensions', []))}
Filters: {', '.join(intent.get('filters', []))}
Time Range: {intent.get('time_range', 'N/A')}
Summary: {intent.get('intent_summary', '')}

KB Table Profiles:
{kb_tables_summary}

MANDATORY FILTERS (already decided — enforce deterministically, do NOT re-evaluate):
{mandatory_sql_block}

REQUIRED JOINs for mandatory filters (MUST appear in final SQL — do not omit or describe as optional):
{mandatory_joins_block}

KB Constraints & Filters:
{kb_mandatory_filters_str}

Current Schema DDL:
{schema_ddl or 'No schema available yet'}

Column Map:
{column_map_str if column_map_str else 'No columns mapped yet'}

SQL Dialect: {state.get('sql_dialect', state['db_type'])}

Effective Tables List:
{effective_tables_str}

Please synthesize a complete SQL generation brief."""

    try:
        synthesis_llm = get_llm_lite().with_structured_output(ContextSynthesisOutput, method="function_calling")
        synthesis_result: ContextSynthesisOutput = await synthesis_llm.ainvoke([
            {"role": "system", "content": CONTEXT_SYNTHESIS_PROMPT},
            {"role": "user", "content": synthesis_input},
        ])
        # Fallback join table extraction
        if not synthesis_result.required_join_tables and "join" in synthesis_result.synthesis_text.lower():
            mentioned = re.findall(r'`([a-zA-Z0-9_]+)`', synthesis_result.synthesis_text)
            synthesis_result.required_join_tables = [
                effective_tables_map[t.lower()]
                for t in mentioned
                if t.lower() in effective_tables_map and t.lower() not in grounded_lower
            ]
    except Exception as e:
        _log.error(f"[context_assembler] Synthesis LLM failed: {e}")
        synthesis_result = ContextSynthesisOutput(
            synthesis_text=f"Synthesis failed: {str(e)}. Using basic context.",
            required_join_tables=[],
        )

    # Expand schema for synthesis-required join tables
    synthesis_new: list[str] = []
    for t in synthesis_result.required_join_tables:
        t_lower = t.lower()
        if t_lower in effective_tables_map and t_lower not in grounded_lower:
            exact = effective_tables_map[t_lower]
            synthesis_new.append(exact)
            new_tables.append(exact)
            grounded_tables.append(exact)
            grounded_lower.add(t_lower)

    if synthesis_new:
        langchain_db = get_langchain_db(state["connection_id"])
        try:
            new_ddl = await get_cached_table_schema(
                state["connection_id"], synthesis_new, langchain_db, state["user_id"]
            )
            schema_ddl += "\n\n" + new_ddl
            column_map.update(parse_column_map_from_ddl(new_ddl))
        except Exception as e:
            _log.error(f"[context_assembler] DDL fetch for synthesis join tables failed: {e}")

    # Build assembled_context
    dialect_rules = _build_dialect_rules_block(state.get("sql_dialect", state["db_type"]))
    column_map_section = "\n".join(f"{tbl}: {', '.join(cols)}" for tbl, cols in column_map.items())

    # Column intelligence section
    kb_columns = state.get("kb_columns", [])
    col_intel_lines = []
    for c in kb_columns:
        dtype_up = c["datatype"].upper()
        col_lo = c["column"].lower()
        is_date = any(t in dtype_up for t in ("DATE", "TIME", "YEAR", "TIMESTAMP"))
        is_blob = any(t in dtype_up for t in ("BLOB", "BINARY", "VARBINARY"))
        is_fk = col_lo.endswith("_fk") or col_lo.endswith("_id") or col_lo == "id"
        if is_blob:
            continue
        hints = []
        if c["role"] == "temporal" and is_date:
            hints.append("temporal")
        elif c["role"] in ("metric", "identifier"):
            hints.append(c["role"])
        agg = c["aggregation"]
        if agg not in ("NONE", "") and not (agg == "SUM" and is_fk):
            hints.append(f"agg={agg}")
        if c["null_handling"] == "COALESCE":
            hints.append("COALESCE_nulls")
        elif c["null_handling"] == "STRICT":
            hints.append("non-nullable")
        elif not c.get("nullable", True):
            # DDL says NOT NULL but null_handling isn't STRICT — surface the DDL constraint
            hints.append("NOT NULL")
        if c["is_primary"]:
            hints.append("PK")
        if c["is_foreign"]:
            hints.append("FK")
        if hints:
            col_intel_lines.append(f"  {c['table']}.{c['column']} ({c['datatype']}): {', '.join(hints)}")

    # Join paths section
    kb_joins = state.get("kb_joins", [])
    join_paths_lines = [_format_join_line(j) for j in kb_joins]

    # Safety net: auto-run graph join planning for aggregation or join-heavy queries
    # when the orchestrator did not explicitly call schema_graph_analysis.  This
    # ensures the join sequence passed to the SQL generator is always graph-optimal
    # (minimum-cost path, correct intermediate tables) regardless of which tools the
    # orchestrator chose to invoke.
    intent_classification = state.get("intent_classification", {})
    if (
        kb_joins
        and len(grounded_tables) >= 2
        and (intent_classification.get("is_join_heavy") or intent_classification.get("is_aggregation"))
    ):
        try:
            full_graph = await get_cached_graph(state["company_code"], state["connection_id"])
            auto_planned, auto_intermediates, path_failed = plan_join_paths(
                kb_joins, grounded_tables, G=full_graph
            )
            if path_failed:
                join_paths_lines.insert(
                    0,
                    "WARNING: No join path found between grounded tables — "
                    "JOIN conditions may be incomplete or incorrect.",
                )
                _log.warning(
                    "[context_assembler] Join path planning failed for tables %s",
                    grounded_tables,
                )
            elif auto_planned:
                kb_joins = auto_planned
                join_paths_lines = [_format_join_line(j) for j in kb_joins]
                if auto_intermediates:
                    new_inter = [
                        effective_tables_map[t.lower()]
                        for t in auto_intermediates
                        if t.lower() in effective_tables_map and t.lower() not in grounded_lower
                    ]
                    if new_inter:
                        langchain_db = get_langchain_db(state["connection_id"])
                        try:
                            inter_ddl = await get_cached_table_schema(
                                state["connection_id"], new_inter, langchain_db, state["user_id"]
                            )
                            schema_ddl += "\n\n" + inter_ddl
                            column_map.update(parse_column_map_from_ddl(inter_ddl))
                            # Recompute column_map_section and column_map_str so the
                            # new tables appear in the assembled context sections.
                            column_map_section = "\n".join(
                                f"{tbl}: {', '.join(cols)}" for tbl, cols in column_map.items()
                            )
                        except Exception as ddl_err:
                            _log.warning(
                                f"[context_assembler] Auto-graph intermediate DDL failed: {ddl_err}"
                            )
                        grounded_tables.extend(new_inter)
                        grounded_lower.update(t.lower() for t in new_inter)
                _log.info(
                    f"[context_assembler] Auto-graph safety net: "
                    f"{len(auto_planned)} planned joins, intermediates={auto_intermediates}"
                )
        except Exception as exc:
            _log.warning(f"[context_assembler] Auto-graph analysis failed: {exc}")

    # Metrics section (capped)
    kb_metrics = state.get("kb_metrics", [])
    intent_metric = (intent.get("metric") or "").lower()
    is_simple_count = any(w in intent_metric for w in ("count", "how many", "number of", "total count"))
    if is_simple_count:
        count_m = [m for m in kb_metrics if m.get("aggregation", "").upper() in ("COUNT", "COUNT_DISTINCT")]
        other_m = [m for m in kb_metrics if m not in count_m]
        kb_metrics = (count_m + other_m)[:5]
    else:
        kb_metrics = kb_metrics[:8]
    metrics_lines = []
    for m in kb_metrics:
        formula = (m.get("formula") or "").strip()
        col = m.get("column") or ""
        agg = (m.get("aggregation") or "").upper()
        if formula:
            # avoid double-wrapping if formula already contains the aggregation call
            already_wrapped = agg and formula.upper().startswith(f"{agg}(")
            expr = formula if already_wrapped else (f"{agg}({formula})" if agg else formula)
        else:
            expr = f"{agg}({col})" if agg else col
        null_hint = m.get("null_handling", "")
        impact = m.get("business_impact", "")
        annotation = " | ".join(filter(None, [impact, f"NULL:{null_hint}" if null_hint and null_hint != "IGNORE" else ""]))
        metric_line = (
            f"METRIC {m['metric_name']}: USE {expr} — do NOT use stored columns like actual_gp"
            + (f"  [{annotation}]" if annotation else "")
        )
        biz_ctx = (m.get("business_context") or "").strip()
        if biz_ctx:
            metric_line += f"\n  RULES: {biz_ctx}"
        metrics_lines.append(metric_line)

    # Constraints section (table-scoped only, exclude duplicated mandatory fragments)
    mandatory_fragments = {mf["sql_fragment"] for mf in mandatory_filters if mf.get("sql_fragment")}
    constraint_lines = [
        f"-- {c['bound']}  ({c['business_context']})"
        for c in sorted(
            (c for c in kb_constraints_raw if _is_constraint(c) and c.get("bound") and c["bound"] not in mandatory_fragments),
            key=lambda c: c.get("confidence", 0.5),
            reverse=True,
        )
    ]

    # Derived logic and query patterns
    kb_derived_logic = state.get("kb_derived_logic", [])
    derived_lines = []
    for d in kb_derived_logic:
        logic_id = d.get("logic_id", "")
        description = d.get("description", "")
        business_rationale = d.get("business_rationale", "")
        output_col = d.get("output_column", "")
        bound = d.get("bound", "")
        affected = d.get("affected_columns", [])
        # Header: logic_id + description if available
        header = f"-- [{logic_id}]" if logic_id else "--"
        if description:
            header += f" {description}"
        if d.get("has_unresolved"):
            unresolved = d.get("unresolved_references") or []
            header += f" [CAUTION: unresolved refs: {', '.join(unresolved[:4])}]"
        # Expression line
        if output_col and bound:
            expr_line = f"   {output_col} = {bound}"
        elif bound:
            expr_line = f"   {bound}"
        else:
            continue
        derived_lines.append(header)
        derived_lines.append(expr_line)
        if business_rationale:
            derived_lines.append(f"   Why: {business_rationale}")
        if affected:
            derived_lines.append(f"   Columns: {', '.join(affected[:6])}")

    # Process flows section (agent9 — status/stage lifecycle metadata)
    kb_flows = state.get("kb_flows", [])
    flow_lines = []
    for f in kb_flows:
        header = f"FLOW {f['flow_name']}"
        parts = []
        if f.get("primary_table"):
            parts.append(f"primary_table={f['primary_table']}")
        if f.get("status_column"):
            parts.append(f"status_column={f['status_column']}")
        if parts:
            header += ": " + ", ".join(parts)
        if f.get("description"):
            header += f" — {f['description']}"
        flow_lines.append(header)
        stages = f.get("stages") or []
        if stages:
            stage_labels = []
            for s in stages:
                label = s.get("name", "?")
                if s.get("is_terminal"):
                    label += " [terminal]"
                desc = (s.get("description") or "").strip()
                if desc:
                    label += f" ({desc})"
                stage_labels.append(label)
            flow_lines.append(f"  Stages: {' → '.join(stage_labels)}")
        terminals = f.get("terminal_states") or []
        if terminals:
            flow_lines.append(f"  Terminals: {', '.join(terminals)}")

    sections = ["=== CONTEXT FOR SQL GENERATION ===", ""]

    # ── CONFLICT RESOLUTION OVERRIDE (highest priority — user answered the interrupt) ─
    # Must appear at the very top so the SQL generator reads it before any rule
    # that might contradict it. The matching rule was also removed from the
    # PRIORITY RULES block below so there is no silent re-application.
    if _override_note:
        sections += [
            "=== ACTIVE USER OVERRIDE — THIS SUPERSEDES ALL STORED RULES BELOW ===",
            _override_note.strip(),
            "",
        ]

    # ── SESSION MEMORY (prior turns in this conversation) ─────────────────────
    session_digest_rendered = state.get("session_digest_rendered", "")
    if session_digest_rendered:
        sections.append(session_digest_rendered)

    # ── PRIOR SQL REUSE INSTRUCTION (defense-in-depth for follow-ups) ────────
    # When this is a follow-up (refine/extend/repeat) and prior SQL exists,
    # instruct the SQL generator to base its output on the prior SQL rather than
    # generating from scratch. This is the fallback for when the sql_modifier
    # shortcut path was not taken (e.g. validator rejection caused full regen).
    follow_up_type = state.get("follow_up_type")
    if follow_up_type in ("refine", "extend", "repeat"):
        session_digest = state.get("session_digest")
        if session_digest and session_digest.recent_turns:
            for turn in session_digest.recent_turns:
                if turn.outcome in ("success", "clarified") and turn.generated_sql:
                    sections.append(
                        "=== PRIOR SQL (REUSE AS BASE — THIS IS A FOLLOW-UP) ===\n"
                        "The user is modifying a prior successful query. Use the SQL below as your "
                        "structural base. Modify it minimally to satisfy the new request. Do NOT "
                        "restructure joins, change table choices, or alter the fundamental approach "
                        "unless the user explicitly asks for it.\n"
                        f"Follow-up type: {follow_up_type}\n"
                        f"Prior SQL:\n{turn.generated_sql}"
                    )
                    break

    # ── FEEDBACK CONTEXT (regeneration path only) ───────────────────────────
    # When the feedback_regenerate graph variant is running, this block is
    # populated with the source feedback row's fields. It MUST be the highest
    # priority directive — generation must avoid the previous failure mode
    # and honor the distilled rule above all other guidance.
    if feedback_context:
        fc_orig_query = (feedback_context.get("original_query") or "").strip() or "<none>"
        fc_orig_sql = (feedback_context.get("original_sql") or "").strip() or "<no SQL — chat response was non-SQL>"
        fc_comment = (feedback_context.get("user_comment") or "").strip() or "<none>"
        fc_rule = (feedback_context.get("rule_text") or "").strip() or "<none>"
        sections += [
            "=== FEEDBACK CONTEXT (HIGHEST PRIORITY — user reported issue with previous response) ===",
            f"USER QUESTION: {fc_orig_query}",
            f"PREVIOUS SQL (incorrect per user): {fc_orig_sql}",
            f"USER COMMENT: {fc_comment}",
            f"DISTILLED RULE (LLM-extracted from comment): {fc_rule}",
            "INSTRUCTION: Generate SQL that avoids the failure mode above. The DISTILLED RULE is authoritative; honor it strictly.",
            "",
        ]

    # ── USER-STATED CONSTRAINTS (universal — every path) ───────────────────
    # Clarification answers come straight from the user during this turn.
    # They are authoritative — same priority as feedback rules — and override
    # any default assumption or KB-inferred interpretation. Placed here (above
    # schema/business-rules sections) so the SQL generator reads them before
    # any context that might pull a different default.
    clarification_answers_priority = state.get("clarification_answers") or []
    if clarification_answers_priority:
        if isinstance(clarification_answers_priority, list):
            qa_lines = [
                f"- Q: {a.get('question_text', a.get('question_id', '?'))}\n  A: {a.get('answer', '(no answer)')}"
                for a in clarification_answers_priority
            ]
        else:
            qa_lines = [f"- {k}: {v}" for k, v in clarification_answers_priority.items()]
        sections += [
            "=== USER-STATED CONSTRAINTS (HIGHEST PRIORITY — explicit user clarifications, treat as authoritative) ===",
            "These answers came directly from the user this turn. The SQL MUST honor them exactly — they override any default assumption, KB inference, or schema-default interpretation.",
            *qa_lines,
            "",
        ]

    # ── Organization prompt directives (INDUSTRY → COMPANY → USER hierarchy) ─
    # Resolved once at request time by the router and stored in state.
    # Placed first so the SQL generator reads business intent before schema.
    prompt_context_block = (state.get("prompt_context_block") or "").strip()
    if prompt_context_block:
        sections += ["=== ORGANIZATION DIRECTIVES ===", prompt_context_block, ""]

    # Priority rules: verbatim feedback corrections + KB business rules at the top
    # so the SQL generator reads them before schema and column map.
    priority_lines = []
    if _effective_feedback_rules:
        priority_lines.append("--- STRICT USER CORRECTIONS (ABSOLUTE OVERRIDE — you MUST follow these exactly, no exceptions) ---")
        priority_lines.append("[Numbered newest-first. Rule #1 has ABSOLUTE PRECEDENCE. Lower-numbered rules override higher-numbered rules on the same topic.]")
        priority_lines.extend(f"{i + 1}. {r}" for i, r in enumerate(_effective_feedback_rules))
        priority_lines.append("")
    if feedback_instructions:
        priority_lines.append("--- DOMAIN RULES (from approved feedback & KB Chat — ABSOLUTE OVERRIDE) ---")
        priority_lines.append("[Apply these business rules to every matching query without exception.]")
        for i, instr in enumerate(feedback_instructions):
            rule = (instr.get("rule_text") or "").strip()
            if rule:
                priority_lines.append(f"{i + 1}. {rule}")
        priority_lines.append("")
        _log.info(f"[context_assembler] Injected {len(feedback_instructions)} DOMAIN RULES into priority_lines")
    else:
        _log.debug("[context_assembler] No feedback_instructions to inject (empty list)")
    if feedback_sql_examples:
        priority_lines.append("--- APPROVED SQL EXAMPLES (use as structural reference) ---")
        priority_lines.append("[When query matches pattern, mirror this SQL structure.]")
        for i, ex in enumerate(feedback_sql_examples):
            q     = (ex.get("user_question") or "").strip()
            sql   = (ex.get("approved_sql") or "").strip()
            rat   = (ex.get("rationale") or "").strip()
            strat = (ex.get("strategy") or "").strip()
            if q:     priority_lines.append(f"{i + 1}. Q: {q}")
            if sql:   priority_lines.append(f"   SQL: {sql}")
            if rat:   priority_lines.append(f"   Rationale: {rat}")
            if strat: priority_lines.append(f"   Strategy: {strat}")
        priority_lines.append("")
        _log.info(f"[context_assembler] Injected {len(feedback_sql_examples)} APPROVED SQL EXAMPLES into priority_lines")
    else:
        _log.debug("[context_assembler] No feedback_sql_examples to inject (empty list)")
    if approved_feedback_rules:
        priority_lines.append("--- APPROVED FEEDBACK RULES (admin-approved corrections from past user feedback — ABSOLUTE OVERRIDE) ---")
        priority_lines.append("[Each entry shows the past user question, the admin-approved corrected SQL, and the distilled rule. Honor the rule and structure your SQL similarly when the question matches.]")
        for i, fr in enumerate(approved_feedback_rules):
            q = (fr.get("user_question") or fr.get("source_question") or "").strip()
            sql = (fr.get("approved_sql") or fr.get("sql_query") or "").strip()
            rule = (fr.get("rule_text") or "").strip()
            rationale = (fr.get("rationale") or "").strip()
            entry_lines = [f"{i + 1}. RULE: {rule or '(no rule text)'}"]
            if q:
                entry_lines.append(f"   For question: {q}")
            if sql:
                entry_lines.append(f"   Approved SQL: {sql}")
            if rationale:
                entry_lines.append(f"   Rationale: {rationale}")
            priority_lines.extend(entry_lines)
        priority_lines.append("")
    if business_rule_lines_ctx:
        priority_lines.append("--- KB GOVERNANCE RULES (MANDATORY — apply to every query without exception) ---")
        priority_lines.append("[Numbered newest-first. Rule #1 has ABSOLUTE PRECEDENCE. Lower-numbered rules override higher-numbered rules on the same topic.]")
        priority_lines.extend(business_rule_lines_ctx)
    if priority_lines:
        sections += [
            "=== PRIORITY RULES — FIRST SOURCE OF TRUTH — You MUST apply these before all sections below ===",
            *priority_lines,
            "",
        ]

    # Prune schema DDL to only grounded tables — join table DDL is redundant since
    # the JOIN PATHS section already tells the SQL generator the join conditions.
    # grounded_tables here is the local copy which already includes mandatory-filter
    # tables and auto-graph intermediates added earlier in this function.
    _schema_keep = {t.lower() for t in grounded_tables}
    _pruned_schema_ddl = _prune_ddl_to_tables(schema_ddl, _schema_keep) or schema_ddl
    _log.info(
        f"[context_assembler] Schema pruned: {len(_schema_keep)} keep-tables, "
        f"{len(_pruned_schema_ddl)} chars (original {len(schema_ddl)} chars)"
    )
    # Phase 4: enrich the pruned DDL with KB column descriptions, FK targets, and
    # Phase 2 statistical fingerprints (numeric ranges/avgs, distinct counts, low-
    # cardinality samples). Best-effort — any KB read failure falls back to the
    # pruned DDL as-is; rich formatting is context enrichment, never correctness.
    _company_code = state.get("company_code", "")
    _connection_id = state.get("connection_id")
    if _connection_id and _company_code and list(_schema_keep):
        try:
            _kb = KBAdapter(connection_id=_connection_id)
            _kb_cols, _kb_joins = await asyncio.gather(
                _kb.get_columns(list(_schema_keep), _company_code, _connection_id),
                _kb.get_joins(list(_schema_keep), _company_code, _connection_id),
            )
            _rich_schema_ddl = format_rich_ddl(
                _pruned_schema_ddl,
                [dict(r) for r in kb_tables if dict(r).get("table")],
                [dict(r) for r in _kb_cols],
                [dict(r) for r in _kb_joins],
            )
            if _rich_schema_ddl:
                _pruned_schema_ddl = _rich_schema_ddl
                _log.info(
                    f"[context_assembler] Rich DDL applied: {len(_kb_cols)} columns, "
                    f"{len(_kb_joins)} joins across {len(_schema_keep)} tables"
                )
            else:
                _log.debug("[context_assembler] Rich DDL produced nothing — keeping pruned DDL")
        except Exception as _rich_exc:
            _log.debug(f"[context_assembler] Rich DDL enrichment failed (non-fatal): {_rich_exc}")
    sections += ["=== SCHEMA ===", _pruned_schema_ddl, ""]
    sections += ["=== COLUMN MAP ===", column_map_section or "(no columns parsed)", ""]
    if col_intel_lines:
        sections += ["=== COLUMN INTELLIGENCE ==="] + col_intel_lines + [""]

    # Role mappings section — schema columns representing business roles (agent8)
    kb_role_mappings = state.get("kb_role_mappings", [])
    role_mapping_lines = []
    for r in kb_role_mappings:
        col_ref = r.get("column_id") or f"{r.get('table', '')}.{r.get('column', '')}"
        desc = (r.get("description") or "").strip()
        match_type = r.get("match_type", "exact")
        line = f"  ROLE {r['role_name']}: {col_ref}"
        if desc:
            line += f" — {desc}"
        if match_type in ("partial", "semantic"):
            line += f" [match={match_type}]"
        role_mapping_lines.append(line)
    if role_mapping_lines:
        sections += ["=== ROLE MAPPINGS (business actor → schema column) ==="] + role_mapping_lines + [""]

    if mandatory_sql_lines:
        sections += ["=== MANDATORY FILTERS (ALWAYS APPLY — DO NOT OMIT) ==="]
        sections += mandatory_sql_lines
        if mandatory_join_lines:
            sections += ["Required JOINs for above filters:"] + mandatory_join_lines
        sections += [""]
    sections += ["=== BUSINESS CONTEXT ===", synthesis_result.synthesis_text, ""]
    if join_paths_lines:
        sections += ["=== JOIN PATHS ==="] + join_paths_lines + [""]
    if metrics_lines:
        sections += ["=== METRICS & KPIs ==="] + metrics_lines + [""]

    # KPI formulas section (agent10 — composed from metrics + derived logic)
    kb_kpis = state.get("kb_kpis", [])
    kpi_lines = []
    for k in kb_kpis[:6]:
        kpi_name = k.get("kpi_name", "")
        if not kpi_name:
            continue
        table_ctx = k.get("table_context", "")
        header = f"KPI {kpi_name}"
        if table_ctx and table_ctx != "unknown":
            header += f" [{table_ctx}]"
        desc = (k.get("description") or "").strip()
        if desc:
            header += f": {desc}"
        if k.get("has_unresolved"):
            header += " [CAUTION: unresolved column refs — validate formula before use]"
        formula = (k.get("formula") or "").strip()
        deps = k.get("dependencies") or []
        kpi_lines.append(header)
        if formula:
            kpi_lines.append(f"  Formula: {formula}")
        if deps:
            kpi_lines.append(f"  Depends on: {', '.join(deps)}")
    if kpi_lines:
        sections += ["=== KPI FORMULAS (agent10 — use as SQL sub-expressions) ==="] + kpi_lines + [""]

    if constraint_lines:
        sections += ["=== CONSTRAINTS ==="] + constraint_lines + [""]
    if business_rule_lines_ctx:
        sections += ["=== KB BUSINESS RULES ==="] + business_rule_lines_ctx + [""]
    if derived_lines:
        sections += ["=== DERIVED LOGIC ==="] + derived_lines + [""]
    if flow_lines:
        sections += ["=== PROCESS FLOWS (status/stage lifecycle — use status_column for filtering) ==="] + flow_lines + [""]

    # ── COMPLEX path: inject user-approved execution contract ─────────────
    # Clarification answers (universal) are surfaced higher up in the
    # USER-STATED CONSTRAINTS block; only the COMPLEX-path-specific approved
    # execution plan is injected here.
    business_plan_md = state.get("business_plan_markdown") or ""

    if business_plan_md:
        sections += [
            "=== USER-APPROVED EXECUTION CONTRACT ===",
            "The following plan was reviewed and approved by the user.",
            "Your SQL MUST implement exactly what this plan specifies.",
            "",
            business_plan_md,
            "",
        ]

    sections += [
        "=== DIALECT RULES ===",
        dialect_rules,
        f"Database type: {state['db_type']}",
        f"User time context: {state.get('user_time_context', 'No time context available')}",
    ]

    assembled_context = "\n".join(sections)

    verified_required = {
        effective_tables_map[t.lower()]
        for t in synthesis_result.required_join_tables
        if t.lower() in effective_tables_map
    }

    _log.info(
        f"[context_assembler] Done: grounded={grounded_tables}, "
        f"new_tables={new_tables}, context_len={len(assembled_context)}"
    )

    # ── Metric-gap detection ─────────────────────────────────────────────
    # If the synthesis LLM explicitly reports that the requested metric cannot
    # be mapped to any grounded column, route back to the reflector with a
    # hint so it can schedule a targeted re-grounding step — instead of
    # handing a broken context to the SQL generator.
    synthesis_text = synthesis_result.synthesis_text or ""
    replan_count = state.get("replan_count", 0)
    has_gap = bool(_METRIC_GAP_PATTERN.search(synthesis_text))
    can_reroute = has_gap and replan_count < _MAX_GAP_REROUTES

    base_update: dict = {
        "assembled_context": assembled_context,
        "required_join_tables": list(set(new_tables) | verified_required),
        "conflict_verdict": _verdict.model_dump() if _verdict else None,
        "conflict_resolution": _conflict_resolution,
        "scratchpad": [{
            "step": "context_assembler",
            "new_tables_added": len(new_tables),
            "final_grounded_tables": grounded_tables,
            "context_length": len(assembled_context),
            "metric_gap_detected": has_gap,
        }],
    }

    if can_reroute:
        # Extract a short hint for the reflector: the first ~300 chars around
        # the gap marker usually captures the LLM's explanation.
        m = _METRIC_GAP_PATTERN.search(synthesis_text)
        start = max(0, (m.start() if m else 0) - 50)
        gap_hint = synthesis_text[start:start + 400].strip() or synthesis_text[:400]

        _log.warning(
            f"[context_assembler] Metric gap detected (replan_count={replan_count}); "
            f"routing to orchestrator_agent. Hint: {gap_hint[:120]}..."
        )
        await adispatch_custom_event("context_gap_detected", {
            "gap_hint": gap_hint[:400],
            "replan_count": replan_count,
        })
        base_update["context_gap_hint"] = gap_hint
        base_update["replan_count"] = replan_count + 1
        # Clear the assembled_context so the orchestrator path won't accidentally
        # ship a broken brief downstream — the assembler will rerun later.
        base_update["assembled_context"] = ""
        return Command(update=base_update, goto="orchestrator_agent")

    # Clear any lingering gap hint from prior iterations
    base_update["context_gap_hint"] = ""
    # Route to the n-best regeneration sub-graph when running the
    # feedback_regenerate variant (state.feedback_context populated by the
    # background job handler). Otherwise stay on the chat path via sql_decomposer.
    next_node = "sql_n_best_generator" if state.get("feedback_context") else "sql_decomposer"
    return Command(update=base_update, goto=next_node)
