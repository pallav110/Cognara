"""
Governed Answer Service for the KB Pipeline.

Processes Gate 1 clarification answer submissions in a single atomic database transaction.
Locks run and pending batch, validates input contracts, patches staged relationships,
writes user_answer claims, marks queue rows answered, and transitions run to segment_b1_running.

Gate 2 (Segment B2): submit_gate2_answers dispatches to domain-specific PATCHERS for
semantic clarification answers. Each patcher parses structured_value into a typed domain
model (MetricFormulaInput, KpiBindingInput, etc.), re-runs expression validation for
metric formulas, and patches only whitelisted fields on the linked KBKnowledgeRule row.
"""

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models import KBHitlQueue, KBKnowledgeRelationship, KBKnowledgeRule
from knowledge_base.governance.constants import (
    ApprovalStatus,
    ClaimSourceKind,
    Gate,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.governance.run_service import lock_scoped_run, transition_locked
from knowledge_base.governance.claim_service import bulk_upsert_claims, upsert_claim
from knowledge_base.governance.relationship_validator import validate_relationship_candidate
from knowledge_base.governance.relationship_flags import (
    is_non_overridable,
    merge_flags_into_validation_payload,
)
from knowledge_base.governance.answer_normalizer import (
    coerce_synonyms_from_misplaced_input,
    graceful_metric_validation_error,
    metric_missing_field_from_finding,
    normalize_user_answer_if_needed,
)
from knowledge_base.governance.expression_validator import validate_metric_expression
from knowledge_base.governance.metric_contract import validate_metric_contract
from knowledge_base.governance.rule_validation import (
    ACCEPTED_RULE_VALIDATION_STATUS,
    UNVALIDATED_RULE_VALIDATION_STATUS,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.utils import generate_claim_id, safe_json_dumps, safe_json_loads, utcnow
from knowledge_base.hitl.queue_service import lock_pending_batch
from knowledge_base.hitl.schemas import (
    ClarificationAnswer,
    ClarificationAnswerBatch,
    ClarificationQuestion,
    MetricFormulaInput,
    GlossaryDefinitionInput,
    BusinessRuleInput,
    KpiBindingInput,
    RoleMappingInput,
    FlowStateInput,
    MandatoryFilterInput,
    DerivedLogicInput,
    RelationshipSemanticInput,
)

logger = logging.getLogger(__name__)


class Gate1AnswerResult(BaseModel):
    run_id: str
    status: str = "success"
    answered_count: int
    next_state: str = WorkflowState.SEGMENT_B1_RUNNING.value


class BatchValidationError(Exception):
    """Raised when an answer batch fails validation checks."""

    def __init__(
        self,
        message: str,
        *,
        failures: Optional[List[Dict[str, Any]]] = None,
        code: str = "gate_answers_invalid",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.failures = failures or []

    def as_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "failed_questions": self.failures,
        }


def _is_legacy_synthetic_needs_review_option(
    question: ClarificationQuestion,
    chosen_option_id: str,
) -> bool:
    return (
        question.gate == Gate.JOIN_CLARIFICATION.value
        and chosen_option_id == "__needs_review__"
        and not question.options
    )


def _unsafe_relationship_failure(question_id: str, chosen_option_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "question_id": question_id,
        "chosen_option_id": chosen_option_id,
        "error_code": "unsafe_relationship",
        "message": "This option cannot safely support analysis.",
        "suggested_action": "choose_another_option_or_needs_review",
    }


def _raise_unsafe_relationship(question_id: str, validation: Any) -> None:
    """Log technical evidence internally and return only business-safe guidance."""
    logger.warning(
        "Rejected unsafe Gate 1 relationship answer question_id=%s finding_code=%s reason=%s",
        question_id,
        getattr(validation, "finding_code", "unknown"),
        getattr(validation, "reason", "unknown"),
    )
    raise BatchValidationError(
        "The selected relationship cannot safely support analysis. "
        "Choose another available business option or send it for Knowledge Review.",
        failures=[_unsafe_relationship_failure(question_id)],
    )


async def _lock_grouped_relationships(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    linked_ids: List[int],
) -> List[KBKnowledgeRelationship]:
    relationship_ids = list(dict.fromkeys(linked_ids))
    stmt = (
        select(KBKnowledgeRelationship)
        .where(
            KBKnowledgeRelationship.id.in_(relationship_ids),
            KBKnowledgeRelationship.company_code == company_code,
            KBKnowledgeRelationship.connection_id == connection_id,
            KBKnowledgeRelationship.run_id == run_id,
        )
        .with_for_update()
    )
    result = await db.execute(stmt)
    relationships = list(result.scalars().all())
    if len(relationships) != len(relationship_ids):
        found_ids = {relationship.id for relationship in relationships}
        missing_ids = [relationship_id for relationship_id in relationship_ids if relationship_id not in found_ids]
        raise BatchValidationError(
            f"Grouped relationship question references missing staged rows: {missing_ids}"
        )
    return relationships


async def submit_gate1_answers(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    submission: ClarificationAnswerBatch | Dict[str, Any],
    answered_by: Optional[int] = None,
) -> Gate1AnswerResult:
    """
    Validate and process a complete Gate 1 answer batch atomically.
    Executes entirely within the passed AsyncSession transaction without intermediate commits.
    """
    if isinstance(submission, dict):
        batch = ClarificationAnswerBatch.model_validate(submission)
    else:
        batch = submission

    # 1. Lock scoped run & verify current state
    run = await lock_scoped_run(db, company_code=company_code, connection_id=connection_id, run_id=run_id)
    if run.workflow_state != WorkflowState.JOIN_CLARIFICATION.value:
        raise BatchValidationError(
            f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.JOIN_CLARIFICATION.value}'"
        )
    catalog = SchemaCatalog.from_snapshot(safe_json_loads(run.schema_snapshot_json, default={}) or {})

    # 2. Lock pending blocking queue rows for Gate 1
    pending_rows = await lock_pending_batch(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.JOIN_CLARIFICATION.value,
        round=run.current_round or 1,
    )

    pending_map = {row.question_id: row for row in pending_rows}
    submitted_ids = [ans.question_id for ans in batch.answers]
    if len(submitted_ids) != len(set(submitted_ids)):
        raise BatchValidationError(f"Answer batch for run '{run_id}' contains duplicate question IDs")

    # 3. Validate exact batch completeness
    if set(submitted_ids) != set(pending_map.keys()):
        missing = set(pending_map.keys()) - set(submitted_ids)
        unknown = set(submitted_ids) - set(pending_map.keys())
        raise BatchValidationError(
            f"Answer batch mismatch for run '{run_id}'. Missing questions: {list(missing)}, Unknown questions: {list(unknown)}"
        )

    # 4. Process each answer
    answered_count = 0
    unsafe_failures: List[Dict[str, Any]] = []
    claim_records: List[Dict[str, Any]] = []
    rel_by_id: Dict[int, KBKnowledgeRelationship] = {}
    now = utcnow()

    def _cache_relationships(rels: List[KBKnowledgeRelationship]) -> None:
        for rel in rels:
            rel_by_id[rel.id] = rel

    def _attach_claim_to_relationships(claim_id: str, target_ids: List[int]) -> None:
        for rid in target_ids:
            rel = rel_by_id.get(rid)
            if not rel:
                continue
            existing_claims = safe_json_loads(rel.source_claim_ids_json, default=[]) or []
            if claim_id not in existing_claims:
                existing_claims.append(claim_id)
                rel.source_claim_ids_json = safe_json_dumps(existing_claims)

    for ans in batch.answers:
        row = pending_map[ans.question_id]
        payload = safe_json_loads(row.payload_json, default={})
        q_model = ClarificationQuestion.model_validate(payload)

        # Free-text / messy provide → catalog-safe relationship payload (lite LLM)
        preferred = []
        if q_model.schema_reality and isinstance(q_model.schema_reality, dict):
            for key in ("left_table", "table", "source_table"):
                if q_model.schema_reality.get(key):
                    preferred.append(str(q_model.schema_reality[key]))
        norm = await normalize_user_answer_if_needed(
            ans,
            domain="relationship",
            catalog=catalog,
            question_text=q_model.question_text or "",
            options=q_model.options or [],
            preferred_tables=preferred,
        )
        if norm.error:
            row.validation_error_json = safe_json_dumps({
                "normalization": norm.audit,
                "field_errors": [norm.error],
            })
            raise BatchValidationError(norm.error)
        ans = norm.answer
        if norm.audit:
            row.validation_error_json = safe_json_dumps({"normalization": norm.audit})

        # Validate action and contract
        if ans.action in ("select", "accept_recommendation"):
            if ans.action == "accept_recommendation":
                if not q_model.recommended_option_id:
                    raise BatchValidationError(
                        f"Question '{ans.question_id}' does not have a server recommendation to accept"
                    )
                if ans.chosen_option_id and ans.chosen_option_id != q_model.recommended_option_id:
                    raise BatchValidationError(
                        f"Question '{ans.question_id}' recommendation is '{q_model.recommended_option_id}', "
                        f"not '{ans.chosen_option_id}'"
                    )
                chosen_id = q_model.recommended_option_id
            elif not ans.chosen_option_id:
                raise BatchValidationError(f"Question '{ans.question_id}' requires chosen_option_id for '{ans.action}' action")
            else:
                chosen_id = ans.chosen_option_id
            ans.chosen_option_id = chosen_id
            synthetic_needs_review = _is_legacy_synthetic_needs_review_option(
                q_model,
                chosen_id,
            )
            if (
                chosen_id not in q_model.input_contract.allow_option_ids
                and not synthetic_needs_review
            ):
                # Support single-candidate table-name fallback if unambiguous
                table_matches = [
                    o for o in q_model.options
                    if isinstance(o.value, dict) and o.value.get("right_table") == chosen_id
                ]
                if len(table_matches) == 1:
                    chosen_id = table_matches[0].option_id
                else:
                    raise BatchValidationError(
                        f"Option '{ans.chosen_option_id}' is not in allowed list {q_model.input_contract.allow_option_ids} for question '{ans.question_id}'"
                    )

            # Find matching option payload
            matching_opt = next((o for o in q_model.options if o.option_id == chosen_id), None)
            opt_val = (
                matching_opt.value
                if matching_opt
                else ({"action": "needs_review"} if synthetic_needs_review else {})
            )
            option_action = str(opt_val.get("action") or "")

            # Patch linked relationship row if linked_id is present
            if row.linked_kind == "relationship" and q_model.linked_ids:
                relationships = await _lock_grouped_relationships(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    linked_ids=q_model.linked_ids,
                )
                _cache_relationships(relationships)
                if option_action == "reject":
                    for rel in relationships:
                        rel.approval_status = ApprovalStatus.REJECTED.value
                        rel.governance_state = GovernanceState.REJECTED.value
                        rel.relationship_type = "NOT_A_JOIN"
                        rel.updated_at = now
                elif option_action == "needs_review":
                    for rel in relationships:
                        rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                        rel.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                        rel.relationship_type = "USER_NEEDS_REVIEW"
                        rel.updated_at = now
                else:
                    selected_rel = next(
                        (
                            rel
                            for rel in relationships
                            if rel.right_table == str(opt_val.get("right_table") or "")
                            and rel.right_column == str(opt_val.get("right_column") or "")
                        ),
                        None,
                    )
                    if selected_rel is None:
                        raise BatchValidationError(
                            f"Selected option '{chosen_id}' does not match any staged relationship "
                            f"for question '{ans.question_id}'"
                        )

                    patched = {
                        "left_table": selected_rel.left_table,
                        "left_column": selected_rel.left_column,
                        "right_table": selected_rel.right_table,
                        "right_column": selected_rel.right_column,
                        "relationship_type": "USER_CONFIRMED",
                    }
                    validation = validate_relationship_candidate(catalog, patched)
                    if validation.status == "invalid" or is_non_overridable(
                        validation.finding_code, validation.status
                    ):
                        logger.warning(
                            "Rejected unsafe Gate 1 relationship answer question_id=%s finding_code=%s reason=%s",
                            ans.question_id,
                            validation.finding_code,
                            validation.reason,
                        )
                        unsafe_failures.append(
                            _unsafe_relationship_failure(ans.question_id, chosen_id)
                        )
                        continue

                    val_payload = merge_flags_into_validation_payload(
                        validation.model_dump(),
                        approved=True,
                    )
                    for rel in relationships:
                        if rel.id == selected_rel.id:
                            rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                            rel.governance_state = GovernanceState.PENDING_APPROVAL.value
                            rel.relationship_type = "USER_CONFIRMED"
                            rel.validation_json = safe_json_dumps(val_payload)
                        else:
                            rel.approval_status = ApprovalStatus.REJECTED.value
                            rel.governance_state = GovernanceState.REJECTED.value
                            rel.relationship_type = "NOT_A_JOIN"
                        rel.updated_at = now
            elif row.linked_kind == "relationship" and row.linked_id:
                rel_stmt = (
                    select(KBKnowledgeRelationship)
                    .where(
                        KBKnowledgeRelationship.id == row.linked_id,
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                    )
                    .with_for_update()
                )
                rel_res = await db.execute(rel_stmt)
                rel = rel_res.scalar_one_or_none()
                if rel:
                    rel_by_id[rel.id] = rel
                    if option_action == "reject":
                        rel.approval_status = ApprovalStatus.REJECTED.value
                        rel.governance_state = GovernanceState.REJECTED.value
                        rel.relationship_type = "NOT_A_JOIN"
                    elif option_action == "needs_review":
                        rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                        rel.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                        rel.relationship_type = "USER_NEEDS_REVIEW"
                    else:
                        patched = {
                            "left_table": rel.left_table,
                            "left_column": rel.left_column,
                            "right_table": str(opt_val.get("right_table") or rel.right_table),
                            "right_column": str(opt_val.get("right_column") or rel.right_column),
                            "relationship_type": "USER_CONFIRMED",
                        }
                        validation = validate_relationship_candidate(catalog, patched)
                        if validation.status == "invalid" or is_non_overridable(
                            validation.finding_code, validation.status
                        ):
                            logger.warning(
                                "Rejected unsafe Gate 1 relationship answer question_id=%s finding_code=%s reason=%s",
                                ans.question_id,
                                validation.finding_code,
                                validation.reason,
                            )
                            unsafe_failures.append(
                                _unsafe_relationship_failure(ans.question_id, chosen_id)
                            )
                            continue
                        rel.right_table = patched["right_table"]
                        rel.right_column = patched["right_column"]
                        rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                        rel.governance_state = GovernanceState.PENDING_APPROVAL.value
                        rel.relationship_type = "USER_CONFIRMED"
                        rel.validation_json = safe_json_dumps(
                            merge_flags_into_validation_payload(
                                validation.model_dump(),
                                approved=True,
                            )
                        )
                    rel.updated_at = now

        elif ans.action == "reject":
            if row.linked_kind == "relationship" and row.linked_id:
                rel_stmt = (
                    select(KBKnowledgeRelationship)
                    .where(
                        KBKnowledgeRelationship.id == row.linked_id,
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                    )
                    .with_for_update()
                )
                rel_res = await db.execute(rel_stmt)
                rel = rel_res.scalar_one_or_none()
                if rel:
                    rel.approval_status = ApprovalStatus.REJECTED.value
                    rel.governance_state = GovernanceState.REJECTED.value
                    rel.relationship_type = "NOT_A_JOIN"
                    rel.updated_at = now

        elif ans.action == "other":
            if not q_model.input_contract.allow_other:
                raise BatchValidationError(
                    f"Question '{ans.question_id}' does not accept 'other' answers"
                )
            other_text = (ans.other_text or "").strip()
            max_len = q_model.input_contract.other_max_length
            if not other_text:
                raise BatchValidationError(
                    f"Question '{ans.question_id}' requires non-empty other_text for 'other' action"
                )
            other_sanitized = other_text[:max_len]
            ans.other_text = other_sanitized

            if row.linked_kind == "relationship" and row.linked_id:
                rel_stmt = (
                    select(KBKnowledgeRelationship)
                    .where(
                        KBKnowledgeRelationship.id == row.linked_id,
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                    )
                    .with_for_update()
                )
                rel_res = await db.execute(rel_stmt)
                rel = rel_res.scalar_one_or_none()
                if rel:
                    rel.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                    rel.relationship_type = "USER_OTHER"
                    rel.updated_at = now

        elif ans.action == "provide":
            if not q_model.input_contract.allow_structured_value:
                raise BatchValidationError(f"Question '{ans.question_id}' does not accept custom structured value input")
            if row.linked_kind == "relationship" and row.linked_id and ans.structured_value:
                rel_stmt = (
                    select(KBKnowledgeRelationship)
                    .where(
                        KBKnowledgeRelationship.id == row.linked_id,
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                    )
                    .with_for_update()
                )
                rel_res = await db.execute(rel_stmt)
                rel = rel_res.scalar_one_or_none()
                if rel:
                    patched = {
                        "left_table": str(ans.structured_value.get("left_table") or rel.left_table),
                        "left_column": str(ans.structured_value.get("left_column") or rel.left_column),
                        "right_table": str(ans.structured_value.get("right_table") or rel.right_table),
                        "right_column": str(ans.structured_value.get("right_column") or rel.right_column),
                        "relationship_type": "USER_PROVIDED",
                    }
                    validation = validate_relationship_candidate(catalog, patched)
                    if validation.status == "invalid" or is_non_overridable(
                        validation.finding_code, validation.status
                    ):
                        logger.warning(
                            "Rejected unsafe Gate 1 relationship answer question_id=%s finding_code=%s reason=%s",
                            ans.question_id,
                            validation.finding_code,
                            validation.reason,
                        )
                        unsafe_failures.append(
                            _unsafe_relationship_failure(ans.question_id, ans.chosen_option_id)
                        )
                        continue
                    rel.left_table = patched["left_table"]
                    rel.left_column = patched["left_column"]
                    rel.right_table = patched["right_table"]
                    rel.right_column = patched["right_column"]
                    rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                    rel.governance_state = GovernanceState.PENDING_APPROVAL.value
                    rel.relationship_type = "USER_PROVIDED"
                    rel.validation_json = safe_json_dumps(
                        merge_flags_into_validation_payload(
                            validation.model_dump(),
                            approved=True,
                        )
                    )
                    rel.updated_at = now

        elif ans.action in ("confirm_all", "reject_all", "flag_wrong"):
            target_ids = q_model.linked_ids or ([row.linked_id] if row.linked_id else [])
            if not target_ids:
                raise BatchValidationError(f"Question '{ans.question_id}' has no linked relationship rows")

            if ans.action == "confirm_all":
                # Validate each row individually before promotion.
                # Invalid rows (type-incompatible / missing-endpoint) are silently
                # downgraded to REJECTED rather than promoted to USER_CONFIRMED.
                for rid in target_ids:
                    rel_stmt = (
                        select(KBKnowledgeRelationship)
                        .where(
                            KBKnowledgeRelationship.id == rid,
                            KBKnowledgeRelationship.company_code == company_code,
                            KBKnowledgeRelationship.connection_id == connection_id,
                            KBKnowledgeRelationship.run_id == run_id,
                        )
                        .with_for_update()
                    )
                    rel_res = await db.execute(rel_stmt)
                    rel = rel_res.scalar_one_or_none()
                    if not rel:
                        continue
                    candidate = {
                        "left_table": rel.left_table,
                        "left_column": rel.left_column,
                        "right_table": rel.right_table,
                        "right_column": rel.right_column,
                        "relationship_type": "USER_CONFIRMED",
                    }
                    validation = validate_relationship_candidate(catalog, candidate)
                    if validation.status == "invalid" or is_non_overridable(
                        validation.finding_code, validation.status
                    ):
                        # Silently downgrade — do not promote an impossible join.
                        rel.approval_status = ApprovalStatus.REJECTED.value
                        rel.governance_state = GovernanceState.REJECTED.value
                        rel.relationship_type = "NOT_A_JOIN"
                        rel.validation_json = safe_json_dumps(validation.model_dump())
                    else:
                        rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                        rel.governance_state = GovernanceState.PENDING_APPROVAL.value
                        rel.relationship_type = "USER_CONFIRMED"
                        rel.validation_json = safe_json_dumps(
                            merge_flags_into_validation_payload(
                                validation.model_dump(),
                                approved=True,
                            )
                        )
                    rel.updated_at = now

            elif ans.action == "reject_all":
                stmt = (
                    update(KBKnowledgeRelationship)
                    .where(
                        KBKnowledgeRelationship.id.in_(target_ids),
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                    )
                    .values(
                        approval_status=ApprovalStatus.REJECTED.value,
                        governance_state=GovernanceState.REJECTED.value,
                        relationship_type="NOT_A_JOIN",
                        updated_at=now,
                    )
                )
                await db.execute(stmt)

            elif ans.action == "flag_wrong":
                rejected_keys = {(r.get("right_table"), r.get("right_column")) for r in (ans.rejected or [])}
                for rid in target_ids:
                    rel_stmt = (
                        select(KBKnowledgeRelationship)
                        .where(
                            KBKnowledgeRelationship.id == rid,
                            KBKnowledgeRelationship.company_code == company_code,
                            KBKnowledgeRelationship.connection_id == connection_id,
                            KBKnowledgeRelationship.run_id == run_id,
                        )
                        .with_for_update()
                    )
                    rel_res = await db.execute(rel_stmt)
                    rel = rel_res.scalar_one_or_none()
                    if rel:
                        if (rel.right_table, rel.right_column) in rejected_keys:
                            rel.approval_status = ApprovalStatus.REJECTED.value
                            rel.governance_state = GovernanceState.REJECTED.value
                            rel.relationship_type = "NOT_A_JOIN"
                        else:
                            # Validate survivors before promoting them to USER_CONFIRMED.
                            # Invalid survivors are silently downgraded to REJECTED.
                            candidate = {
                                "left_table": rel.left_table,
                                "left_column": rel.left_column,
                                "right_table": rel.right_table,
                                "right_column": rel.right_column,
                                "relationship_type": "USER_CONFIRMED",
                            }
                            validation = validate_relationship_candidate(catalog, candidate)
                            if validation.status == "invalid":
                                rel.approval_status = ApprovalStatus.REJECTED.value
                                rel.governance_state = GovernanceState.REJECTED.value
                                rel.relationship_type = "NOT_A_JOIN"
                                rel.validation_json = safe_json_dumps(validation.model_dump())
                            else:
                                rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
                                rel.governance_state = GovernanceState.PENDING_APPROVAL.value
                                rel.relationship_type = "USER_CONFIRMED"
                                rel.validation_json = safe_json_dumps(validation.model_dump())
                        rel.updated_at = now

        # 5. Persist user_answer claim
        claim_id = generate_claim_id(
            doc_hash=None,
            locator={"question_id": ans.question_id},
            claim_type="user_answer",
            subject_key=row.subject_key or f"q_{ans.question_id}",
        )
        target_ids = q_model.linked_ids or ([row.linked_id] if row.linked_id else [])
        claim_records.append(
            {
                "company_code": company_code,
                "connection_id": connection_id,
                "run_id": run_id,
                "claim_id": claim_id,
                "claim_type": "user_answer",
                "subject_key": row.subject_key or f"q_{ans.question_id}",
                "source_kind": ClaimSourceKind.USER_ANSWER.value,
                "claim_text": f"User answer action='{ans.action}' option='{ans.chosen_option_id}'",
                "normalized_json": ans.model_dump(),
                "validation_status": "valid",
                "linked_kind": row.linked_kind,
                "linked_id": row.linked_id,
            }
        )
        _attach_claim_to_relationships(claim_id, target_ids)

        # 6. Mark queue row answered
        row.status = "answered"
        row.answer_json = ans.model_dump_json()
        row.answered_by = answered_by
        row.answered_at = now
        answered_count += 1

    if unsafe_failures:
        raise BatchValidationError(
            "Some selected relationships cannot safely support analysis.",
            failures=unsafe_failures,
        )

    if claim_records:
        await bulk_upsert_claims(db, claim_records)

    # 7. Transition run state to segment_b1_running
    await transition_locked(
        db,
        run,
        target=WorkflowState.SEGMENT_B1_RUNNING,
        clear_gate=True,
        current_round=0,
    )

    return Gate1AnswerResult(
        run_id=run_id,
        answered_count=answered_count,
        next_state=WorkflowState.SEGMENT_B1_RUNNING.value,
    )


class Gate2AnswerResult(BaseModel):
    run_id: str
    status: str = "success"
    answered_count: int = 0
    skipped_count: int = 0
    workflow_state: str = WorkflowState.SEMANTIC_CLARIFICATION.value
    next_gate: Optional[str] = None
    changed_record_keys: List[str] = Field(default_factory=list)
    # Per-question "Interpreted as: …" for FE transparency after LLM normalize
    normalized_summaries: Dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Gate 2 Domain Patchers
# ---------------------------------------------------------------------------

PatchResult = Tuple[str, bool]  # (changed_record_key, success)


async def _patch_metric_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a metric formula rule from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for metric domain")

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)

    # Handle binding dictionary option e.g. {"identifier": "cost", "table": "blank_po_items", "column": "cost"}
    if (
        isinstance(answer.structured_value, dict)
        and "corrected_formula_sql" not in answer.structured_value
        and ({"identifier", "table", "column"} & set(answer.structured_value))
    ):
        ident = answer.structured_value.get("identifier")
        tbl = answer.structured_value.get("table")
        col = answer.structured_value.get("column")
        existing_formula = getattr(rule, "formula_sql", "") or ""
        if ident and tbl and col and ident in existing_formula:
            corrected = re.sub(r'\b' + re.escape(ident) + r'\b', f"{tbl}.{col}", existing_formula)
        elif tbl and col:
            corrected = f"SUM({tbl}.{col})"
        elif existing_formula:
            corrected = existing_formula
        else:
            corrected = "COUNT(*)"
        answer.structured_value = {
            "corrected_formula_sql": corrected,
            "null_handling": "skip_nulls",
        }

    model = MetricFormulaInput.model_validate(answer.structured_value)

    formula_sql = model.corrected_formula_sql or rule.formula_sql
    validation = validate_metric_expression(
        formula_sql or "",
        catalog=catalog,
        accepted_tables=set(catalog.tables.keys()) | ({rule.target_table} if rule.target_table else set()),
        target_table=rule.target_table,
    )

    if validation.status in ("invalid", "ambiguous"):
        status_val = getattr(validation.status, "value", validation.status)
        payload = safe_json_loads(row.payload_json, default={}) or {}
        msg = graceful_metric_validation_error(
            question_id=answer.question_id,
            finding_code=str(payload.get("finding_code") or ""),
            question_text=str(payload.get("question_text") or ""),
            formula=formula_sql or "",
            validation_errors=list(validation.errors or []),
            catalog=catalog,
            preferred_tables=[rule.target_table] if rule.target_table else [],
        )
        row.validation_error_json = safe_json_dumps({
            "field_errors": validation.errors,
            "finding_codes": validation.finding_codes,
            "status": status_val,
            "user_message": msg,
        })
        raise BatchValidationError(msg)

    rule.formula_sql = formula_sql
    rule.null_handling = model.null_handling or rule.null_handling
    metric_patch = model.model_dump(exclude_none=True, exclude={"evidence_ids"})
    scalar_fields = (
        "aggregation", "base_entity", "entity_grain", "time_field", "time_basis",
        "currency", "unit", "null_handling", "duplicate_handling", "definition_owner",
    )
    for field in scalar_fields:
        if field in metric_patch:
            setattr(rule, field, metric_patch[field])
    if "metric_name" in metric_patch:
        rule.rule_name = metric_patch["metric_name"]
    for field, storage_field in {
        "synonyms": "synonyms_json",
        "valid_dimensions": "valid_dimensions_json",
        "default_filters": "default_filters_json",
        "exclusions": "exclusions_json",
        "validation_cases": "validation_cases_json",
    }.items():
        if field in metric_patch:
            setattr(rule, storage_field, safe_json_dumps(metric_patch[field]))
    rule.validation_json = safe_json_dumps(validation.model_dump())
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    contract = validate_metric_contract(rule)
    if not contract.complete:
        from knowledge_base.governance.metric_contract import autofill_metric_contract_fields
        autofill_metric_contract_fields(rule)
        contract = validate_metric_contract(rule)
    if rule.governance_state != GovernanceState.REJECTED.value:
        if contract.complete:
            rule.governance_state = GovernanceState.PENDING_APPROVAL.value
        else:
            # Remaining soft gaps → park; do not re-queue checklist questions.
            rule.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
    validation_payload = safe_json_loads(rule.validation_json, default={}) or {}
    validation_payload["metric_contract"] = {
        "status": contract.status,
        "missing_fields": contract.missing_fields,
        "parked": not contract.complete,
    }
    rule.validation_json = safe_json_dumps(validation_payload)

    return (rule.record_key or "", True)


async def _patch_kpi_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a KPI rule from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for kpi domain")
    model = KpiBindingInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.description = safe_json_dumps({
        "linked_metric_record_key": model.linked_metric_record_key,
        "target_value": model.target_value,
        "unit": model.unit,
        "period": model.period,
    })
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


async def _patch_business_rule_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a business rule from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for business_rule domain")
    model = BusinessRuleInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.description = safe_json_dumps({
        "condition": model.condition,
        "outcome": model.outcome,
        "scope": model.scope,
        "exceptions": model.exceptions,
    })
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


async def _patch_glossary_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a glossary definition from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for glossary domain")
    model = GlossaryDefinitionInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.description = safe_json_dumps({
        "term": model.term,
        "definition": model.definition,
        "synonyms": model.synonyms,
        "scope": model.scope,
    })
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


async def _patch_role_mapping_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a role mapping from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for role_mapping domain")
    model = RoleMappingInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.description = safe_json_dumps({
        "role": model.role,
        "affected_tables": model.affected_tables,
        "affected_rule_keys": model.affected_rule_keys,
    })
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


async def _patch_flow_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a flow state from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for flow domain")
    model = FlowStateInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.description = safe_json_dumps({
        "process_name": model.process_name,
        "state": model.state,
        "transition": model.transition,
        "triggering_condition": model.triggering_condition,
    })
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


async def _patch_relationship_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a relationship candidate from a Gate 2 answer."""
    rel = await _load_relationship_for_update(db, row, company_code, connection_id, run_id)
    if answer.structured_value:
        model = RelationshipSemanticInput.model_validate(answer.structured_value)
        left_tbl = model.left_table
        left_col = model.left_column
        right_tbl = model.right_table
        right_col = model.right_column
        rel_type = model.relationship_type or "USER_CONFIRMED"
        companion = model.companion_predicates or []
    elif answer.chosen_option_id:
        payload = safe_json_loads(row.payload_json, default={}) or {}
        matching_opt = next((o for o in payload.get("options", []) if o.get("option_id") == answer.chosen_option_id), None)
        opt_val = matching_opt.get("value", {}) if matching_opt else {}
        left_tbl = str(opt_val.get("left_table") or rel.left_table)
        left_col = str(opt_val.get("left_column") or rel.left_column)
        right_tbl = str(opt_val.get("right_table") or rel.right_table)
        right_col = str(opt_val.get("right_column") or rel.right_column)
        rel_type = "USER_CONFIRMED"
        companion = opt_val.get("companion_predicates", [])
    else:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value or chosen_option_id for relationship domain")

    patched = {
        "left_table": left_tbl,
        "left_column": left_col,
        "right_table": right_tbl,
        "right_column": right_col,
        "relationship_type": rel_type,
    }
    validation = validate_relationship_candidate(catalog, patched)
    if validation.status == "invalid":
        _raise_unsafe_relationship(answer.question_id, validation)

    rel.left_table = left_tbl
    rel.left_column = left_col
    rel.right_table = right_tbl
    rel.right_column = right_col
    rel.relationship_type = rel_type
    rel.approval_status = ApprovalStatus.PENDING_REVIEW.value
    rel.governance_state = GovernanceState.PENDING_APPROVAL.value
    rel.validation_json = safe_json_dumps(validation.model_dump())
    if companion:
        semantics = safe_json_loads(rel.relationship_semantics_json, default={}) or {}
        semantics["companion_predicates"] = companion
        rel.relationship_semantics_json = safe_json_dumps(semantics)
    rel.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    existing_claims = safe_json_loads(rel.source_claim_ids_json, default=[]) or []
    if claim_id not in existing_claims:
        existing_claims.append(claim_id)
    rel.source_claim_ids_json = safe_json_dumps(existing_claims)

    return (rel.record_key or "", True)


async def _patch_mandatory_filter_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch a mandatory filter from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for mandatory_filter domain")
    model = MandatoryFilterInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.formula_sql = model.condition
    if model.target_table:
        rule.target_table = model.target_table
    if model.scope:
        rule.business_context = model.scope
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


async def _patch_derived_logic_answer(
    db: AsyncSession,
    *,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    answered_by: Optional[int] = None,
) -> PatchResult:
    """Patch derived logic from a Gate 2 answer."""
    if not answer.structured_value:
        raise BatchValidationError(f"Question '{answer.question_id}' requires structured_value for derived_logic domain")
    model = DerivedLogicInput.model_validate(answer.structured_value)

    rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
    rule.formula_sql = model.expression_sql
    if model.target_table:
        rule.target_table = model.target_table
    if model.referenced_keys:
        rule.dependency_keys_json = safe_json_dumps(model.referenced_keys)
    rule.governance_state = GovernanceState.PENDING_APPROVAL.value
    rule.updated_at = utcnow()

    claim_id = await _create_user_answer_claim(db, row, answer, company_code, connection_id, run_id, answered_by)
    rule.source_claim_ids_json = safe_json_dumps(
        (safe_json_loads(rule.source_claim_ids_json, default=[]) or []) + [claim_id]
    )

    return (rule.record_key or "", True)


# ---------------------------------------------------------------------------
# Patcher dispatch map
# ---------------------------------------------------------------------------

PATCHERS: Dict[str, Callable[..., Any]] = {
    "relationship": _patch_relationship_answer,
    "metric": _patch_metric_answer,
    "kpi": _patch_kpi_answer,
    "business_rule": _patch_business_rule_answer,
    "glossary": _patch_glossary_answer,
    "mandatory_filter": _patch_mandatory_filter_answer,
    "derived_logic": _patch_derived_logic_answer,
    "role_mapping": _patch_role_mapping_answer,
    "flow": _patch_flow_answer,
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _load_rule_for_update(
    db: AsyncSession,
    row: KBHitlQueue,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> KBKnowledgeRule:
    """Load the linked KBKnowledgeRule FOR UPDATE, scoped to the run."""
    if not row.linked_id:
        raise BatchValidationError(f"Queue row '{row.question_id}' has no linked rule ID")
    stmt = (
        select(KBKnowledgeRule)
        .where(
            KBKnowledgeRule.id == row.linked_id,
            KBKnowledgeRule.company_code == company_code,
            KBKnowledgeRule.connection_id == connection_id,
            KBKnowledgeRule.run_id == run_id,
        )
        .with_for_update()
    )
    result = await db.execute(stmt)
    rule = result.scalar_one_or_none()
    if not rule:
        raise BatchValidationError(f"Linked rule (id={row.linked_id}) not found for question '{row.question_id}'")
    if rule.governance_state != GovernanceState.PENDING_CLARIFICATION.value:
        raise BatchValidationError(
            f"Rule '{rule.record_key}' is in state '{rule.governance_state}', expected 'pending_clarification'"
        )
    return rule


async def _load_relationship_for_update(
    db: AsyncSession,
    row: KBHitlQueue,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> KBKnowledgeRelationship:
    """Load the linked KBKnowledgeRelationship FOR UPDATE, scoped to the run."""
    if not row.linked_id:
        raise BatchValidationError(f"Queue row '{row.question_id}' has no linked relationship ID")
    stmt = (
        select(KBKnowledgeRelationship)
        .where(
            KBKnowledgeRelationship.id == row.linked_id,
            KBKnowledgeRelationship.company_code == company_code,
            KBKnowledgeRelationship.connection_id == connection_id,
            KBKnowledgeRelationship.run_id == run_id,
        )
        .with_for_update()
    )
    result = await db.execute(stmt)
    rel = result.scalar_one_or_none()
    if not rel:
        raise BatchValidationError(f"Linked relationship (id={row.linked_id}) not found for question '{row.question_id}'")
    if rel.governance_state != GovernanceState.PENDING_CLARIFICATION.value:
        raise BatchValidationError(
            f"Relationship '{rel.record_key}' is in state '{rel.governance_state}', expected 'pending_clarification'"
        )
    return rel


async def _create_user_answer_claim(
    db: AsyncSession,
    row: KBHitlQueue,
    answer: ClarificationAnswer,
    company_code: str,
    connection_id: int,
    run_id: str,
    answered_by: Optional[int] = None,
    claims_buffer: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Create a user_answer claim for a Gate 2 answer and return its claim_id."""
    claim_id = generate_claim_id(
        doc_hash=None,
        locator={"question_id": answer.question_id, "answered_by": answered_by},
        claim_type="user_answer",
        subject_key=row.subject_key or f"q_{answer.question_id}",
    )
    record = {
        "company_code": company_code,
        "connection_id": connection_id,
        "run_id": run_id,
        "claim_id": claim_id,
        "claim_type": "user_answer",
        "subject_key": row.subject_key or f"q_{answer.question_id}",
        "source_kind": ClaimSourceKind.USER_ANSWER.value,
        "claim_text": f"Gate 2 answer action='{answer.action}' domain='{row.domain}'",
        "normalized_json": answer.model_dump(),
        "validation_status": "valid",
        "linked_kind": row.linked_kind,
        "linked_id": row.linked_id,
    }
    if claims_buffer is not None:
        claims_buffer.append(record)
    else:
        await upsert_claim(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            claim_id=claim_id,
            claim_type=record["claim_type"],
            subject_key=record["subject_key"],
            source_kind=record["source_kind"],
            claim_text=record["claim_text"],
            normalized_json=record["normalized_json"],
            validation_status=record["validation_status"],
            linked_kind=record.get("linked_kind"),
            linked_id=record.get("linked_id"),
        )
    return claim_id


# ---------------------------------------------------------------------------
# Gate 2 Answer Submission
# ---------------------------------------------------------------------------


async def submit_gate2_answers(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    submission: ClarificationAnswerBatch | Dict[str, Any],
    answered_by: Optional[int] = None,
) -> Gate2AnswerResult:
    """
    Validate and process a complete Gate 2 answer batch atomically.

    Executes in a two-pass transactional flow:
    - Pass 1: Lock run and pending queue rows FOR UPDATE. Pre-validate batch completeness,
      answer payloads, linked row existence/state, and domain input models.
      On any validation failure, raises BatchValidationError before mutating database state.
    - Pass 2: Apply domain patchers, write user_answer claims, mark queue rows answered,
      and transition run to segment_b2_running.
    """
    if isinstance(submission, dict):
        batch = ClarificationAnswerBatch.model_validate(submission)
    else:
        batch = submission

    # 1. Lock scoped run & verify current state
    run = await lock_scoped_run(db, company_code=company_code, connection_id=connection_id, run_id=run_id)
    if run.workflow_state != WorkflowState.SEMANTIC_CLARIFICATION.value:
        raise BatchValidationError(
            f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.SEMANTIC_CLARIFICATION.value}'"
        )
    catalog = SchemaCatalog.from_snapshot(safe_json_loads(run.schema_snapshot_json, default={}) or {})

    # 2. Lock pending blocking queue rows for Gate 2
    pending_rows = await lock_pending_batch(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=run.current_round or 1,
    )

    pending_map = {row.question_id: row for row in pending_rows}
    submitted_ids = [ans.question_id for ans in batch.answers]
    if len(submitted_ids) != len(set(submitted_ids)):
        raise BatchValidationError(f"Answer batch for run '{run_id}' contains duplicate question IDs")

    # 3. Validate exact batch completeness
    if set(submitted_ids) != set(pending_map.keys()):
        missing = set(pending_map.keys()) - set(submitted_ids)
        unknown = set(submitted_ids) - set(pending_map.keys())
        raise BatchValidationError(
            f"Answer batch mismatch for run '{run_id}'. Missing questions: {list(missing)}, Unknown questions: {list(unknown)}"
        )

    # 4. Pass 1: Pre-validate all answer payloads and domain inputs BEFORE mutating rows
    execution_plan: List[Dict[str, Any]] = []
    normalized_summaries: Dict[str, str] = {}

    for ans in batch.answers:
        row = pending_map[ans.question_id]
        domain = row.domain or ""
        manual_review = False
        payload = safe_json_loads(row.payload_json, default={}) or {}

        # Populate structured_value fallback if chosen_option_id passed
        if ans.action != "reject" and ans.chosen_option_id and not ans.structured_value:
            for opt in payload.get("options", []):
                if opt.get("option_id") == ans.chosen_option_id:
                    opt_value = opt.get("value")
                    if isinstance(opt_value, dict) and opt_value.get("action") == "needs_review":
                        manual_review = True
                        break
                    if opt.get("structured_value"):
                        ans.structured_value = opt["structured_value"]
                    elif domain == "metric" and (opt.get("formula_sql") or opt_value):
                        ans.structured_value = (
                            opt_value
                            if isinstance(opt_value, dict)
                            else {"corrected_formula_sql": opt.get("formula_sql") or opt_value}
                        )
                    elif isinstance(opt_value, dict):
                        ans.structured_value = opt_value
                    break

        # Free-text / invalid structured → lite LLM normalize into domain payload
        norm_summary = None
        if not manual_review and ans.action != "reject":
            current_value = None
            target_table = None
            preferred_tables: List[str] = []
            if domain != "relationship" and row.linked_id:
                # Peek formula/target without separate lock path — row already locked via queue;
                # full FOR UPDATE load happens below.
                peek_stmt = select(KBKnowledgeRule).where(
                    KBKnowledgeRule.id == row.linked_id,
                    KBKnowledgeRule.company_code == company_code,
                    KBKnowledgeRule.connection_id == connection_id,
                    KBKnowledgeRule.run_id == run_id,
                )
                peek_res = await db.execute(peek_stmt)
                peek_rule = peek_res.scalar_one_or_none()
                if peek_rule:
                    current_value = getattr(peek_rule, "formula_sql", None)
                    target_table = getattr(peek_rule, "target_table", None)
                    if target_table:
                        preferred_tables.append(str(target_table))
            finding_code = str(payload.get("finding_code") or "")
            # Always let lite LLM understand English / idk / messy input first.
            # Deterministic synonym coerce + deferral are fallbacks inside the normalizer.
            norm = await normalize_user_answer_if_needed(
                ans,
                domain=domain or "metric",
                catalog=catalog,
                question_text=str(payload.get("question_text") or ""),
                options=payload.get("options") or [],
                current_value=current_value,
                target_table=target_table,
                preferred_tables=preferred_tables,
                finding_code=finding_code,
            )
            if norm.error:
                # Synonym questions: last-chance coerce of English → synonyms list
                if (
                    domain == "metric"
                    and metric_missing_field_from_finding(finding_code) == "synonyms"
                    and isinstance(ans.structured_value, dict)
                ):
                    coerced = coerce_synonyms_from_misplaced_input(ans.structured_value)
                    if coerced:
                        ans.action = "provide"
                        ans.structured_value = coerced
                        ans.other_text = None
                        normalized_summaries[ans.question_id] = (
                            f"Interpreted as synonyms: {coerced.get('synonyms')}"
                        )
                        norm = type(norm)(
                            answer=ans,
                            applied=True,
                            skipped=False,
                            summary=normalized_summaries[ans.question_id],
                            audit={"status": "ok", "fallback": "coerce_synonyms_after_error"},
                            error=None,
                        )
                    else:
                        msg = graceful_metric_validation_error(
                            question_id=ans.question_id,
                            finding_code=finding_code,
                            question_text=str(payload.get("question_text") or ""),
                            formula=str(
                                ans.structured_value.get("corrected_formula_sql")
                                or ans.structured_value.get("formula_sql")
                                or ""
                            ),
                            catalog=catalog,
                            preferred_tables=preferred_tables,
                        )
                        row.validation_error_json = safe_json_dumps({
                            "normalization": norm.audit,
                            "field_errors": [msg],
                            "finding_codes": [finding_code],
                        })
                        raise BatchValidationError(msg)
                else:
                    row.validation_error_json = safe_json_dumps({
                        "normalization": norm.audit,
                        "field_errors": [norm.error],
                    })
                    raise BatchValidationError(norm.error)
            ans = norm.answer
            norm_summary = norm.summary
            if norm.audit:
                row.validation_error_json = safe_json_dumps({"normalization": norm.audit})
            if norm_summary:
                normalized_summaries[ans.question_id] = norm_summary
            # Explicit deferral after normalize must park (same as selecting needs_business_review).
            if (
                ans.action == "select"
                and ans.chosen_option_id
                and (
                    "needs_review" in str(ans.chosen_option_id).lower()
                    or "business_review" in str(ans.chosen_option_id).lower()
                )
            ):
                manual_review = True

        if manual_review:
            rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
            execution_plan.append({
                "row": row,
                "ans": ans,
                "target": rule,
                "action_kind": "manual_review",
                "record_key": rule.record_key or "",
            })
        elif ans.action == "reject":
            if row.linked_kind == "relationship" and row.linked_id:
                rel = await _load_relationship_for_update(db, row, company_code, connection_id, run_id)
                execution_plan.append({
                    "row": row,
                    "ans": ans,
                    "target": rel,
                    "action_kind": "reject_relationship",
                    "record_key": rel.record_key or "",
                })
            elif row.linked_id:
                rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
                execution_plan.append({
                    "row": row,
                    "ans": ans,
                    "target": rule,
                    "action_kind": "reject_rule",
                    "record_key": rule.record_key or "",
                })
            else:
                raise BatchValidationError(f"Question '{ans.question_id}' has no linked entity to reject")

        else:
            if domain not in PATCHERS:
                raise BatchValidationError(f"Unknown domain '{domain}' for question '{ans.question_id}'")

            if domain == "relationship":
                rel = await _load_relationship_for_update(db, row, company_code, connection_id, run_id)
                if ans.structured_value:
                    try:
                        model = RelationshipSemanticInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for relationship question '{ans.question_id}': {e}")
                    left_tbl = model.left_table
                    left_col = model.left_column
                    right_tbl = model.right_table
                    right_col = model.right_column
                    rel_type = model.relationship_type or "USER_CONFIRMED"
                    companion = model.companion_predicates or []
                elif ans.chosen_option_id:
                    payload = safe_json_loads(row.payload_json, default={}) or {}
                    matching_opt = next((o for o in payload.get("options", []) if o.get("option_id") == ans.chosen_option_id), None)
                    opt_val = matching_opt.get("value", {}) if matching_opt else {}
                    left_tbl = str(opt_val.get("left_table") or rel.left_table)
                    left_col = str(opt_val.get("left_column") or rel.left_column)
                    right_tbl = str(opt_val.get("right_table") or rel.right_table)
                    right_col = str(opt_val.get("right_column") or rel.right_column)
                    rel_type = "USER_CONFIRMED"
                    companion = opt_val.get("companion_predicates", [])
                else:
                    raise BatchValidationError(f"Question '{ans.question_id}' requires structured_value or chosen_option_id for relationship domain")

                patched = {
                    "left_table": left_tbl,
                    "left_column": left_col,
                    "right_table": right_tbl,
                    "right_column": right_col,
                    "relationship_type": rel_type,
                }
                validation = validate_relationship_candidate(catalog, patched)
                if validation.status == "invalid":
                    _raise_unsafe_relationship(ans.question_id, validation)

                execution_plan.append({
                    "row": row,
                    "ans": ans,
                    "target": rel,
                    "action_kind": "patch_relationship",
                    "left_table": left_tbl,
                    "left_column": left_col,
                    "right_table": right_tbl,
                    "right_column": right_col,
                    "relationship_type": rel_type,
                    "validation_json": safe_json_dumps(validation.model_dump()),
                    "companion": companion,
                    "record_key": rel.record_key or "",
                })

            else:
                rule = await _load_rule_for_update(db, row, company_code, connection_id, run_id)
                if not ans.structured_value:
                    raise BatchValidationError(f"Question '{ans.question_id}' requires structured_value for {domain} domain")

                plan_item: Dict[str, Any] = {
                    "row": row,
                    "ans": ans,
                    "target": rule,
                    "action_kind": f"patch_{domain}",
                    "record_key": rule.record_key or "",
                }

                if domain == "metric":
                    if (
                        isinstance(ans.structured_value, dict)
                        and "corrected_formula_sql" not in ans.structured_value
                        and ({"identifier", "table", "column"} & set(ans.structured_value))
                    ):
                        ident = ans.structured_value.get("identifier")
                        tbl = ans.structured_value.get("table")
                        col = ans.structured_value.get("column")
                        existing_formula = getattr(rule, "formula_sql", "") or ""
                        if ident and tbl and col and ident in existing_formula:
                            corrected = re.sub(r'\b' + re.escape(ident) + r'\b', f"{tbl}.{col}", existing_formula)
                        elif tbl and col:
                            corrected = f"SUM({tbl}.{col})"
                        elif existing_formula:
                            corrected = existing_formula
                        else:
                            corrected = "COUNT(*)"
                        ans.structured_value = {
                            "corrected_formula_sql": corrected,
                            "null_handling": "skip_nulls",
                        }
                    try:
                        model = MetricFormulaInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for metric question '{ans.question_id}': {e}")

                    formula_sql = model.corrected_formula_sql or rule.formula_sql
                    # Synonyms-only patch: keep existing rule formula, skip expression rewrite
                    finding_code = str(payload.get("finding_code") or "")
                    missing_field = metric_missing_field_from_finding(finding_code)
                    if (
                        missing_field == "synonyms"
                        and model.synonyms is not None
                        and not model.corrected_formula_sql
                    ):
                        formula_sql = rule.formula_sql or formula_sql

                    validation = validate_metric_expression(
                        formula_sql or "",
                        catalog=catalog,
                        accepted_tables=set(catalog.tables.keys()) | ({rule.target_table} if rule.target_table else set()),
                        target_table=rule.target_table,
                    )
                    if validation.status in ("invalid", "ambiguous"):
                        status_val = getattr(validation.status, "value", validation.status)
                        msg = graceful_metric_validation_error(
                            question_id=ans.question_id,
                            finding_code=finding_code,
                            question_text=str(payload.get("question_text") or ""),
                            formula=formula_sql or "",
                            validation_errors=list(validation.errors or []),
                            catalog=catalog,
                            preferred_tables=[rule.target_table] if rule.target_table else [],
                        )
                        row.validation_error_json = safe_json_dumps({
                            "field_errors": validation.errors,
                            "finding_codes": validation.finding_codes,
                            "status": status_val,
                            "user_message": msg,
                        })
                        raise BatchValidationError(msg)
                    metric_patch = model.model_dump(exclude_none=True, exclude={"evidence_ids"})
                    metric_patch.pop("corrected_formula_sql", None)
                    plan_item["formula_sql"] = formula_sql
                    plan_item["metric_patch"] = metric_patch
                    plan_item["validation_json"] = safe_json_dumps(validation.model_dump())

                elif domain == "kpi":
                    try:
                        model = KpiBindingInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for kpi question '{ans.question_id}': {e}")
                    plan_item["description"] = safe_json_dumps({
                        "linked_metric_record_key": model.linked_metric_record_key,
                        "target_value": model.target_value,
                        "unit": model.unit,
                        "period": model.period,
                    })

                elif domain == "business_rule":
                    try:
                        model = BusinessRuleInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for business_rule question '{ans.question_id}': {e}")
                    plan_item["description"] = safe_json_dumps({
                        "condition": model.condition,
                        "outcome": model.outcome,
                        "scope": model.scope,
                        "exceptions": model.exceptions,
                    })

                elif domain == "glossary":
                    try:
                        model = GlossaryDefinitionInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for glossary question '{ans.question_id}': {e}")
                    plan_item["description"] = safe_json_dumps({
                        "term": model.term,
                        "definition": model.definition,
                        "synonyms": model.synonyms,
                        "scope": model.scope,
                    })

                elif domain == "role_mapping":
                    try:
                        model = RoleMappingInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for role_mapping question '{ans.question_id}': {e}")
                    plan_item["description"] = safe_json_dumps({
                        "role": model.role,
                        "affected_tables": model.affected_tables,
                        "affected_rule_keys": model.affected_rule_keys,
                    })

                elif domain == "flow":
                    try:
                        model = FlowStateInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for flow question '{ans.question_id}': {e}")
                    plan_item["description"] = safe_json_dumps({
                        "process_name": model.process_name,
                        "state": model.state,
                        "transition": model.transition,
                        "triggering_condition": model.triggering_condition,
                    })

                elif domain == "mandatory_filter":
                    try:
                        model = MandatoryFilterInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for mandatory_filter question '{ans.question_id}': {e}")
                    plan_item["formula_sql"] = model.condition
                    plan_item["target_table"] = model.target_table
                    plan_item["business_context"] = model.scope

                elif domain == "derived_logic":
                    try:
                        model = DerivedLogicInput.model_validate(ans.structured_value)
                    except Exception as e:
                        raise BatchValidationError(f"Invalid payload for derived_logic question '{ans.question_id}': {e}")
                    plan_item["formula_sql"] = model.expression_sql
                    plan_item["target_table"] = model.target_table
                    plan_item["referenced_keys"] = model.referenced_keys

                execution_plan.append(plan_item)

    # 5. Pass 2: Execute pre-validated plan items
    answered_count = 0
    changed_record_keys: List[str] = []
    gate2_claim_records: List[Dict[str, Any]] = []
    now = utcnow()

    for item in execution_plan:
        row = item["row"]
        ans = item["ans"]
        action_kind = item["action_kind"]
        target = item["target"]
        result_key = item["record_key"]

        if action_kind == "manual_review":
            target.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
            target.approval_status = ApprovalStatus.PENDING_REVIEW.value
            parked_payload = {
                "status": UNVALIDATED_RULE_VALIDATION_STATUS,
                "parked": True,
                "park_reason": "needs_business_review",
            }
            if getattr(target, "rule_type", None) == "metric":
                contract = validate_metric_contract(target)
                parked_payload["metric_contract"] = {
                    "status": contract.status,
                    "missing_fields": contract.missing_fields,
                    "parked": True,
                }
            target.validation_json = safe_json_dumps(parked_payload)
            target.updated_at = now
            claim_id = await _create_user_answer_claim(
                db, row, ans, company_code, connection_id, run_id, answered_by,
                claims_buffer=gate2_claim_records,
            )
            target.source_claim_ids_json = safe_json_dumps(
                (safe_json_loads(target.source_claim_ids_json, default=[]) or []) + [claim_id]
            )
        elif action_kind == "reject_relationship":
            target.approval_status = ApprovalStatus.REJECTED.value
            target.governance_state = GovernanceState.REJECTED.value
            target.relationship_type = "NOT_A_JOIN"
            target.updated_at = now
            claim_id = await _create_user_answer_claim(
                db, row, ans, company_code, connection_id, run_id, answered_by,
                claims_buffer=gate2_claim_records,
            )
            target.source_claim_ids_json = safe_json_dumps(
                (safe_json_loads(target.source_claim_ids_json, default=[]) or []) + [claim_id]
            )

        elif action_kind == "reject_rule":
            target.approval_status = ApprovalStatus.REJECTED.value
            target.governance_state = GovernanceState.REJECTED.value
            target.updated_at = now
            claim_id = await _create_user_answer_claim(
                db, row, ans, company_code, connection_id, run_id, answered_by,
                claims_buffer=gate2_claim_records,
            )
            target.source_claim_ids_json = safe_json_dumps(
                (safe_json_loads(target.source_claim_ids_json, default=[]) or []) + [claim_id]
            )

        elif action_kind == "patch_relationship":
            target.left_table = item["left_table"]
            target.left_column = item["left_column"]
            target.right_table = item["right_table"]
            target.right_column = item["right_column"]
            target.relationship_type = item["relationship_type"]
            target.approval_status = ApprovalStatus.PENDING_REVIEW.value
            target.governance_state = GovernanceState.PENDING_APPROVAL.value
            target.validation_json = item["validation_json"]
            if item.get("companion"):
                semantics = safe_json_loads(target.relationship_semantics_json, default={}) or {}
                semantics["companion_predicates"] = item["companion"]
                target.relationship_semantics_json = safe_json_dumps(semantics)
            target.updated_at = now
            claim_id = await _create_user_answer_claim(
                db, row, ans, company_code, connection_id, run_id, answered_by,
                claims_buffer=gate2_claim_records,
            )
            existing_claims = safe_json_loads(target.source_claim_ids_json, default=[]) or []
            if claim_id not in existing_claims:
                existing_claims.append(claim_id)
            target.source_claim_ids_json = safe_json_dumps(existing_claims)

        else:
            # Patch rule domain
            if "formula_sql" in item:
                target.formula_sql = item["formula_sql"]
            if "null_handling" in item:
                target.null_handling = item["null_handling"]
            if "metric_patch" in item:
                metric_patch = item["metric_patch"]
                scalar_fields = (
                    "aggregation", "base_entity", "entity_grain", "time_field",
                    "time_basis", "currency", "unit", "null_handling",
                    "duplicate_handling", "definition_owner",
                )
                for field in scalar_fields:
                    if field in metric_patch:
                        setattr(target, field, metric_patch[field])
                if "metric_name" in metric_patch:
                    target.rule_name = metric_patch["metric_name"]
                json_fields = {
                    "synonyms": "synonyms_json",
                    "valid_dimensions": "valid_dimensions_json",
                    "default_filters": "default_filters_json",
                    "exclusions": "exclusions_json",
                    "validation_cases": "validation_cases_json",
                }
                for field, storage_field in json_fields.items():
                    if field in metric_patch:
                        setattr(target, storage_field, safe_json_dumps(metric_patch[field]))
            if "validation_json" in item:
                target.validation_json = item["validation_json"]
            if "description" in item:
                target.description = item["description"]
            if "target_table" in item and item["target_table"]:
                target.target_table = item["target_table"]
            if "business_context" in item and item["business_context"]:
                target.business_context = item["business_context"]
            if "referenced_keys" in item and item["referenced_keys"]:
                target.dependency_keys_json = safe_json_dumps(item["referenced_keys"])

            target.governance_state = GovernanceState.PENDING_APPROVAL.value
            target.approval_status = ApprovalStatus.PENDING_REVIEW.value
            target.updated_at = now

            claim_id = await _create_user_answer_claim(
                db, row, ans, company_code, connection_id, run_id, answered_by,
                claims_buffer=gate2_claim_records,
            )
            target.source_claim_ids_json = safe_json_dumps(
                (safe_json_loads(target.source_claim_ids_json, default=[]) or []) + [claim_id]
            )

            if target.rule_type == "metric":
                from knowledge_base.governance.metric_contract import autofill_metric_contract_fields
                autofill_metric_contract_fields(target)
                contract = validate_metric_contract(target)
                target.governance_state = (
                    GovernanceState.PENDING_APPROVAL.value
                    if contract.complete
                    else GovernanceState.PENDING_REVIEW_MANUAL.value
                )
                validation_payload = safe_json_loads(target.validation_json, default={}) or {}
                validation_payload["metric_contract"] = {
                    "status": contract.status,
                    "missing_fields": contract.missing_fields,
                    "parked": not contract.complete,
                }
                target.validation_json = safe_json_dumps(validation_payload)
            else:
                target.validation_json = safe_json_dumps({
                    "status": ACCEPTED_RULE_VALIDATION_STATUS
                })

        if result_key:
            changed_record_keys.append(result_key)

        # Mark queue row answered
        row.status = "answered"
        row.answer_json = ans.model_dump_json()
        row.answered_by = answered_by
        row.answered_at = now
        answered_count += 1

    if gate2_claim_records:
        await bulk_upsert_claims(db, gate2_claim_records)

    # 6. Transition run state to segment_b2_running
    await transition_locked(
        db,
        run,
        target=WorkflowState.SEGMENT_B2_RUNNING,
        clear_gate=True,
    )

    return Gate2AnswerResult(
        run_id=run_id,
        answered_count=answered_count,
        workflow_state=WorkflowState.SEGMENT_B2_RUNNING.value,
        changed_record_keys=changed_record_keys,
        normalized_summaries=normalized_summaries,
    )
