"""Luna SQL-generation prompts for the Jev fallback pipeline.

Adapted from nlsql.prompts_v2.SQL_GEN_SYSTEM_PROMPT for the narrower
grounded-schema-slice context (Jev already chose tables and joins).
"""

from __future__ import annotations

import json
import re
from typing import Any

from nlsql.clarification_defaults import DEFAULT_RANKING_LIMIT, query_has_explicit_top_n

_EXPLICIT_TOP_N_RE = re.compile(
    r"\b(?:top|first|bottom|last)\s+(\d+)\b",
    re.IGNORECASE,
)
_RANKING_QUERY_RE = re.compile(
    r"\b(?:top|highest|lowest|most|least|best|worst|largest|smallest)\b",
    re.IGNORECASE,
)
_AGGREGATE_THRESHOLD_RE = re.compile(
    r"\b(?:more|greater|over|above|at\s+least|exceed(?:s|ed)?|less|fewer|under|below)\s+than\s+([\d,]+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_TEMPORAL_BREAKDOWN_RE = re.compile(
    r"\b(?:over time|across time|across periods?|per month|per quarter|per year|"
    r"month over month|year over year|time period|trend(?:ing)?|growth over time)\b",
    re.IGNORECASE,
)
_TIME_DIMENSION_RE = re.compile(
    r"\b(?:time|period|month|quarter|year|week|date)\b",
    re.IGNORECASE,
)
_EMPTY_TIME_RANGE = frozenset(
    {"", "overall", "all time", "all-time", "none", "any", "n/a", "not specified"}
)

JEV_SQL_GEN_SYSTEM_PROMPT = """You are an expert {dialect} SQL generator.

CRITICAL RULES:
1. Output ONLY raw SQL — no markdown fences, no commentary, no explanation.
2. Use ONLY tables and columns from the GROUNDED SCHEMA SLICE below. Never FROM/JOIN a table outside the slice.
3. JOIN PREDICATES: Use only the column pairings listed in the slice. When you alias a table, use that alias for every reference to that table in the same query scope (FROM/JOIN ON/WHERE/HAVING/GROUP BY) — never mix full table names with aliases.
3a. JOIN ORDER: A table alias may be referenced in a JOIN ... ON clause only after that table has appeared in FROM or an earlier JOIN. Order joins so each ON clause references only tables already introduced; join the table that connects two others before the tables that depend on it.
4. Apply a soft-delete filter only for tables whose slice lists a column containing "delet".
5. LIMIT:
   - When the user or SQL REQUIREMENTS request top/first/bottom N, use LIMIT N (not 1000).
   - Ranking without explicit N: use LIMIT {default_ranking_limit}.
   - Otherwise include LIMIT 1000.
   - Apply LIMIT only after GROUP BY, aggregation, and HAVING.
6. RANKING AND ENTITY GRAIN: For top/bottom/highest/lowest questions, aggregate at the stable business-entity grain before ORDER BY and LIMIT. When joins can multiply fact rows, aggregate with SUM on the measure column (or COUNT(DISTINCT key) when counting entities). ORDER BY the requested metric DESC/ASC, then apply LIMIT.
7. AGGREGATE THRESHOLDS: When the user filters on cumulative totals (e.g. "spent more than 1000", "revenue exceeds 5000"), apply HAVING on the aggregated metric after GROUP BY — not WHERE on individual fact rows.
8. IDENTIFIER CASING (PostgreSQL): when the dialect is PostgreSQL/Postgres, wrap camelCase identifiers in double quotes exactly as written in the slice.
9. Do not invent display-name columns. If only an entity ID exists, return it with a clear alias.
10. Return only the SQL statement.
11. INTENT DIMENSIONS: When STRUCTURED INTENT lists dimensions, every dimension must appear in GROUP BY (or in an inner CTE grouped at that grain before the final SELECT).
12. TEMPORAL BREAKDOWN: Only when STRUCTURED INTENT lists a time dimension or a concrete time_range, bucket by a time-typed column from the schema slice (year, month, or quarter), compute the metric per entity per bucket, then aggregate across buckets when ranking consistency over time. Otherwise aggregate directly at the entity grain — do not invent calendar GROUP BY from vague words like "consistent" in the raw question.
13. AVERAGE METRICS: For averages (e.g. average order value), compute at the correct fact grain first, then aggregate to the entity dimension. Never average already-averaged per-period subtotals unless a time dimension is explicitly required.
14. JOIN GRAIN: Aggregate facts at the table grain where the metric lives. Use only declared join predicates from the slice. When joins can multiply rows, use COUNT(DISTINCT <entity key>) or pre-aggregate in a CTE before joining wider tables.
15. THRESHOLDS: Apply HAVING filters only when the user or STRUCTURED INTENT specifies a numeric threshold. Do not invent > 0 or other placeholder thresholds.
"""


def _extract_top_n_limit(query: str, structured_intent: dict[str, Any] | None) -> int | None:
    match = _EXPLICIT_TOP_N_RE.search(query or "")
    if match:
        return int(match.group(1))
    intent = structured_intent or {}
    if intent.get("output_preference") == "ranking" and _RANKING_QUERY_RE.search(query or ""):
        return DEFAULT_RANKING_LIMIT
    return None


def _intent_dimensions(structured_intent: dict[str, Any] | None) -> list[str]:
    intent = structured_intent or {}
    out: list[str] = []
    for raw in intent.get("dimensions") or []:
        label = str(raw or "").strip()
        if label and label not in out:
            out.append(label)
    return out


def _intent_has_time_dimension(structured_intent: dict[str, Any] | None) -> bool:
    for dim in _intent_dimensions(structured_intent):
        if _TIME_DIMENSION_RE.search(dim):
            return True
    return False


def _intent_has_meaningful_time_range(structured_intent: dict[str, Any] | None) -> bool:
    intent = structured_intent or {}
    time_range = str(intent.get("time_range") or "").strip()
    if not time_range or time_range.lower() in _EMPTY_TIME_RANGE:
        return False
    return bool(_TEMPORAL_BREAKDOWN_RE.search(time_range) or _TIME_DIMENSION_RE.search(time_range))


def _intent_needs_temporal_breakdown(
    query: str,
    structured_intent: dict[str, Any] | None,
) -> bool:
    """True only when clarified intent requires calendar time buckets.

    STRUCTURED INTENT is authoritative after clarification. Raw query wording
    such as "consistently" without a time dimension must not force temporal SQL.
    """
    intent = structured_intent or {}
    if _intent_has_time_dimension(intent):
        return True
    if _intent_has_meaningful_time_range(intent):
        return True
    for key in ("intent_summary", "metric", "user_goal"):
        blob = str(intent.get(key) or "").strip()
        if blob and _TEMPORAL_BREAKDOWN_RE.search(blob):
            return True
    return False


def _has_explicit_numeric_threshold(
    query: str,
    structured_intent: dict[str, Any] | None,
) -> bool:
    if _AGGREGATE_THRESHOLD_RE.search(query or ""):
        return True
    intent = structured_intent or {}
    for raw in intent.get("filters") or []:
        if re.search(r"\d", str(raw or "")):
            return True
    comparison = str(intent.get("comparison_intent") or "")
    return bool(_AGGREGATE_THRESHOLD_RE.search(comparison))


def _aggregate_threshold_hint(query: str, structured_intent: dict[str, Any] | None) -> str:
    if not _has_explicit_numeric_threshold(query, structured_intent):
        return ""
    match = _AGGREGATE_THRESHOLD_RE.search(query or "")
    if match:
        return f"threshold comparison involving {match.group(1)}"
    intent = structured_intent or {}
    for raw in intent.get("filters") or []:
        text = str(raw or "").strip()
        if text and re.search(r"\d", text):
            return text
    comparison = str(intent.get("comparison_intent") or "").strip()
    if comparison and _AGGREGATE_THRESHOLD_RE.search(comparison):
        return comparison
    return ""


def _direct_entity_aggregation_hint(structured_intent: dict[str, Any] | None) -> str:
    intent = structured_intent or {}
    dimensions = _intent_dimensions(intent)
    if not dimensions or _intent_needs_temporal_breakdown("", intent):
        return ""
    entity_dims = [dim for dim in dimensions if not _TIME_DIMENSION_RE.search(dim)]
    if not entity_dims:
        return ""
    return (
        "- Direct aggregation: compute the metric at "
        f"{', '.join(entity_dims)} grain only; do NOT bucket by calendar time "
        "or average per-period sub-aggregates unless a time dimension is listed."
    )


def build_sql_requirements_block(
    query: str,
    structured_intent: dict[str, Any] | None,
) -> str:
    """Deterministic SQL constraints derived from the user query and intent."""
    lines: list[str] = []
    top_n = _extract_top_n_limit(query, structured_intent)
    if top_n is not None:
        lines.append(
            f"- Row limit: apply LIMIT {top_n} after ORDER BY "
            f"(user asked for a top/bottom {top_n} ranking)."
        )
    elif _RANKING_QUERY_RE.search(query or ""):
        lines.append(
            f"- Row limit: apply LIMIT {DEFAULT_RANKING_LIMIT} after ORDER BY "
            f"(ranking question without an explicit N)."
        )
    else:
        lines.append("- Row limit: include LIMIT 1000 unless SQL REQUIREMENTS specify another N.")

    threshold_hint = _aggregate_threshold_hint(query, structured_intent)
    if threshold_hint:
        lines.append(
            "- Aggregate filter: "
            f"{threshold_hint}. Use HAVING on the grouped total/metric, not WHERE on raw rows."
        )

    intent = structured_intent or {}
    metric = str(intent.get("metric") or "").strip()
    if metric:
        lines.append(f"- Primary metric: {metric}.")
    time_range = str(intent.get("time_range") or "").strip()
    if time_range and time_range.lower() not in {"", "overall", "all time", "all-time"}:
        lines.append(f"- Time range: {time_range}.")

    dimensions = _intent_dimensions(intent)
    if dimensions:
        lines.append(
            "- Dimensions: "
            f"{', '.join(dimensions)}. Each must appear in GROUP BY or in a CTE grouped at that grain."
        )

    direct_hint = _direct_entity_aggregation_hint(intent)
    if direct_hint:
        lines.append(direct_hint)
        metric = str(intent.get("metric") or "").lower()
        if "average" in metric or "avg" in metric or "mean" in metric:
            lines.append(
                "- Average metric: compute per-fact values first, then AVG/SUM at the entity "
                "grain; never average already-averaged per-period values."
            )

    if _intent_needs_temporal_breakdown(query, intent):
        lines.append(
            "- Temporal breakdown: bucket by a time-typed column from the schema slice "
            "(year/month/quarter), compute the metric per entity per bucket, then roll up "
            "across buckets when ranking consistency over time."
        )
        lines.append(
            "- Consistency over time: require multiple time buckets when ranking "
            "(e.g. HAVING COUNT(DISTINCT period) >= 2) unless the user asked for a single period."
        )

    if not lines:
        return ""
    return "SQL REQUIREMENTS (must satisfy all):\n" + "\n".join(lines) + "\n\n"


def enrich_validation_feedback(
    errors: list[str],
    *,
    structured_intent: dict[str, Any] | None = None,
    query: str = "",
) -> str:
    """Turn validator errors into structured repair hints for phase-4 regen."""
    cleaned = [str(error).strip() for error in errors if str(error).strip()]
    if not cleaned:
        return ""

    blob = " ".join(cleaned).lower()
    hints: list[str] = []
    intent = structured_intent or {}
    dimensions = _intent_dimensions(intent)

    if any("alias_out_of_scope" in error.lower() for error in cleaned):
        hints.append(
            "Use the same table aliases in JOIN ON clauses as in FROM/JOIN — after "
            "`FROM table AS alias`, never reference the full table name in that scope."
        )

    if any(
        token in blob
        for token in ("before the", "not yet introduced", "referenced before", "introduced")
    ) and "join" in blob:
        hints.append(
            "Reorder JOINs so every ON clause references only tables already introduced in "
            "FROM or an earlier JOIN (e.g. join the connecting table before tables that "
            "depend on it)."
        )

    if dimensions and any(
        token in blob
        for token in ("dimension", "group by", "time period", "time-period", "consistency")
    ):
        hints.append(
            "Include every intent dimension in GROUP BY (or a CTE at that grain): "
            f"{', '.join(dimensions)}."
        )

    if _intent_needs_temporal_breakdown(query, intent) and any(
        token in blob
        for token in ("time", "period", "consistency", "across", "temporal")
    ):
        hints.append(
            "Add an explicit time bucket from a time-typed column in the schema slice; "
            "compute the metric per entity per bucket before ranking."
        )
    elif any(
        token in blob
        for token in (
            "unnecessarily groups",
            "average of averages",
            "averaging yearly",
            "per-period",
            "order year",
            "calendar time",
        )
    ):
        hints.append(
            "Remove calendar time buckets; aggregate directly at the intent entity grain. "
            "Do not average already-averaged per-period subtotals."
        )

    if any(token in blob for token in ("invented threshold", "unnecessary", "having condition")):
        hints.append(
            "Remove invented HAVING thresholds unless STRUCTURED INTENT specifies a numeric cutoff."
        )

    if any(token in blob for token in ("grain", "multiply", "duplicated", "multiple sellers", "attribution")):
        hints.append(
            "Pre-aggregate at the fact-table grain or use COUNT(DISTINCT <key>) so joins do not "
            "inflate numerators or denominators."
        )

    if any(token in blob for token in ("denominator", "unrated", "null", "review_score")):
        hints.append(
            "Define the denominator with the same filters as the metric (e.g. only rows with "
            "non-null review_score when measuring rated orders)."
        )

    if "grounding" in blob and ("does not list" in blob or "does not confirm" in blob):
        hints.append("Use only columns present in the GROUNDED SCHEMA SLICE.")

    lines = [f"- {error}" for error in cleaned]
    if hints:
        lines.append("")
        lines.append("REPAIR HINTS (apply all that apply):")
        lines.extend(f"- {hint}" for hint in hints)
    return "\n".join(lines)


def _intent_block(structured_intent: dict[str, Any] | None) -> str:
    intent = structured_intent or {}
    if not intent:
        return ""
    return (
        "STRUCTURED INTENT (authoritative business reading):\n"
        f"{json.dumps(intent, indent=2, default=str)}\n\n"
    )


def build_phase4_user_prompt(
    *,
    query: str,
    expanded_sentence: str,
    schema_slice: str,
    dialect: str,
    structured_intent: dict[str, Any] | None = None,
) -> str:
    return (
        f"Database dialect: {dialect}\n\n"
        f"User question: {query.strip()}\n"
        f"Expanded requirement: {expanded_sentence.strip()}\n\n"
        f"{_intent_block(structured_intent)}"
        f"{build_sql_requirements_block(query, structured_intent)}"
        f"GROUNDED SCHEMA SLICE (use ONLY these tables, columns, and join predicates):\n"
        f"{schema_slice}\n\n"
        f"Generate SQL for the user question."
    )


def build_phase4_regen_user_prompt(
    *,
    query: str,
    expanded_sentence: str,
    schema_slice: str,
    dialect: str,
    errors: str,
    structured_intent: dict[str, Any] | None = None,
) -> str:
    base = build_phase4_user_prompt(
        query=query,
        expanded_sentence=expanded_sentence,
        schema_slice=schema_slice,
        dialect=dialect,
        structured_intent=structured_intent,
    )
    return (
        f"{base}\n\n"
        f"FIX THESE ERRORS FROM THE PREVIOUS ATTEMPT:\n"
        f"{errors.strip()}\n\n"
        f"Regenerate the SQL so it satisfies the user question and fixes every error above."
    )


def format_system_prompt(dialect: str) -> str:
    return JEV_SQL_GEN_SYSTEM_PROMPT.format(
        dialect=dialect,
        default_ranking_limit=DEFAULT_RANKING_LIMIT,
    )
