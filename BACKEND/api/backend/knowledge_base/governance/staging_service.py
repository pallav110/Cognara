"""
Governed Staging Service for the KB Pipeline.

Manages deterministic staging and upsert of entity proposals (tables and columns)
and relationship proposals into MySQL master/staging tables.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models import KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule
from knowledge_base.governance.constants import (
    ApprovalStatus,
    GovernanceState,
)
from knowledge_base.governance.utils import (
    utcnow,
    safe_json_dumps,
    safe_json_loads,
)
from knowledge_base.governance.rule_field_mapping import extract_text_fields_from_evidence
from knowledge_base.governance.relationship_flags import extract_flags


logger = logging.getLogger(__name__)

_MYSQL_RETRYABLE_WRITE_ERRORS = {1062, 1205, 1213}
# Segment A staging: wait longer per batch for cross-run lock holders (e.g. publication).
_STAGING_INNODB_LOCK_WAIT_SECONDS = 120


def _database_error_code(exc: Exception) -> Optional[int]:
    original = getattr(exc, "orig", None)
    args = getattr(original, "args", ())
    if not args:
        return None
    try:
        return int(args[0])
    except (TypeError, ValueError):
        return None


async def _get_entity_by_key(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_key: str,
) -> Optional[KBKnowledgeEntity]:
    stmt = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
        KBKnowledgeEntity.record_key == record_key,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _get_relationship_by_key(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_key: str,
) -> Optional[KBKnowledgeRelationship]:
    stmt = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        KBKnowledgeRelationship.run_id == run_id,
        KBKnowledgeRelationship.record_key == record_key,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _get_rule_by_key(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_key: str,
) -> Optional[KBKnowledgeRule]:
    stmt = select(KBKnowledgeRule).where(
        KBKnowledgeRule.company_code == company_code,
        KBKnowledgeRule.connection_id == connection_id,
        KBKnowledgeRule.run_id == run_id,
        KBKnowledgeRule.record_key == record_key,
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()



async def upsert_entity_proposal(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_key: str,
    entity_type: str,
    table_name: str,
    column_name: Optional[str] = None,
    business_name: Optional[str] = None,
    technical_description: Optional[str] = None,
    source_description: Optional[str] = None,
    ai_proposed_description: Optional[str] = None,
    ai_description: Optional[str] = None,
    business_description: Optional[str] = None,
    description_source: Optional[str] = None,
    description_confidence: Optional[float] = None,
    data_type: Optional[str] = None,
    is_primary_key: bool = False,
    pk_source: Optional[str] = "ddl",
    is_sensitive: bool = False,
    is_categorical: bool = False,
    categorical_values: Optional[str] = None,
    governance_state: str = GovernanceState.PENDING_APPROVAL.value,
    approval_status: str = ApprovalStatus.PENDING_REVIEW.value,
    evidence_json: Optional[Dict[str, Any] | str] = None,
    source_claim_ids_json: Optional[List[str] | str] = None,
    evidence_ids_json: Optional[List[str] | str] = None,
    profile_json: Optional[Dict[str, Any] | str] = None,
) -> KBKnowledgeEntity:
    """
    Deterministic upsert of a staged table or column entity proposal.
    Matches by (company_code, connection_id, run_id, record_key).
    Will NOT overwrite rows already approved or rejected by human review.
    """
    existing = await _get_entity_by_key(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
    )

    ev_str = safe_json_dumps(evidence_json)
    claims_str = safe_json_dumps(source_claim_ids_json)
    evidence_ids_str = safe_json_dumps(evidence_ids_json)
    prof_str = safe_json_dumps(profile_json)
    clean_data_type = data_type[:64] if data_type else None
    proposal_text = ai_proposed_description or ai_description

    if existing:
        # Do not mutate if human has already finalized approval or rejection
        if existing.approval_status in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value):
            return existing

        existing.entity_type = entity_type
        existing.table_name = table_name
        existing.column_name = column_name
        existing.business_name = business_name or existing.business_name
        existing.technical_description = technical_description or existing.technical_description
        existing.source_description = source_description or existing.source_description
        existing.ai_proposed_description = proposal_text or existing.ai_proposed_description
        existing.ai_description = proposal_text or existing.ai_description
        existing.business_description = business_description or existing.business_description
        existing.description_source = description_source or existing.description_source
        if description_confidence is not None:
            existing.description_confidence = description_confidence
        existing.data_type = clean_data_type or existing.data_type
        existing.is_primary_key = 1 if is_primary_key else 0
        existing.pk_source = pk_source or existing.pk_source
        existing.is_sensitive = 1 if is_sensitive else 0
        existing.is_categorical = 1 if is_categorical else 0
        existing.categorical_values = categorical_values or existing.categorical_values
        existing.governance_state = governance_state
        existing.evidence_json = ev_str or existing.evidence_json
        existing.source_claim_ids_json = claims_str or existing.source_claim_ids_json
        existing.evidence_ids_json = evidence_ids_str or existing.evidence_ids_json
        existing.profile_json = prof_str or existing.profile_json
        existing.updated_at = utcnow()
        await db.flush()
        return existing

    entity = KBKnowledgeEntity(
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
        entity_type=entity_type,
        table_name=table_name,
        column_name=column_name,
        business_name=business_name,
        technical_description=technical_description,
        source_description=source_description,
        ai_description=proposal_text,
        ai_proposed_description=proposal_text,
        business_description=business_description,
        description_source=description_source,
        description_confidence=description_confidence,
        data_type=clean_data_type,
        is_primary_key=1 if is_primary_key else 0,
        pk_source=pk_source,
        is_recommended=1,
        is_sensitive=1 if is_sensitive else 0,
        is_categorical=1 if is_categorical else 0,
        categorical_values=categorical_values,
        approval_status=approval_status,
        governance_state=governance_state,
        is_current=0,
        version=1,
        evidence_json=ev_str,
        source_claim_ids_json=claims_str,
        evidence_ids_json=evidence_ids_str,
        profile_json=prof_str,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    try:
        async with db.begin_nested():
            db.add(entity)
            await db.flush()
    except IntegrityError:
        existing = await _get_entity_by_key(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
        )
        if existing is None:
            raise
        return existing
    return entity


async def upsert_relationship_proposal(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_key: str,
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
    relationship_type: str = "INFERRED",
    join_sql: Optional[str] = None,
    join_type: str = "INNER",
    confidence_score: float = 0.0,
    reason: Optional[str] = None,
    governance_state: str = GovernanceState.PENDING_CLARIFICATION.value,
    approval_status: str = ApprovalStatus.PENDING_REVIEW.value,
    evidence_json: Optional[Dict[str, Any] | str] = None,
    source_claim_ids_json: Optional[List[str] | str] = None,
    validation_json: Optional[Dict[str, Any] | str] = None,
    relationship_semantics_json: Optional[Dict[str, Any] | str] = None,
    policy_version: Optional[str] = None,
) -> KBKnowledgeRelationship:
    """
    Deterministic upsert of a staged relationship proposal.
    Matches by (company_code, connection_id, run_id, record_key).
    Will NOT overwrite rows already approved or rejected by human review.
    """
    existing = await _get_relationship_by_key(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
    )

    ev_str = safe_json_dumps(evidence_json)
    claims_str = safe_json_dumps(source_claim_ids_json)
    val_str = safe_json_dumps(validation_json)
    sem_str = safe_json_dumps(relationship_semantics_json)

    if existing:
        if existing.approval_status in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value):
            return existing

        existing.left_table = left_table
        existing.left_column = left_column
        existing.right_table = right_table
        existing.right_column = right_column
        existing.relationship_type = relationship_type
        existing.join_sql = join_sql or existing.join_sql
        existing.join_type = join_type
        existing.confidence_score = confidence_score
        existing.reason = reason or existing.reason
        existing.governance_state = governance_state
        existing.evidence_json = ev_str or existing.evidence_json
        existing.source_claim_ids_json = claims_str or existing.source_claim_ids_json
        existing.validation_json = val_str or existing.validation_json
        existing.relationship_semantics_json = sem_str or existing.relationship_semantics_json
        existing.policy_version = policy_version or existing.policy_version
        existing.updated_at = utcnow()
        await db.flush()
        return existing

    rel = KBKnowledgeRelationship(
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
        left_table=left_table,
        left_column=left_column,
        right_table=right_table,
        right_column=right_column,
        relationship_type=relationship_type,
        join_sql=join_sql,
        join_type=join_type,
        confidence_score=confidence_score,
        reason=reason,
        is_recommended=1,
        approval_status=approval_status,
        governance_state=governance_state,
        is_current=0,
        version=1,
        evidence_json=ev_str,
        source_claim_ids_json=claims_str,
        validation_json=val_str,
        relationship_semantics_json=sem_str,
        policy_version=policy_version,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    try:
        async with db.begin_nested():
            db.add(rel)
            await db.flush()
    except IntegrityError:
        existing = await _get_relationship_by_key(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
        )
        if existing is None:
            raise
        return existing
    return rel


async def bulk_upsert_relationship_proposals(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    proposals: List[Dict[str, Any]],
    batch_size: int = 500,
    commit_each_batch: bool = False,
    max_write_attempts: int = 3,
) -> List[KBKnowledgeRelationship]:
    """
    Bulk batch upsert of staged relationship proposals.

    Mirrors ``bulk_upsert_entity_proposals``: one SELECT per batch, one flush,
    optional per-batch commit with MySQL deadlock retry.
    """
    if not proposals:
        return []

    deduplicated: Dict[str, Dict[str, Any]] = {}
    for proposal in proposals:
        deduplicated[proposal["record_key"]] = proposal
    proposals = list(deduplicated.values())
    results: List[KBKnowledgeRelationship] = []
    now_dt = utcnow()

    for i in range(0, len(proposals), batch_size):
        chunk = proposals[i : i + batch_size]
        attempts = max(1, max_write_attempts if commit_each_batch else 1)

        for attempt in range(1, attempts + 1):
            chunk_results: List[KBKnowledgeRelationship] = []
            try:
                keys = [p["record_key"] for p in chunk]
                stmt = select(KBKnowledgeRelationship).where(
                    KBKnowledgeRelationship.company_code == company_code,
                    KBKnowledgeRelationship.connection_id == connection_id,
                    KBKnowledgeRelationship.run_id == run_id,
                    KBKnowledgeRelationship.record_key.in_(keys),
                )
                existing_rows = (await db.execute(stmt)).scalars().all()
                existing_map = {row.record_key: row for row in existing_rows}
                to_add: List[KBKnowledgeRelationship] = []

                for proposal in chunk:
                    record_key = proposal["record_key"]
                    ev_str = safe_json_dumps(proposal.get("evidence_json"))
                    claims_str = safe_json_dumps(proposal.get("source_claim_ids_json"))
                    val_str = safe_json_dumps(proposal.get("validation_json"))
                    sem_str = safe_json_dumps(proposal.get("relationship_semantics_json"))
                    existing = existing_map.get(record_key)

                    if existing:
                        if existing.approval_status in (
                            ApprovalStatus.APPROVED.value,
                            ApprovalStatus.REJECTED.value,
                        ):
                            chunk_results.append(existing)
                            continue

                        existing.left_table = proposal["left_table"]
                        existing.left_column = proposal["left_column"]
                        existing.right_table = proposal["right_table"]
                        existing.right_column = proposal["right_column"]
                        existing.relationship_type = proposal.get("relationship_type", "INFERRED")
                        existing.join_sql = proposal.get("join_sql") or existing.join_sql
                        existing.join_type = proposal.get("join_type", existing.join_type or "INNER")
                        existing.confidence_score = float(
                            proposal.get("confidence_score", existing.confidence_score or 0.0)
                        )
                        existing.reason = proposal.get("reason") or existing.reason
                        existing.governance_state = proposal.get(
                            "governance_state",
                            existing.governance_state,
                        )
                        if proposal.get("approval_status") is not None:
                            existing.approval_status = proposal["approval_status"]
                        existing.evidence_json = ev_str or existing.evidence_json
                        existing.source_claim_ids_json = claims_str or existing.source_claim_ids_json
                        existing.validation_json = val_str or existing.validation_json
                        existing.relationship_semantics_json = sem_str or existing.relationship_semantics_json
                        existing.policy_version = proposal.get("policy_version") or existing.policy_version
                        existing.updated_at = now_dt
                        chunk_results.append(existing)
                        continue

                    rel = KBKnowledgeRelationship(
                        company_code=company_code,
                        connection_id=connection_id,
                        run_id=run_id,
                        record_key=record_key,
                        left_table=proposal["left_table"],
                        left_column=proposal["left_column"],
                        right_table=proposal["right_table"],
                        right_column=proposal["right_column"],
                        relationship_type=proposal.get("relationship_type", "INFERRED"),
                        join_sql=proposal.get("join_sql"),
                        join_type=proposal.get("join_type", "INNER"),
                        confidence_score=float(proposal.get("confidence_score", 0.0)),
                        reason=proposal.get("reason"),
                        is_recommended=1,
                        approval_status=proposal.get(
                            "approval_status",
                            ApprovalStatus.PENDING_REVIEW.value,
                        ),
                        governance_state=proposal.get(
                            "governance_state",
                            GovernanceState.PENDING_CLARIFICATION.value,
                        ),
                        is_current=0,
                        version=1,
                        evidence_json=ev_str,
                        source_claim_ids_json=claims_str,
                        validation_json=val_str,
                        relationship_semantics_json=sem_str,
                        policy_version=proposal.get("policy_version"),
                        created_at=now_dt,
                        updated_at=now_dt,
                    )
                    to_add.append(rel)
                    chunk_results.append(rel)

                if to_add:
                    db.add_all(to_add)

                await db.flush()
                if commit_each_batch:
                    await db.commit()
                results.extend(chunk_results)
                break
            except (IntegrityError, OperationalError) as exc:
                error_code = _database_error_code(exc)
                if not commit_each_batch or error_code not in _MYSQL_RETRYABLE_WRITE_ERRORS:
                    raise
                await db.rollback()
                if attempt >= attempts:
                    raise
                delay_seconds = 0.5 * (2 ** (attempt - 1))
                logger.warning(
                    "Retrying KB relationship batch after MySQL write conflict "
                    "run_id=%s connection_id=%s batch_start=%s error_code=%s attempt=%s/%s",
                    run_id,
                    connection_id,
                    i,
                    error_code,
                    attempt,
                    attempts,
                )
                await asyncio.sleep(delay_seconds)

    return results


async def bulk_stage_relationship_bundle(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    claims: List[Dict[str, Any]],
    relationships: List[Dict[str, Any]],
    batch_size: int = 500,
    commit_each_batch: bool = True,
) -> Dict[str, KBKnowledgeRelationship]:
    """
    Stage relationship claims and proposals in bulk, then link claims to rows.

    Returns a map of relationship ``record_key`` → staged ``KBKnowledgeRelationship``.
    """
    from knowledge_base.governance import claim_service

    if not claims and not relationships:
        return {}

    scoped_claims = [
        {
            **claim,
            "company_code": company_code,
            "connection_id": connection_id,
            "run_id": run_id,
        }
        for claim in claims
    ]
    await claim_service.bulk_upsert_claims(
        db,
        scoped_claims,
        batch_size=batch_size,
        commit_each_batch=commit_each_batch,
    )

    rel_rows = await bulk_upsert_relationship_proposals(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        proposals=relationships,
        batch_size=batch_size,
        commit_each_batch=commit_each_batch,
    )
    rel_by_key = {row.record_key: row for row in rel_rows if row.record_key}

    links = []
    for claim in claims:
        claim_id = claim.get("claim_id")
        subject_key = claim.get("subject_key")
        rel = rel_by_key.get(subject_key)
        if claim_id and rel and rel.id is not None:
            links.append({
                "claim_id": claim_id,
                "linked_kind": "relationship",
                "linked_id": rel.id,
            })

    if links:
        await claim_service.bulk_link_claims_to_records(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            links=links,
            commit_each_batch=commit_each_batch,
        )

    return rel_by_key


async def list_b1_relationships(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> List[KBKnowledgeRelationship]:
    """
    Returns only publishable / valid relationships for Segment B1 graph handoff.
    Excludes pending_clarification, invalid, rejected, stale, and unresolved rows.
    """
    stmt = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        KBKnowledgeRelationship.run_id == run_id,
        KBKnowledgeRelationship.governance_state.in_([
            GovernanceState.PENDING_APPROVAL.value,
            GovernanceState.APPROVED.value,
        ]),
        KBKnowledgeRelationship.approval_status != ApprovalStatus.REJECTED.value,
    )
    result = await db.execute(stmt)
    relationships = list(result.scalars().all())
    safe_for_b1 = []
    for relationship in relationships:
        validation = safe_json_loads(relationship.validation_json, default={}) or {}
        if not isinstance(validation.get("flags"), dict):
            continue
        flags = extract_flags(validation)
        gate1_touched = (
            relationship.relationship_type in {"USER_CONFIRMED", "USER_PROVIDED"}
            or bool(validation.get("approved_by_user"))
        )
        if flags.structural_valid and flags.semantic_valid and (
            not gate1_touched or flags.approved
        ):
            safe_for_b1.append(relationship)
    return safe_for_b1


async def _apply_staging_innodb_lock_wait(
    db: AsyncSession,
    *,
    seconds: int = _STAGING_INNODB_LOCK_WAIT_SECONDS,
) -> None:
    from sqlalchemy import text

    await db.execute(text(f"SET SESSION innodb_lock_wait_timeout = {int(seconds)}"))


async def _bulk_upsert_entity_chunk(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    chunk: List[Dict[str, Any]],
    now_dt,
) -> List[KBKnowledgeEntity]:
    keys = [p["record_key"] for p in chunk]
    stmt = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
        KBKnowledgeEntity.record_key.in_(keys),
    )
    existing_rows = (await db.execute(stmt)).scalars().all()
    existing_map = {row.record_key: row for row in existing_rows}
    to_add: List[KBKnowledgeEntity] = []
    chunk_results: List[KBKnowledgeEntity] = []

    for proposal in chunk:
        record_key = proposal["record_key"]
        evidence = safe_json_dumps(proposal.get("evidence_json"))
        claims = safe_json_dumps(proposal.get("source_claim_ids_json"))
        evidence_ids = safe_json_dumps(proposal.get("evidence_ids_json"))
        profile = safe_json_dumps(proposal.get("profile_json"))
        data_type = proposal.get("data_type")
        clean_data_type = data_type[:64] if data_type else None
        existing = existing_map.get(record_key)

        if existing:
            if existing.approval_status not in (
                ApprovalStatus.APPROVED.value,
                ApprovalStatus.REJECTED.value,
            ):
                existing.entity_type = proposal["entity_type"]
                existing.table_name = proposal["table_name"]
                existing.column_name = proposal.get("column_name")
                existing.business_name = proposal.get("business_name") or existing.business_name
                existing.technical_description = (
                    proposal.get("technical_description") or existing.technical_description
                )
                existing.source_description = (
                    proposal.get("source_description") or existing.source_description
                )
                existing.ai_proposed_description = (
                    proposal.get("ai_proposed_description") or existing.ai_proposed_description
                )
                existing.ai_description = (
                    proposal.get("ai_proposed_description") or existing.ai_description
                )
                existing.business_description = (
                    proposal.get("business_description") or existing.business_description
                )
                existing.description_source = (
                    proposal.get("description_source") or existing.description_source
                )
                if proposal.get("description_confidence") is not None:
                    existing.description_confidence = proposal["description_confidence"]
                existing.data_type = clean_data_type or existing.data_type
                existing.is_primary_key = 1 if proposal.get("is_primary_key") else 0
                existing.pk_source = proposal.get("pk_source") or existing.pk_source
                existing.is_sensitive = 1 if proposal.get("is_sensitive") else 0
                existing.is_categorical = 1 if proposal.get("is_categorical") else 0
                existing.categorical_values = (
                    proposal.get("categorical_values") or existing.categorical_values
                )
                existing.governance_state = proposal.get(
                    "governance_state",
                    GovernanceState.PENDING_APPROVAL.value,
                )
                existing.evidence_json = evidence or existing.evidence_json
                existing.source_claim_ids_json = claims or existing.source_claim_ids_json
                existing.evidence_ids_json = evidence_ids or existing.evidence_ids_json
                existing.profile_json = profile or existing.profile_json
                existing.updated_at = now_dt
            chunk_results.append(existing)
            continue

        entity = KBKnowledgeEntity(
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
            entity_type=proposal["entity_type"],
            table_name=proposal["table_name"],
            column_name=proposal.get("column_name"),
            business_name=proposal.get("business_name"),
            technical_description=proposal.get("technical_description"),
            source_description=proposal.get("source_description"),
            ai_description=proposal.get("ai_proposed_description"),
            ai_proposed_description=proposal.get("ai_proposed_description"),
            business_description=proposal.get("business_description"),
            description_source=proposal.get("description_source"),
            description_confidence=proposal.get("description_confidence"),
            data_type=clean_data_type,
            is_primary_key=1 if proposal.get("is_primary_key") else 0,
            pk_source=proposal.get("pk_source", "ddl"),
            is_recommended=1,
            is_sensitive=1 if proposal.get("is_sensitive") else 0,
            is_categorical=1 if proposal.get("is_categorical") else 0,
            categorical_values=proposal.get("categorical_values"),
            approval_status=proposal.get("approval_status", ApprovalStatus.PENDING_REVIEW.value),
            governance_state=proposal.get("governance_state", GovernanceState.PENDING_APPROVAL.value),
            is_current=0,
            version=1,
            evidence_json=evidence,
            source_claim_ids_json=claims,
            evidence_ids_json=evidence_ids,
            profile_json=profile,
            created_at=now_dt,
            updated_at=now_dt,
        )
        to_add.append(entity)
        chunk_results.append(entity)

    if to_add:
        db.add_all(to_add)
    await db.flush()
    return chunk_results


async def bulk_upsert_entity_proposals(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    proposals: List[Dict[str, Any]],
    batch_size: int = 500,
    commit_each_batch: bool = False,
    max_write_attempts: int = 5,
    isolated_batch_sessions: bool = True,
) -> List[KBKnowledgeEntity]:
    """
    Bulk batch upsert of staged entity proposals (tables and columns).

    When ``commit_each_batch`` is enabled, each batch is a short independent
    transaction and retryable MySQL lock/deadlock conflicts are retried.
    With ``isolated_batch_sessions`` (default), batches use a fresh DB session
    so Segment A's long-lived worker session cannot pin row locks across commits.
    """
    if not proposals:
        return []

    deduplicated: Dict[str, Dict[str, Any]] = {}
    for proposal in proposals:
        deduplicated[proposal["record_key"]] = proposal

    proposals = list(deduplicated.values())
    results: List[KBKnowledgeEntity] = []
    now_dt = utcnow()

    async def _commit_entity_chunk(chunk: List[Dict[str, Any]]) -> List[KBKnowledgeEntity]:
        if commit_each_batch and isolated_batch_sessions:
            from config.database import db_manager

            if db_manager.SessionLocal is None:
                await db_manager.initialize_connection()
            async with db_manager.SessionLocal() as batch_db:
                await _apply_staging_innodb_lock_wait(batch_db)
                chunk_results = await _bulk_upsert_entity_chunk(
                    batch_db,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    chunk=chunk,
                    now_dt=now_dt,
                )
                await batch_db.commit()
                return chunk_results

        chunk_results = await _bulk_upsert_entity_chunk(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            chunk=chunk,
            now_dt=now_dt,
        )
        if commit_each_batch:
            await db.commit()
        return chunk_results

    for i in range(0, len(proposals), batch_size):
        chunk = proposals[i : i + batch_size]
        attempts = max(1, max_write_attempts if commit_each_batch else 1)

        for attempt in range(1, attempts + 1):
            try:
                chunk_results = await _commit_entity_chunk(chunk)
                results.extend(chunk_results)
                break
            except (IntegrityError, OperationalError) as exc:
                error_code = _database_error_code(exc)
                if commit_each_batch and not isolated_batch_sessions:
                    await db.rollback()
                if not commit_each_batch or error_code not in _MYSQL_RETRYABLE_WRITE_ERRORS:
                    raise
                if attempt >= attempts:
                    raise
                delay_seconds = min(8.0, 0.5 * (2 ** (attempt - 1)))
                logger.warning(
                    "Retrying KB entity batch after MySQL write conflict "
                    "run_id=%s connection_id=%s batch_start=%s error_code=%s attempt=%s/%s",
                    run_id,
                    connection_id,
                    i,
                    error_code,
                    attempt,
                    attempts,
                )
                await asyncio.sleep(delay_seconds)

    return results


async def upsert_rule_proposal(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_key: str,
    rule_type: str,
    rule_name: str,
    target_table: Optional[str] = None,
    target_column: Optional[str] = None,
    governance_state: str = GovernanceState.PENDING_CLARIFICATION.value,
    approval_status: str = ApprovalStatus.PENDING_REVIEW.value,
    source_claim_ids: Optional[List[str]] = None,
    validation_json: Optional[Dict[str, Any] | str] = None,
    dependency_keys_json: Optional[List[str] | str] = None,
    evidence_json: Optional[Dict[str, Any] | str] = None,
    formula_sql: Optional[str] = None,
    aggregation: Optional[str] = None,
    null_handling: Optional[str] = None,
    synonyms: Optional[List[str]] = None,
    base_entity: Optional[str] = None,
    entity_grain: Optional[str] = None,
    valid_dimensions: Optional[List[str]] = None,
    default_filters: Optional[List[Dict[str, Any]]] = None,
    exclusions: Optional[List[Dict[str, Any]]] = None,
    time_field: Optional[str] = None,
    time_basis: Optional[str] = None,
    currency: Optional[str] = None,
    unit: Optional[str] = None,
    duplicate_handling: Optional[str] = None,
    definition_owner: Optional[str] = None,
    validation_cases: Optional[List[Dict[str, Any]]] = None,
    description: Optional[str] = None,
    business_context: Optional[str] = None,
) -> KBKnowledgeRule:
    """
    Deterministic upsert of a staged rule proposal.
    Matches by (company_code, connection_id, run_id, record_key).
    Will NOT overwrite rows already approved or rejected by human review.
    Merges source_claim_ids on retry.
    """
    existing = await _get_rule_by_key(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
    )

    ev_str = safe_json_dumps(evidence_json)
    val_str = safe_json_dumps(validation_json)
    dep_str = safe_json_dumps(dependency_keys_json)

    desc = description
    b_ctx = business_context
    ev_desc, ev_ctx = extract_text_fields_from_evidence(evidence_json)
    if not desc:
        desc = ev_desc
    if not b_ctx:
        b_ctx = ev_ctx

    if existing:
        if (
            existing.approval_status in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value)
            or existing.governance_state in (GovernanceState.APPROVED.value, GovernanceState.REJECTED.value)
        ):
            return existing

        existing_claims = safe_json_loads(existing.source_claim_ids_json)
        if not isinstance(existing_claims, list):
            existing_claims = []
        new_claims = source_claim_ids if isinstance(source_claim_ids, list) else []
        merged_claims = list(dict.fromkeys(existing_claims + new_claims))
        claims_str = safe_json_dumps(merged_claims) if merged_claims else existing.source_claim_ids_json

        existing.rule_type = rule_type
        existing.rule_name = rule_name
        existing.target_table = target_table or existing.target_table
        existing.target_column = target_column or existing.target_column
        existing.governance_state = governance_state
        existing.approval_status = approval_status
        existing.formula_sql = formula_sql or existing.formula_sql
        existing.aggregation = aggregation or existing.aggregation
        existing.null_handling = null_handling or existing.null_handling
        existing.synonyms_json = safe_json_dumps(synonyms) if synonyms is not None else existing.synonyms_json
        existing.base_entity = base_entity or existing.base_entity
        existing.entity_grain = entity_grain or existing.entity_grain
        existing.valid_dimensions_json = safe_json_dumps(valid_dimensions) if valid_dimensions is not None else existing.valid_dimensions_json
        existing.default_filters_json = safe_json_dumps(default_filters) if default_filters is not None else existing.default_filters_json
        existing.exclusions_json = safe_json_dumps(exclusions) if exclusions is not None else existing.exclusions_json
        existing.time_field = time_field or existing.time_field
        existing.time_basis = time_basis or existing.time_basis
        existing.currency = currency or existing.currency
        existing.unit = unit or existing.unit
        existing.duplicate_handling = duplicate_handling or existing.duplicate_handling
        existing.definition_owner = definition_owner or existing.definition_owner
        existing.validation_cases_json = safe_json_dumps(validation_cases) if validation_cases is not None else existing.validation_cases_json
        existing.description = desc or existing.description
        existing.business_context = b_ctx or existing.business_context
        existing.evidence_json = ev_str or existing.evidence_json
        existing.source_claim_ids_json = claims_str
        existing.validation_json = val_str or existing.validation_json
        existing.dependency_keys_json = dep_str or existing.dependency_keys_json
        existing.updated_at = utcnow()
        await db.flush()
        return existing

    claims_str = safe_json_dumps(source_claim_ids)

    rule = KBKnowledgeRule(
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
        rule_type=rule_type,
        rule_name=rule_name,
        target_table=target_table,
        target_column=target_column,
        description=desc,
        business_context=b_ctx,
        formula_sql=formula_sql,
        aggregation=aggregation,
        null_handling=null_handling,
        synonyms_json=safe_json_dumps(synonyms) if synonyms is not None else None,
        base_entity=base_entity,
        entity_grain=entity_grain,
        valid_dimensions_json=safe_json_dumps(valid_dimensions) if valid_dimensions is not None else None,
        default_filters_json=safe_json_dumps(default_filters) if default_filters is not None else None,
        exclusions_json=safe_json_dumps(exclusions) if exclusions is not None else None,
        time_field=time_field,
        time_basis=time_basis,
        currency=currency,
        unit=unit,
        duplicate_handling=duplicate_handling,
        definition_owner=definition_owner,
        validation_cases_json=safe_json_dumps(validation_cases) if validation_cases is not None else None,
        is_recommended=1,
        approval_status=approval_status,
        governance_state=governance_state,
        is_current=0,
        version=1,
        evidence_json=ev_str,
        source_claim_ids_json=claims_str,
        validation_json=val_str,
        dependency_keys_json=dep_str,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    try:
        async with db.begin_nested():
            db.add(rule)
            await db.flush()
    except IntegrityError:
        existing = await _get_rule_by_key(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
        )
        if existing is None:
            raise
        return existing
    return rule


def _hydrate_rule_text_fields(proposal: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Prefer explicit proposal text, then nested agent evidence."""
    desc = proposal.get("description")
    b_ctx = proposal.get("business_context")
    ev_desc, ev_ctx = extract_text_fields_from_evidence(proposal.get("evidence_json"))
    if isinstance(desc, str):
        desc = desc.strip() or None
    if isinstance(b_ctx, str):
        b_ctx = b_ctx.strip() or None
    return desc or ev_desc, b_ctx or ev_ctx


async def bulk_upsert_rule_proposals(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    proposals: List[Dict[str, Any]],
    batch_size: int = 500,
    dedupe_audit: Optional[Dict[str, Any]] = None,
) -> List[KBKnowledgeRule]:
    """
    Bulk batch upsert of staged rule proposals.
    Processes proposals in batches of `batch_size` with a single SELECT per batch
    and a single flush, mirroring bulk_upsert_entity_proposals.

    Each proposal dict may contain:
      record_key, rule_type, rule_name, target_table, target_column,
      governance_state, approval_status, source_claim_ids,
      validation_json, dependency_keys_json, evidence_json,
      formula_sql, aggregation, null_handling, governed metric-definition fields,
      description, business_context.

    If ``dedupe_audit`` is provided it is filled with input/unique/dropped counts
    and one entry per collapsed duplicate ``record_key`` (survivor key).

    Returns the list of KBKnowledgeRule objects (existing + newly created).
    """
    if not proposals:
        if dedupe_audit is not None:
            dedupe_audit.update({
                "input_count": 0,
                "unique_count": 0,
                "dropped_count": 0,
                "collapsed_keys": [],
            })
        return []

    results: List[KBKnowledgeRule] = []
    now_dt = utcnow()
    input_count = len(proposals)
    collapsed_keys: List[Dict[str, Any]] = []

    for i in range(0, len(proposals), batch_size):
        chunk = proposals[i : i + batch_size]
        keys = [p["record_key"] for p in chunk]

        stmt = select(KBKnowledgeRule).where(
            KBKnowledgeRule.company_code == company_code,
            KBKnowledgeRule.connection_id == connection_id,
            KBKnowledgeRule.run_id == run_id,
            KBKnowledgeRule.record_key.in_(keys),
        )
        existing_rows = (await db.execute(stmt)).scalars().all()
        existing_map = {row.record_key: row for row in existing_rows}

        # Deduplicate proposals within chunk by record_key (merge source_claim_ids)
        deduped: Dict[str, Dict[str, Any]] = {}
        for p in chunk:
            rk = p["record_key"]
            if rk in deduped:
                existing_claims = deduped[rk].get("source_claim_ids")
                if not isinstance(existing_claims, list):
                    existing_claims = []
                new_claims = p.get("source_claim_ids")
                if isinstance(new_claims, list):
                    deduped[rk]["source_claim_ids"] = list(dict.fromkeys(existing_claims + new_claims))
                collapsed_keys.append({
                    "record_key": rk,
                    "survivor_record_key": rk,
                    "dropped": True,
                })
                logger.info(
                    "[RULE STAGING] Collapsed duplicate record_key=%s survivor=%s run_id=%s",
                    rk, rk, run_id,
                )
            else:
                deduped[rk] = p
        chunk = list(deduped.values())

        to_add: List[KBKnowledgeRule] = []

        for p in chunk:
            r_key = p["record_key"]
            ev_str = safe_json_dumps(p.get("evidence_json"))
            val_str = safe_json_dumps(p.get("validation_json"))
            dep_str = safe_json_dumps(p.get("dependency_keys_json"))
            desc, b_ctx = _hydrate_rule_text_fields(p)

            existing = existing_map.get(r_key)
            if existing:
                if (
                    existing.approval_status in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value)
                    or existing.governance_state in (GovernanceState.APPROVED.value, GovernanceState.REJECTED.value)
                ):
                    results.append(existing)
                    continue

                existing_claims = safe_json_loads(existing.source_claim_ids_json)
                if not isinstance(existing_claims, list):
                    existing_claims = []
                new_claims = p.get("source_claim_ids")
                if isinstance(new_claims, list):
                    merged_claims = list(dict.fromkeys(existing_claims + new_claims))
                else:
                    merged_claims = existing_claims
                claims_str = safe_json_dumps(merged_claims) if merged_claims else existing.source_claim_ids_json

                existing.rule_type = p["rule_type"]
                existing.rule_name = p["rule_name"]
                existing.target_table = p.get("target_table") or existing.target_table
                existing.target_column = p.get("target_column") or existing.target_column
                existing.governance_state = p.get("governance_state", existing.governance_state)
                existing.approval_status = p.get("approval_status", existing.approval_status)
                existing.formula_sql = p.get("formula_sql") or existing.formula_sql
                existing.aggregation = p.get("aggregation") or existing.aggregation
                existing.null_handling = p.get("null_handling") or existing.null_handling
                existing.synonyms_json = safe_json_dumps(p.get("synonyms")) if p.get("synonyms") is not None else existing.synonyms_json
                existing.base_entity = p.get("base_entity") or existing.base_entity
                existing.entity_grain = p.get("entity_grain") or existing.entity_grain
                existing.valid_dimensions_json = safe_json_dumps(p.get("valid_dimensions")) if p.get("valid_dimensions") is not None else existing.valid_dimensions_json
                existing.default_filters_json = safe_json_dumps(p.get("default_filters")) if p.get("default_filters") is not None else existing.default_filters_json
                existing.exclusions_json = safe_json_dumps(p.get("exclusions")) if p.get("exclusions") is not None else existing.exclusions_json
                existing.time_field = p.get("time_field") or existing.time_field
                existing.time_basis = p.get("time_basis") or existing.time_basis
                existing.currency = p.get("currency") or existing.currency
                existing.unit = p.get("unit") or existing.unit
                existing.duplicate_handling = p.get("duplicate_handling") or existing.duplicate_handling
                existing.definition_owner = p.get("definition_owner") or existing.definition_owner
                existing.validation_cases_json = safe_json_dumps(p.get("validation_cases")) if p.get("validation_cases") is not None else existing.validation_cases_json
                existing.description = desc or existing.description
                existing.business_context = b_ctx or existing.business_context
                existing.evidence_json = ev_str or existing.evidence_json
                existing.source_claim_ids_json = claims_str
                existing.validation_json = val_str or existing.validation_json
                existing.dependency_keys_json = dep_str or existing.dependency_keys_json
                existing.updated_at = now_dt
                results.append(existing)
            else:
                claims_str = safe_json_dumps(p.get("source_claim_ids"))
                rule = KBKnowledgeRule(
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    record_key=r_key,
                    rule_type=p["rule_type"],
                    rule_name=p["rule_name"],
                    target_table=p.get("target_table"),
                    target_column=p.get("target_column"),
                    description=desc,
                    business_context=b_ctx,
                    formula_sql=p.get("formula_sql"),
                    aggregation=p.get("aggregation"),
                    null_handling=p.get("null_handling"),
                    synonyms_json=safe_json_dumps(p.get("synonyms")) if p.get("synonyms") is not None else None,
                    base_entity=p.get("base_entity"),
                    entity_grain=p.get("entity_grain"),
                    valid_dimensions_json=safe_json_dumps(p.get("valid_dimensions")) if p.get("valid_dimensions") is not None else None,
                    default_filters_json=safe_json_dumps(p.get("default_filters")) if p.get("default_filters") is not None else None,
                    exclusions_json=safe_json_dumps(p.get("exclusions")) if p.get("exclusions") is not None else None,
                    time_field=p.get("time_field"),
                    time_basis=p.get("time_basis"),
                    currency=p.get("currency"),
                    unit=p.get("unit"),
                    duplicate_handling=p.get("duplicate_handling"),
                    definition_owner=p.get("definition_owner"),
                    validation_cases_json=safe_json_dumps(p.get("validation_cases")) if p.get("validation_cases") is not None else None,
                    is_recommended=1,
                    approval_status=p.get("approval_status", ApprovalStatus.PENDING_REVIEW.value),
                    governance_state=p.get("governance_state", GovernanceState.PENDING_CLARIFICATION.value),
                    is_current=0,
                    version=1,
                    evidence_json=ev_str,
                    source_claim_ids_json=claims_str,
                    validation_json=val_str,
                    dependency_keys_json=dep_str,
                    created_at=now_dt,
                    updated_at=now_dt,
                )
                to_add.append(rule)
                results.append(rule)

        if to_add:
            db.add_all(to_add)

        await db.flush()

    unique_count = input_count - len(collapsed_keys)
    if dedupe_audit is not None:
        dedupe_audit.update({
            "input_count": input_count,
            "unique_count": unique_count,
            "dropped_count": len(collapsed_keys),
            "collapsed_keys": collapsed_keys,
        })
    if collapsed_keys:
        logger.info(
            "[RULE STAGING] record_key dedupe run_id=%s input=%d unique=%d dropped=%d",
            run_id, input_count, unique_count, len(collapsed_keys),
        )

    return results


async def list_safe_profiles(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> List[Dict[str, Any]]:
    """
    Fetch KBKnowledgeEntity rows where entity_type = "column" and governance_state/approval_status != "rejected".
    Safely parse and return non-empty profile_json dicts. Skip null/empty profiles.
    """
    stmt = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
        KBKnowledgeEntity.entity_type == "column",
        KBKnowledgeEntity.governance_state != GovernanceState.REJECTED.value,
        KBKnowledgeEntity.approval_status != ApprovalStatus.REJECTED.value,
    )
    result = await db.execute(stmt)
    entities = result.scalars().all()

    profiles: List[Dict[str, Any]] = []
    for entity in entities:
        if entity.profile_json:
            parsed = safe_json_loads(entity.profile_json)
            if isinstance(parsed, dict) and parsed:
                profiles.append(parsed)
    return profiles


async def list_rule_proposals(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    rule_types: Optional[List[str]] = None,
) -> List[KBKnowledgeRule]:
    """
    Fetch staged KBKnowledgeRule rows scoped by run, optionally filtered by a list of rule_types.
    """
    stmt = select(KBKnowledgeRule).where(
        KBKnowledgeRule.company_code == company_code,
        KBKnowledgeRule.connection_id == connection_id,
        KBKnowledgeRule.run_id == run_id,
    )
    if rule_types:
        stmt = stmt.where(KBKnowledgeRule.rule_type.in_(rule_types))
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_staged_entities(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> List[KBKnowledgeEntity]:
    """
    Fetch all staged KBKnowledgeEntity rows scoped by run.
    """
    stmt = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_staged_relationships(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> List[KBKnowledgeRelationship]:
    """
    Fetch all staged KBKnowledgeRelationship rows scoped by run.
    """
    stmt = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        KBKnowledgeRelationship.run_id == run_id,
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# HITL Governance Bridge
# ---------------------------------------------------------------------------

#: Sentinel run_id used when a record enters staging from the legacy HITL
#: direct-write endpoints rather than from a governed pipeline run.
HITL_DIRECT_RUN_ID = "hitl_direct"

#: Sentinel connection_id used for HITL-originated records that have no
#: DDL connection context.
HITL_DIRECT_CONNECTION_ID = 0


async def stage_hitl_record(
    db: AsyncSession,
    *,
    agent: str,
    body: dict,
    company_code: str,
    record_id: str,
) -> Optional[Any]:
    """
    Route a HITL direct-write payload into the appropriate governed staging table.

    Mapping:
      agent1  → KBKnowledgeEntity  (entity_type="table")
      agent2  → KBKnowledgeEntity  (entity_type="column")
      agent3  → KBKnowledgeRelationship
      agent4  → KBKnowledgeRule    (rule_type="constraint")
      agent5  → KBKnowledgeRule    (rule_type="metric")
      agent6  → KBKnowledgeRule    (rule_type="derived_logic")
      agent7  → KBKnowledgeRule    (rule_type="business_rule")
      agent8  → KBKnowledgeRule    (rule_type="role_mapping")
      agent9  → KBKnowledgeRule    (rule_type="flow")
      agent10 → KBKnowledgeRule    (rule_type="kpi")

    All records receive run_id=HITL_DIRECT_RUN_ID and are stored with
    governance_state=PENDING_APPROVAL and approval_status=PENDING_REVIEW,
    enforcing that they go through Gate 2 / Final Review before publication.

    Returns the staged ORM object, or None if the agent is unmapped.
    """
    run_id = HITL_DIRECT_RUN_ID
    connection_id = HITL_DIRECT_CONNECTION_ID
    record_key = record_id

    # ── agent1: table entity ─────────────────────────────────────────────────
    if agent == "agent1":
        return await upsert_entity_proposal(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
            entity_type="table",
            table_name=body.get("tablename", record_id),
            business_name=body.get("business_purpose"),
            source_description=body.get("business_purpose"),
            is_primary_key=False,
            pk_source=body.get("pk_source", "hitl"),
            governance_state=GovernanceState.PENDING_APPROVAL.value,
            approval_status=ApprovalStatus.PENDING_REVIEW.value,
            evidence_json={
                "primarykey": body.get("primarykey", []),
                "foreignkeys": body.get("foreignkeys", []),
                "tabletype": body.get("tabletype"),
                "hasstatuscolumn": body.get("hasstatuscolumn"),
                "hastimecolumns": body.get("hastimecolumns"),
                "confidence": body.get("confidence"),
                "source": "hitl_direct",
            },
        )

    # ── agent2: column entity ────────────────────────────────────────────────
    if agent == "agent2":
        return await upsert_entity_proposal(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
            entity_type="column",
            table_name=body.get("table", ""),
            column_name=body.get("column"),
            data_type=body.get("datatype"),
            governance_state=GovernanceState.PENDING_APPROVAL.value,
            approval_status=ApprovalStatus.PENDING_REVIEW.value,
            evidence_json={
                "role": body.get("role"),
                "aggregation": body.get("aggregation"),
                "nullable": body.get("nullable"),
                "nullhandling": body.get("nullhandling"),
                "confidence": body.get("confidence"),
                "source": "hitl_direct",
            },
        )

    # ── agent3: relationship ─────────────────────────────────────────────────
    if agent == "agent3":
        return await upsert_relationship_proposal(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=record_key,
            left_table=body.get("left_table", ""),
            left_column=body.get("left_column", ""),
            right_table=body.get("right_table", ""),
            right_column=body.get("right_column", ""),
            relationship_type=body.get("edgetype") or body.get("jointype") or "INFERRED",
            join_sql=body.get("joinsql"),
            join_type=body.get("jointype", "INNER"),
            confidence_score=float(body.get("confidence", 0.7)),
            reason=body.get("origin"),
            governance_state=GovernanceState.PENDING_CLARIFICATION.value,
            approval_status=ApprovalStatus.PENDING_REVIEW.value,
            evidence_json={"source": "hitl_direct", "nullable": body.get("nullable")},
        )

    # ── agents 4–10: rule proposals ──────────────────────────────────────────
    _AGENT_RULE_TYPE = {
        "agent4": "constraint",
        "agent5": "metric",
        "agent6": "derived_logic",
        "agent7": "business_rule",
        "agent8": "role_mapping",
        "agent9": "flow",
        "agent10": "kpi",
    }
    rule_type = _AGENT_RULE_TYPE.get(agent)
    if rule_type is None:
        return None

    # Derive rule_name from whichever field the agent uses as its primary name
    _name_fields = [
        "metric_name",   # agent5
        "kpi_name",      # agent10
        "flow_name",     # agent9
        "role_name",     # agent8
        "rule_id",       # agent7
        "logic_id",      # agent6
        "description",   # fallback for agent4
    ]
    rule_name = next(
        (str(body[f]) for f in _name_fields if body.get(f)),
        record_id,
    )

    return await upsert_rule_proposal(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key=record_key,
        rule_type=rule_type,
        rule_name=rule_name,
        target_table=body.get("table") or (body.get("affected_tables") or [None])[0],
        target_column=body.get("column") or body.get("column_id"),
        formula_sql=(
            body.get("sql_fragment")
            or body.get("formula")
            or body.get("sql_case_when")
            or body.get("sql_hint")
        ),
        aggregation=body.get("aggregation"),
        null_handling=body.get("null_handling") or body.get("nullhandling"),
        description=body.get("description"),
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        evidence_json={k: v for k, v in body.items() if k not in ("embedding_text",)},
    )


async def stage_hitl_entity_reject(
    db: AsyncSession,
    *,
    agent: str,
    record_key: str,
    company_code: str,
) -> bool:
    """
    Mark a previously staged HITL record as rejected when it is deleted via the
    legacy /hitl endpoint. Returns True if a staging row was found and updated.
    """
    run_id = HITL_DIRECT_RUN_ID
    connection_id = HITL_DIRECT_CONNECTION_ID

    if agent == "agent1":
        row = await _get_entity_by_key(
            db, company_code=company_code, connection_id=connection_id,
            run_id=run_id, record_key=record_key,
        )
        if row:
            row.approval_status = ApprovalStatus.REJECTED.value
            row.governance_state = GovernanceState.REJECTED.value
            row.updated_at = utcnow()
            await db.flush()
            return True

    elif agent == "agent2":
        row = await _get_entity_by_key(
            db, company_code=company_code, connection_id=connection_id,
            run_id=run_id, record_key=record_key,
        )
        if row:
            row.approval_status = ApprovalStatus.REJECTED.value
            row.governance_state = GovernanceState.REJECTED.value
            row.updated_at = utcnow()
            await db.flush()
            return True

    elif agent == "agent3":
        row = await _get_relationship_by_key(
            db, company_code=company_code, connection_id=connection_id,
            run_id=run_id, record_key=record_key,
        )
        if row:
            row.approval_status = ApprovalStatus.REJECTED.value
            row.governance_state = GovernanceState.REJECTED.value
            row.updated_at = utcnow()
            await db.flush()
            return True

    else:
        row = await _get_rule_by_key(
            db, company_code=company_code, connection_id=connection_id,
            run_id=run_id, record_key=record_key,
        )
        if row:
            row.approval_status = ApprovalStatus.REJECTED.value
            row.governance_state = GovernanceState.REJECTED.value
            row.updated_at = utcnow()
            await db.flush()
            return True

    return False
