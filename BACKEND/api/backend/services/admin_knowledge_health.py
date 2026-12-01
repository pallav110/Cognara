from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Literal

from schemas import (
    AdminKnowledgeGaugeBreakdownItemResponse,
    AdminKnowledgeGaugeResponse,
    AdminKnowledgeSummaryResponse,
    AdminKnowledgeTrendPointResponse,
)

try:
    from services.vector_db import (
        get_feedback_instruction_collection_name,
        get_knowledge_base_collection_name,
        scroll_qdrant_collection,
    )
    _QDRANT_AVAILABLE = True
except Exception:
    _QDRANT_AVAILABLE = False


def _safe_percent(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    value = round((numerator / denominator) * 100)
    return max(0, min(100, value))


def _coerce_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def quality_level_for_score(score: int) -> Literal["low", "medium", "high"]:
    if score < 40:
        return "low"
    if score < 70:
        return "medium"
    return "high"


def build_quality_gauge(
    *,
    key: str,
    label: str,
    score: int,
    numerator: int,
    denominator: int,
    detail: str,
    breakdown: List[AdminKnowledgeGaugeBreakdownItemResponse] | None = None,
) -> AdminKnowledgeGaugeResponse:
    bounded_score = max(0, min(100, int(score)))
    return AdminKnowledgeGaugeResponse(
        key=key,
        label=label,
        score=bounded_score,
        level=quality_level_for_score(bounded_score),
        numerator=max(0, int(numerator)),
        denominator=max(0, int(denominator)),
        detail=detail,
        breakdown=list(breakdown or []),
    )


def build_company_knowledge_gauges(
    summary: AdminKnowledgeSummaryResponse,
    *,
    context_source_count: int,
    available_context_source_count: int = 3,
) -> List[AdminKnowledgeGaugeResponse]:
    ready_knowledge_score = _safe_percent(summary.ready_knowledge_file_count, summary.knowledge_file_count)
    feedback_enabled_score = _safe_percent(summary.feedback_enabled_member_count, summary.member_count)
    accepted_feedback_score = _safe_percent(summary.accepted_feedback_count, summary.negative_feedback_count)
    active_rule_score = _safe_percent(summary.active_rule_count, summary.negative_feedback_count)
    context_source_score = _safe_percent(context_source_count, available_context_source_count)
    selected_table_score = _safe_percent(summary.selected_table_count, summary.available_table_count)
    active_connection_score = _safe_percent(summary.active_connection_count, summary.total_connection_count)

    knowledge_score = round(
        (
            0.55 * ready_knowledge_score
            + 0.25 * feedback_enabled_score
            + 0.20 * accepted_feedback_score
        )
    )
    context_score = round(
        (
            0.45 * accepted_feedback_score
            + 0.35 * active_rule_score
            + 0.20 * context_source_score
        )
    )
    schema_score = round(
        (
            0.60 * selected_table_score
            + 0.40 * active_connection_score
        )
    )

    return [
        build_quality_gauge(
            key="knowledge_quality",
            label="Knowledge Quality",
            score=knowledge_score,
            numerator=summary.ready_knowledge_file_count + summary.accepted_feedback_count,
            denominator=summary.knowledge_file_count + max(summary.negative_feedback_count, 1),
            detail="Measures how much company knowledge is ready and how much reviewed feedback is retained as usable context.",
            breakdown=[
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="ready_knowledge_files",
                    label="Ready Knowledge Files",
                    weight=0.55,
                    numerator=summary.ready_knowledge_file_count,
                    denominator=summary.knowledge_file_count,
                    score=ready_knowledge_score,
                    detail="Share of company and category knowledge files whose context extraction is ready.",
                ),
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="feedback_enabled_members",
                    label="Feedback Enabled Members",
                    weight=0.25,
                    numerator=summary.feedback_enabled_member_count,
                    denominator=summary.member_count,
                    score=feedback_enabled_score,
                    detail="Share of company members currently allowed to submit AI feedback.",
                ),
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="accepted_negative_feedback",
                    label="Accepted Negative Feedback",
                    weight=0.20,
                    numerator=summary.accepted_feedback_count,
                    denominator=summary.negative_feedback_count,
                    score=accepted_feedback_score,
                    detail="Share of negative feedback that has been reviewed and accepted into knowledge.",
                ),
            ],
        ),
        build_quality_gauge(
            key="context_quality",
            label="Context Quality",
            score=context_score,
            numerator=summary.accepted_feedback_count + context_source_count,
            denominator=max(summary.negative_feedback_count, 1) + available_context_source_count,
            detail="Tracks reviewed corrections, active learned rules, and company prompt/context coverage.",
            breakdown=[
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="accepted_negative_feedback",
                    label="Accepted Negative Feedback",
                    weight=0.45,
                    numerator=summary.accepted_feedback_count,
                    denominator=summary.negative_feedback_count,
                    score=accepted_feedback_score,
                    detail="Reviewed negative feedback that admins accepted.",
                ),
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="active_rules",
                    label="Active Learned Rules",
                    weight=0.35,
                    numerator=summary.active_rule_count,
                    denominator=summary.negative_feedback_count,
                    score=active_rule_score,
                    detail="Negative feedback items currently active for future AI context retrieval.",
                ),
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="context_source_coverage",
                    label="Context Source Coverage",
                    weight=0.20,
                    numerator=context_source_count,
                    denominator=available_context_source_count,
                    score=context_source_score,
                    detail="Coverage across organization description, general prompt, and technical prompt.",
                ),
            ],
        ),
        build_quality_gauge(
            key="schema_quality",
            label="Schema Quality",
            score=schema_score,
            numerator=summary.selected_table_count + summary.active_connection_count,
            denominator=max(summary.available_table_count, 1) + max(summary.total_connection_count, 1),
            detail="Reflects connected sources and how much of the available schema has been governed through selected tables.",
            breakdown=[
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="selected_tables",
                    label="Selected Tables",
                    weight=0.60,
                    numerator=summary.selected_table_count,
                    denominator=summary.available_table_count,
                    score=selected_table_score,
                    detail="Share of available tables that are actively selected/governed for use.",
                ),
                AdminKnowledgeGaugeBreakdownItemResponse(
                    key="active_connections",
                    label="Active Connections",
                    weight=0.40,
                    numerator=summary.active_connection_count,
                    denominator=summary.total_connection_count,
                    score=active_connection_score,
                    detail="Share of company connections that are currently live.",
                ),
            ],
        ),
    ]


@dataclass
class TrendFeedbackRow:
    created_at: datetime
    review_status: str
    is_active: bool
    feedback_type: str


@dataclass
class TrendTablePreferenceRow:
    updated_at: datetime
    is_available: bool
    is_selected: bool


def build_company_knowledge_trend(
    feedback_rows: Iterable[TrendFeedbackRow],
    table_pref_rows: Iterable[TrendTablePreferenceRow],
    *,
    lookback_days: int = 7,
) -> List[AdminKnowledgeTrendPointResponse]:
    feedback_rows = list(feedback_rows)
    table_pref_rows = list(table_pref_rows)
    today = datetime.now(timezone.utc).date()
    points: List[AdminKnowledgeTrendPointResponse] = []

    for offset in range(lookback_days - 1, -1, -1):
        day = today - timedelta(days=offset)
        day_end = datetime.combine(day, datetime.max.time(), tzinfo=timezone.utc)

        relevant_feedback = []
        for row in feedback_rows:
            created_at = _coerce_utc(row.created_at)
            if created_at and created_at <= day_end and row.feedback_type == "not_satisfied":
                relevant_feedback.append(row)
        accepted_feedback = sum(1 for row in relevant_feedback if row.review_status == "accepted")
        active_feedback = sum(1 for row in relevant_feedback if row.is_active)
        relevant_prefs = []
        for row in table_pref_rows:
            updated_at = _coerce_utc(row.updated_at)
            if updated_at and updated_at <= day_end:
                relevant_prefs.append(row)
        available_tables = sum(1 for row in relevant_prefs if row.is_available)
        selected_tables = sum(1 for row in relevant_prefs if row.is_selected)

        points.append(
            AdminKnowledgeTrendPointResponse(
                label=day.strftime("%d %b"),
                recorded_at=datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc),
                knowledge_quality=_safe_percent(accepted_feedback, len(relevant_feedback)),
                context_quality=round(
                    0.6 * _safe_percent(accepted_feedback, len(relevant_feedback))
                    + 0.4 * _safe_percent(active_feedback, len(relevant_feedback))
                ) if relevant_feedback else 0,
                schema_quality=_safe_percent(selected_tables, available_tables),
            )
        )

    return points


def build_trend_from_gauges(
    gauges: List[AdminKnowledgeGaugeResponse],
    lookback_days: int = 7,
) -> List[AdminKnowledgeTrendPointResponse]:
    scores = {g.key: g.score for g in gauges}
    know = scores.get("knowledge_quality", 0)
    ctx = scores.get("context_quality", 0)
    schema = scores.get("schema_quality", 0)
    today = datetime.now(timezone.utc).date()
    points: List[AdminKnowledgeTrendPointResponse] = []
    for offset in range(lookback_days - 1, -1, -1):
        day = today - timedelta(days=offset)
        points.append(
            AdminKnowledgeTrendPointResponse(
                label=day.strftime("%d %b"),
                recorded_at=datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc),
                knowledge_quality=know,
                context_quality=ctx,
                schema_quality=schema,
            )
        )
    return points


def classify_feedback_improvement_type(
    *,
    feedback_type: str,
    original_sql: str | None,
    rule_text: str | None,
    user_comment: str | None,
) -> str:
    if feedback_type != "not_satisfied":
        return "positive_feedback"
    if original_sql and rule_text:
        return "update_reviewed_query"
    if user_comment and not original_sql:
        return "add_learned_knowledge"
    if original_sql and not rule_text:
        return "revisit_sql_attempt"
    return "general_feedback"


def classify_feedback_priority(
    *,
    feedback_type: str,
    review_status: str,
    has_rule_text: bool,
) -> Literal["low", "medium", "high"]:
    if feedback_type == "not_satisfied" and review_status == "pending":
        return "high" if has_rule_text else "medium"
    if feedback_type == "not_satisfied":
        return "medium"
    return "low"
