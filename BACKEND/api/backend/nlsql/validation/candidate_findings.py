"""Shared deterministic classification for N-best SQL candidate validation."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from services.sql_guardrails import (
    validate_mandatory_filters,
    validate_sql_columns,
    validate_sql_joins,
    validate_sql_query,
)

_FROM_TABLE_RE = re.compile(r'\bFROM\s+[`"\[]?[A-Za-z_]', re.IGNORECASE)
_TABLE_DOT_COL_RE = re.compile(r"[A-Za-z_]\w*\s*\.\s*[A-Za-z_]")
_AGG_FUNC_PATTERN = re.compile(
    r"\b(SUM|AVG|COUNT|MIN|MAX|GROUP_CONCAT|STDDEV|VARIANCE)\s*\(",
    re.IGNORECASE,
)
_JOIN_PATTERN = re.compile(r"\bJOIN\b", re.IGNORECASE)

_TOOL_TO_SECTION: dict[str, str] = {
    "kb_schema_fetch": "=== SCHEMA ===",
    "kb_column_fetch": "=== COLUMN INTELLIGENCE ===",
    "kb_join_discovery": "=== JOIN PATHS ===",
    "kb_metric_lookup": "=== METRICS & KPIs ===",
    "kb_constraint_lookup": "=== CONSTRAINTS ===",
    "kb_derived_logic_lookup": "=== DERIVED LOGIC ===",
    "kb_mandatory_filter_lookup": "=== MANDATORY FILTERS",
}


@dataclass
class CandidateValidationResult:
    hard_findings: list[str] = field(default_factory=list)
    advisory_findings: list[str] = field(default_factory=list)

    @property
    def validator_ok(self) -> bool:
        return len(self.hard_findings) == 0

    @property
    def all_findings(self) -> list[str]:
        return self.hard_findings + self.advisory_findings


def is_clarification_stub(sql: str) -> bool:
    """Detect clarification pseudo-SQL with no real table.column references."""
    if not sql:
        return False
    stripped = sql.lstrip()
    if not re.match(r"(?i)(SELECT|WITH)\b", stripped):
        return False
    if not _FROM_TABLE_RE.search(sql):
        return True
    stripped = re.sub(r"'(?:[^']|'')*'", "''", sql)
    stripped = stripped.replace("`", "").replace('"', "").replace("[", "").replace("]", "")
    return _TABLE_DOT_COL_RE.search(stripped) is None


def _normalize_for_match(s: str) -> str:
    s = s.lower()
    s = s.replace("`", "")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _check_context_vs_plan(assembled_context: str, dynamic_plan: list) -> list[str]:
    issues: list[str] = []
    for step in dynamic_plan:
        if step.get("status") != "done":
            continue
        if not step.get("has_data", False):
            continue
        tool = step.get("tool_name", "")
        header = _TOOL_TO_SECTION.get(tool)
        if not header:
            continue
        idx = assembled_context.find(header)
        if idx == -1:
            issues.append(
                f"Plan step '{tool}' returned findings but '{header}' section "
                f"is absent from assembled context"
            )
            continue
        content_start = idx + len(header)
        next_section = assembled_context.find("===", content_start)
        body = (
            assembled_context[content_start:next_section]
            if next_section != -1
            else assembled_context[content_start:]
        ).strip()
        if not body:
            issues.append(
                f"Plan step '{tool}' returned findings but '{header}' section "
                f"is empty in assembled context"
            )
    return issues


def classify_candidate_findings(
    sql: str,
    *,
    dialect: str = "mysql",
    available_tables: list[str] | None = None,
    column_context: dict[str, list[str]] | None = None,
    mandatory_filters: list[dict[str, Any]] | None = None,
    approved_join_paths: list[dict[str, Any]] | None = None,
    join_planning_failed: bool = False,
    grounded_tables: list[str] | None = None,
    intent_classification: dict[str, Any] | None = None,
    assembled_context: str = "",
    dynamic_plan: list | None = None,
) -> CandidateValidationResult:
    """Partition deterministic SQL checks into hard vs advisory findings."""
    hard: list[str] = []
    advisory: list[str] = []

    sql = (sql or "").strip()
    if not sql:
        return CandidateValidationResult(hard_findings=["empty SQL"])

    available_tables = available_tables or []
    column_context = column_context or {}
    mandatory_filters = mandatory_filters or []
    approved_join_paths = approved_join_paths or []
    grounded_tables = grounded_tables or []
    intent_classification = intent_classification or {}

    guard = validate_sql_query(sql, available_tables, dialect=dialect)
    if not guard.get("valid", False):
        err = guard.get("error", "SQL failed guardrail validation")
        suggestion = guard.get("suggestion", "")
        hard.append(f"{err}{(' — ' + suggestion) if suggestion else ''}")
        return CandidateValidationResult(hard_findings=hard)

    if is_clarification_stub(sql):
        hard.append(
            "candidate is a clarification stub — no FROM clause or no real table.column references"
        )
        return CandidateValidationResult(hard_findings=hard)

    if column_context:
        col_errors = validate_sql_columns(sql, column_context, dialect=dialect)
        if col_errors:
            hard.append(f"References unknown column(s): {', '.join(col_errors)}")

    sql_norm = _normalize_for_match(sql)
    hard.extend(validate_mandatory_filters(sql, mandatory_filters, dialect=dialect))

    if join_planning_failed or _JOIN_PATTERN.search(sql):
        hard.extend(
            validate_sql_joins(
                sql,
                approved_join_paths,
                dialect=dialect,
                grounded_tables=grounded_tables,
            )
        )

    if grounded_tables:
        if not any(_normalize_for_match(t) in sql_norm for t in grounded_tables):
            hard.append(
                f"None of the grounded tables {grounded_tables} appear in the SQL. "
                f"The query must query at least one of them."
            )

    if intent_classification.get("is_aggregation") and not _AGG_FUNC_PATTERN.search(sql):
        advisory.append(
            "Intent is aggregation (is_aggregation=True) but SQL contains no aggregate function "
            "(SUM/AVG/COUNT/MIN/MAX)."
        )

    if intent_classification.get("is_join_heavy") and not _JOIN_PATTERN.search(sql):
        advisory.append(
            "Intent is join-heavy (is_join_heavy=True) but SQL contains no JOIN clause."
        )

    if assembled_context and dynamic_plan:
        advisory.extend(_check_context_vs_plan(assembled_context, dynamic_plan))

    return CandidateValidationResult(hard_findings=hard, advisory_findings=advisory)


def column_context_from_assembled(assembled: Any) -> dict[str, list[str]]:
    """Build column_context dict from feedback-path assembled_context payload."""
    if not isinstance(assembled, dict):
        return {}
    col_context_raw = (assembled.get("p2_grounded") or {}).get("columns") or {}
    if not col_context_raw:
        return {}
    return {
        table: [col.get("name") if isinstance(col, dict) else str(col) for col in cols]
        for table, cols in col_context_raw.items()
    }
