"""
Governed Claim Service for the KB Pipeline.

Manages auditable knowledge claims (schema, profile, document, agent proposals, user answers).
Claims are persisted before acceptance, rejection, or staging proposals.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models import KBKnowledgeClaim
from knowledge_base.governance.constants import (
    ClaimSourceKind,
    ClaimValidationStatus,
)
from knowledge_base.governance.utils import (
    utcnow,
    safe_json_dumps,
    safe_json_loads,
)

logger = logging.getLogger(__name__)

_MYSQL_RETRYABLE_WRITE_ERRORS = {1062, 1205, 1213}


def _database_error_code(exc: Exception) -> Optional[int]:
    original = getattr(exc, "orig", None)
    args = getattr(original, "args", ())
    if not args:
        return None
    try:
        return int(args[0])
    except (TypeError, ValueError):
        return None


async def upsert_claim(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    claim_id: str,
    claim_type: str,
    subject_key: str,
    source_kind: str,
    claim_text: str,
    source_excerpt: Optional[str] = None,
    source_doc_hash: Optional[str] = None,
    source_locator_json: Optional[Dict[str, Any] | str] = None,
    normalized_json: Optional[Dict[str, Any] | str] = None,
    validation_status: str = ClaimValidationStatus.UNVALIDATED.value,
    validation_json: Optional[Dict[str, Any] | str] = None,
    linked_kind: Optional[str] = None,
    linked_id: Optional[int] = None,
) -> KBKnowledgeClaim:
    """
    Persist or update an auditable KB claim.
    Matches by (company_code, connection_id, run_id, claim_id).
    """
    stmt = select(KBKnowledgeClaim).where(
        KBKnowledgeClaim.company_code == company_code,
        KBKnowledgeClaim.connection_id == connection_id,
        KBKnowledgeClaim.run_id == run_id,
        KBKnowledgeClaim.claim_id == claim_id,
    )
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    loc_str = safe_json_dumps(source_locator_json)
    norm_str = safe_json_dumps(normalized_json)
    val_str = safe_json_dumps(validation_json)

    if existing:
        existing.claim_type = claim_type
        existing.subject_key = subject_key
        existing.source_kind = source_kind
        existing.claim_text = claim_text
        existing.source_excerpt = source_excerpt or existing.source_excerpt
        existing.source_doc_hash = source_doc_hash or existing.source_doc_hash
        existing.source_locator_json = loc_str or existing.source_locator_json
        existing.normalized_json = norm_str or existing.normalized_json
        existing.validation_status = validation_status
        existing.validation_json = val_str or existing.validation_json
        if linked_kind is not None:
            existing.linked_kind = linked_kind
        if linked_id is not None:
            existing.linked_id = linked_id
        existing.updated_at = utcnow()
        await db.flush()
        return existing

    claim = KBKnowledgeClaim(
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        claim_id=claim_id,
        claim_type=claim_type,
        subject_key=subject_key,
        source_kind=source_kind,
        claim_text=claim_text,
        source_excerpt=source_excerpt,
        source_doc_hash=source_doc_hash,
        source_locator_json=loc_str,
        normalized_json=norm_str,
        validation_status=validation_status,
        validation_json=val_str,
        linked_kind=linked_kind,
        linked_id=linked_id,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(claim)
    await db.flush()
    return claim


async def bulk_upsert_claims(
    db: AsyncSession,
    claims: List[Dict[str, Any]],
    *,
    batch_size: int = 500,
    commit_each_batch: bool = False,
    max_write_attempts: int = 3,
) -> List[KBKnowledgeClaim]:
    """Batch-upsert multiple claims with one SELECT + flush per batch."""
    if not claims:
        return []

    deduplicated: Dict[str, Dict[str, Any]] = {}
    for claim in claims:
        deduplicated[claim["claim_id"]] = claim
    claims = list(deduplicated.values())
    results: List[KBKnowledgeClaim] = []
    now_dt = utcnow()

    for i in range(0, len(claims), batch_size):
        chunk = claims[i : i + batch_size]
        attempts = max(1, max_write_attempts if commit_each_batch else 1)

        for attempt in range(1, attempts + 1):
            chunk_results: List[KBKnowledgeClaim] = []
            try:
                company_code = chunk[0]["company_code"]
                connection_id = chunk[0]["connection_id"]
                run_id = chunk[0]["run_id"]
                claim_ids = [c["claim_id"] for c in chunk]
                stmt = select(KBKnowledgeClaim).where(
                    KBKnowledgeClaim.company_code == company_code,
                    KBKnowledgeClaim.connection_id == connection_id,
                    KBKnowledgeClaim.run_id == run_id,
                    KBKnowledgeClaim.claim_id.in_(claim_ids),
                )
                existing_rows = (await db.execute(stmt)).scalars().all()
                existing_map = {row.claim_id: row for row in existing_rows}
                to_add: List[KBKnowledgeClaim] = []

                for claim in chunk:
                    claim_id = claim["claim_id"]
                    loc_str = safe_json_dumps(claim.get("source_locator_json"))
                    norm_str = safe_json_dumps(claim.get("normalized_json"))
                    val_str = safe_json_dumps(claim.get("validation_json"))
                    existing = existing_map.get(claim_id)

                    if existing:
                        existing.claim_type = claim["claim_type"]
                        existing.subject_key = claim["subject_key"]
                        existing.source_kind = claim["source_kind"]
                        existing.claim_text = claim["claim_text"]
                        existing.source_excerpt = claim.get("source_excerpt") or existing.source_excerpt
                        existing.source_doc_hash = claim.get("source_doc_hash") or existing.source_doc_hash
                        existing.source_locator_json = loc_str or existing.source_locator_json
                        existing.normalized_json = norm_str or existing.normalized_json
                        existing.validation_status = claim.get(
                            "validation_status",
                            existing.validation_status,
                        )
                        existing.validation_json = val_str or existing.validation_json
                        if claim.get("linked_kind") is not None:
                            existing.linked_kind = claim["linked_kind"]
                        if claim.get("linked_id") is not None:
                            existing.linked_id = claim["linked_id"]
                        existing.updated_at = now_dt
                        chunk_results.append(existing)
                        continue

                    row = KBKnowledgeClaim(
                        company_code=claim["company_code"],
                        connection_id=claim["connection_id"],
                        run_id=claim["run_id"],
                        claim_id=claim_id,
                        claim_type=claim["claim_type"],
                        subject_key=claim["subject_key"],
                        source_kind=claim["source_kind"],
                        claim_text=claim["claim_text"],
                        source_excerpt=claim.get("source_excerpt"),
                        source_doc_hash=claim.get("source_doc_hash"),
                        source_locator_json=loc_str,
                        normalized_json=norm_str,
                        validation_status=claim.get(
                            "validation_status",
                            ClaimValidationStatus.UNVALIDATED.value,
                        ),
                        validation_json=val_str,
                        linked_kind=claim.get("linked_kind"),
                        linked_id=claim.get("linked_id"),
                        created_at=now_dt,
                        updated_at=now_dt,
                    )
                    to_add.append(row)
                    chunk_results.append(row)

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
                    "Retrying KB claim batch after MySQL write conflict batch_start=%s error_code=%s attempt=%s/%s",
                    i,
                    error_code,
                    attempt,
                    attempts,
                )
                await asyncio.sleep(delay_seconds)

    return results


async def upsert_claims(
    db: AsyncSession,
    claims: List[Dict[str, Any]],
) -> int:
    """Backward-compatible wrapper around ``bulk_upsert_claims``."""
    rows = await bulk_upsert_claims(db, claims)
    return len(rows)


async def link_claim_to_record(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    claim_id: str,
    linked_kind: str,
    linked_id: int,
) -> bool:
    """Link a claim directly to a staged entity, relationship, or rule record."""
    stmt = (
        update(KBKnowledgeClaim)
        .where(
            KBKnowledgeClaim.company_code == company_code,
            KBKnowledgeClaim.connection_id == connection_id,
            KBKnowledgeClaim.run_id == run_id,
            KBKnowledgeClaim.claim_id == claim_id,
        )
        .values(
            linked_kind=linked_kind,
            linked_id=linked_id,
            updated_at=utcnow(),
        )
    )
    res = await db.execute(stmt)
    return res.rowcount == 1


async def bulk_link_claims_to_records(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    links: List[Dict[str, Any]],
    commit_each_batch: bool = False,
) -> int:
    """Link many claims to staged records with a single flush at the end."""
    if not links:
        return 0

    now_dt = utcnow()
    updated = 0
    for link in links:
        stmt = (
            update(KBKnowledgeClaim)
            .where(
                KBKnowledgeClaim.company_code == company_code,
                KBKnowledgeClaim.connection_id == connection_id,
                KBKnowledgeClaim.run_id == run_id,
                KBKnowledgeClaim.claim_id == link["claim_id"],
            )
            .values(
                linked_kind=link["linked_kind"],
                linked_id=link["linked_id"],
                updated_at=now_dt,
            )
        )
        res = await db.execute(stmt)
        updated += int(res.rowcount or 0)

    await db.flush()
    if commit_each_batch:
        await db.commit()
    return updated


SEMANTIC_CLAIM_TYPES = {
    "metric_definition",
    "kpi_target",
    "business_rule",
    "glossary_definition",
    "role_semantics",
    "flow_state",
}


async def list_run_claims(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    source_kind: Optional[str] = None,
    claim_types: Optional[Set[str] | List[str]] = None,
) -> List[KBKnowledgeClaim]:
    """Fetch all claims for a run scope, optionally filtered by source_kind or claim_types."""
    stmt = select(KBKnowledgeClaim).where(
        KBKnowledgeClaim.company_code == company_code,
        KBKnowledgeClaim.connection_id == connection_id,
        KBKnowledgeClaim.run_id == run_id,
    )
    if source_kind:
        stmt = stmt.where(KBKnowledgeClaim.source_kind == source_kind)
    if claim_types:
        stmt = stmt.where(KBKnowledgeClaim.claim_type.in_(claim_types))

    res = await db.execute(stmt)
    return list(res.scalars().all())
