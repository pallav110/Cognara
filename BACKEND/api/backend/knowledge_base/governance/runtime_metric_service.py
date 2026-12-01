"""Governed promotion of metric definitions learned from runtime clarification."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.publication_service import enqueue_vector_outbox_for_promoted_rows
from knowledge_base.governance.utils import safe_json_dumps, utcnow
from models import KBKnowledgeEntity, KBKnowledgeRule, LearningIntent


_ALLOWED_AGGREGATIONS = frozenset({"COUNT", "COUNT_DISTINCT"})


class RuntimeMetricProposalError(ValueError):
    pass


@dataclass
class RuntimeMetricPromotionResult:
    record_key: str
    version: int
    outbox_count: int


def parse_metric_proposal(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        proposal = dict(value)
    elif isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise RuntimeMetricProposalError("Metric proposal is not valid JSON") from exc
        if not isinstance(parsed, Mapping):
            raise RuntimeMetricProposalError("Metric proposal must be a JSON object")
        proposal = dict(parsed)
    else:
        raise RuntimeMetricProposalError("Metric proposal is missing")

    metric_name = str(proposal.get("metric_name") or "").strip()
    table = str(proposal.get("table") or "").strip()
    column = str(proposal.get("column") or "").strip()
    aggregation = str(proposal.get("aggregation") or "").strip().upper()
    if not all((metric_name, table, column)):
        raise RuntimeMetricProposalError("Metric name, table and column are required")
    if aggregation not in _ALLOWED_AGGREGATIONS:
        raise RuntimeMetricProposalError(
            f"Unsupported runtime metric aggregation '{aggregation}'"
        )
    formula = (
        f"COUNT(DISTINCT {column})"
        if aggregation == "COUNT_DISTINCT"
        else f"COUNT({column})"
    )
    return {
        **proposal,
        "metric_name": metric_name,
        "table": table,
        "column": column,
        "aggregation": aggregation,
        "formula": formula,
        "null_handling": str(proposal.get("null_handling") or "IGNORE").upper(),
        "bound": True,
    }


async def promote_metric_learning_intent(
    db: AsyncSession,
    *,
    learning_intent: LearningIntent,
    actor_id: int,
) -> RuntimeMetricPromotionResult:
    proposal = parse_metric_proposal(learning_intent.proposal_json)
    company_code = str(learning_intent.company_id or "").strip()
    connection_id = int(learning_intent.connection_id)
    metric_name = proposal["metric_name"]
    table = proposal["table"]
    column = proposal["column"]

    catalog_match = (
        await db.execute(
            select(KBKnowledgeEntity.id).where(
                KBKnowledgeEntity.company_code == company_code,
                KBKnowledgeEntity.connection_id == connection_id,
                KBKnowledgeEntity.entity_type == "column",
                func.lower(KBKnowledgeEntity.table_name) == table.lower(),
                func.lower(KBKnowledgeEntity.column_name) == column.lower(),
                KBKnowledgeEntity.is_current == 1,
                KBKnowledgeEntity.approval_status == ApprovalStatus.APPROVED.value,
                KBKnowledgeEntity.governance_state == GovernanceState.APPROVED.value,
            ).limit(1)
        )
    ).scalar_one_or_none()
    if catalog_match is None:
        raise RuntimeMetricProposalError(
            f"Metric target {table}.{column} is not present in the current approved catalog"
        )

    current_rows = (
        await db.execute(
            select(KBKnowledgeRule).where(
                KBKnowledgeRule.company_code == company_code,
                KBKnowledgeRule.connection_id == connection_id,
                KBKnowledgeRule.rule_type == "metric",
                func.lower(KBKnowledgeRule.rule_name) == metric_name.lower(),
                KBKnowledgeRule.is_current == 1,
            ).with_for_update()
        )
    ).scalars().all()
    runtime_run_id = f"runtime_metric_{learning_intent.id}"
    existing_applied = next(
        (
            row for row in current_rows
            if row.run_id == runtime_run_id
            and str(row.target_table or "").lower() == table.lower()
            and str(row.target_column or "").lower() == column.lower()
            and str(row.aggregation or "").upper() == proposal["aggregation"]
        ),
        None,
    )
    if existing_applied is not None:
        learning_intent.applied_record_key = existing_applied.record_key
        return RuntimeMetricPromotionResult(
            record_key=str(existing_applied.record_key),
            version=int(existing_applied.version or 1),
            outbox_count=0,
        )
    max_version = int((
        await db.execute(
            select(func.max(KBKnowledgeRule.version)).where(
                KBKnowledgeRule.company_code == company_code,
                KBKnowledgeRule.connection_id == connection_id,
                KBKnowledgeRule.rule_type == "metric",
                func.lower(KBKnowledgeRule.rule_name) == metric_name.lower(),
            )
        )
    ).scalar() or 0)
    version = max_version + 1
    now = utcnow()
    for row in current_rows:
        row.is_current = 0
        row.approval_status = ApprovalStatus.STALE.value
        row.governance_state = GovernanceState.STALE.value
        row.updated_at = now

    record_key = f"rule:metric:{_slug(metric_name)}"
    evidence = {
        "source": "runtime_metric_clarification",
        "learning_intent_id": learning_intent.id,
        "session_id": learning_intent.session_id,
        "user_id": learning_intent.user_id,
        "original_query": learning_intent.original_query,
        "clarification_question": proposal.get("clarification_question"),
        "clarification_answer": proposal.get("clarification_answer"),
    }
    rule = KBKnowledgeRule(
        company_code=company_code,
        connection_id=connection_id,
        run_id=runtime_run_id,
        record_key=record_key,
        rule_type="metric",
        rule_name=metric_name,
        description=learning_intent.extracted_rule,
        target_table=table,
        target_column=column,
        formula_sql=proposal["formula"],
        aggregation=proposal["aggregation"],
        null_handling=proposal["null_handling"],
        business_context=(
            "Confirmed by a user during query clarification and approved through the learning review queue."
        ),
        is_recommended=1,
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=version,
        approved_by=actor_id,
        approved_at=now,
        evidence_json=safe_json_dumps(evidence),
        validation_json=safe_json_dumps({
            "status": "valid",
            "validation_source": "approved_catalog_column",
            "table": table,
            "column": column,
        }),
        created_at=now,
        updated_at=now,
    )
    db.add(rule)
    await db.flush()
    outbox_count = await enqueue_vector_outbox_for_promoted_rows(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=runtime_run_id,
        promoted_rows=[rule],
        stale_rows=list(current_rows),
    )
    learning_intent.applied_record_key = record_key
    return RuntimeMetricPromotionResult(
        record_key=record_key,
        version=version,
        outbox_count=outbox_count,
    )


async def remove_metric_learning_intent(
    db: AsyncSession,
    *,
    learning_intent: LearningIntent,
) -> int:
    record_key = str(learning_intent.applied_record_key or "").strip()
    if not record_key:
        raise RuntimeMetricProposalError("Approved metric has no applied record key")
    current_rows = (
        await db.execute(
            select(KBKnowledgeRule).where(
                KBKnowledgeRule.company_code == learning_intent.company_id,
                KBKnowledgeRule.connection_id == learning_intent.connection_id,
                KBKnowledgeRule.record_key == record_key,
                KBKnowledgeRule.run_id == f"runtime_metric_{learning_intent.id}",
                KBKnowledgeRule.is_current == 1,
            ).with_for_update()
        )
    ).scalars().all()
    if not current_rows:
        return 0
    now = utcnow()
    for row in current_rows:
        row.is_current = 0
        row.approval_status = ApprovalStatus.STALE.value
        row.governance_state = GovernanceState.STALE.value
        row.updated_at = now
    return await enqueue_vector_outbox_for_promoted_rows(
        db,
        company_code=learning_intent.company_id,
        connection_id=learning_intent.connection_id,
        run_id=f"runtime_metric_remove_{learning_intent.id}",
        promoted_rows=[],
        stale_rows=list(current_rows),
    )


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return slug[:220] or "learned_metric"


__all__ = [
    "RuntimeMetricProposalError",
    "RuntimeMetricPromotionResult",
    "parse_metric_proposal",
    "promote_metric_learning_intent",
    "remove_metric_learning_intent",
]
