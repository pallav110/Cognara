"""One-shot migration: company-only Qdrant KB collections → connection-scoped collections.

Migrates points from legacy collections:
  - knowledge_base_{company_code}
  - kb_values_{company_code}
  - feedback_instruction_{company_code}
  - feedback_sql_example_{company_code}

into connection-scoped targets:
  - knowledge_base_{company_code}_{connection_id}
  - kb_values_{company_code}_{connection_id}
  - feedback_instruction_{company_code}_{connection_id}
  - feedback_sql_example_{company_code}_{connection_id}

Only points whose payload carries a matching ``connection_id`` can be copied
from legacy Qdrant collections. Ambiguous points without ``connection_id`` stay
quarantined in legacy collections; bulk mode rebuilds authoritative knowledge
and feedback from MySQL instead of guessing their ownership.

MySQL backfill upserts any missing current/approved governance rows and accepted
feedback rows for the same company + connection pair.

Usage (from backend/):
    python -m scripts.migrate_qdrant_connection_scope \\
        --all-connections --dry-run

    python -m scripts.migrate_qdrant_connection_scope \\
        --all-connections

    python -m scripts.migrate_qdrant_connection_scope \\
        --company-code MAVEN --connection-id 42

    python -m scripts.migrate_qdrant_connection_scope \\
        --company-code MAVEN --connection-id 42 --dry-run

    python -m scripts.migrate_qdrant_connection_scope \\
        --company-code MAVEN --connection-id 42 --drop-legacy

The script is idempotent — re-running upserts to the same point IDs.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from qdrant_client.models import PointStruct

logger = logging.getLogger("migrate_qdrant_connection_scope")
logging.basicConfig(
    level=getattr(logging, os.getenv("MIGRATION_LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
_migration_qdrant_client = None


def _sanitize_segment(value: Any) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(value))


def _parse_connection_id(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _connection_ids_match(payload_conn: Any, target_connection_id: int) -> bool:
    parsed = _parse_connection_id(payload_conn)
    if parsed is None:
        return False
    try:
        return int(parsed) == int(target_connection_id)
    except (TypeError, ValueError):
        return parsed == str(target_connection_id)


def _get_remote_qdrant_client():
    global _migration_qdrant_client

    if _migration_qdrant_client is not None:
        return _migration_qdrant_client

    from qdrant_client import QdrantClient

    from config.settings import QDRANT_API_KEY, QDRANT_URL

    qdrant_url = str(QDRANT_URL or "").strip()
    if not qdrant_url:
        raise RuntimeError(
            "QDRANT_URL is required for migration; in-memory fallback is not allowed"
        )

    client = QdrantClient(
        url=qdrant_url,
        api_key=QDRANT_API_KEY,
        timeout=300,
    )
    collections = client.get_collections().collections
    logger.info(
        "Verified remote Qdrant migration target %s collections=%d",
        qdrant_url,
        len(collections),
    )
    _migration_qdrant_client = client
    return _migration_qdrant_client


@dataclass
class CollectionStats:
    migrated: int = 0
    rejected: int = 0
    skipped_other_connection: int = 0
    skipped_already_present: int = 0
    failed: int = 0


@dataclass(frozen=True)
class MigrationTarget:
    company_code: str
    connection_id: int


@dataclass(frozen=True)
class DiscoveryIssue:
    connection_id: int
    reason: str


@dataclass
class MigrationReport:
    company_code: str
    connection_id: int
    dry_run: bool
    qdrant: Dict[str, CollectionStats] = field(default_factory=dict)
    mysql_governance_backfilled: int = 0
    mysql_governance_skipped: int = 0
    mysql_feedback_backfilled: int = 0
    mysql_feedback_skipped: int = 0
    mysql_feedback_failed: int = 0
    legacy_dropped: List[str] = field(default_factory=list)

    def qdrant_stats(self, kind: str) -> CollectionStats:
        if kind not in self.qdrant:
            self.qdrant[kind] = CollectionStats()
        return self.qdrant[kind]

    def print_summary(self) -> None:
        print("\n=== Migration report ===")
        print(f"company_code={self.company_code} connection_id={self.connection_id} dry_run={self.dry_run}")
        for kind, stats in self.qdrant.items():
            print(
                f"  qdrant[{kind}]: migrated={stats.migrated} rejected={stats.rejected} "
                f"skipped_other_connection={stats.skipped_other_connection} "
                f"skipped_already_present={stats.skipped_already_present} failed={stats.failed}"
            )
        print(
            f"  mysql governance: queued={self.mysql_governance_backfilled} "
            f"skipped={self.mysql_governance_skipped}"
        )
        print(
            f"  mysql feedback: backfilled={self.mysql_feedback_backfilled} "
            f"skipped={self.mysql_feedback_skipped} failed={self.mysql_feedback_failed}"
        )
        if self.legacy_dropped:
            print(f"  legacy collections dropped: {', '.join(self.legacy_dropped)}")
        print("========================\n")


def _clean_company_code(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    value = str(raw).strip()
    return value or None


def _resolve_discovered_target(
    *,
    connection_id: int,
    connection_company_code: Any,
    owner_company_code: Any,
) -> Tuple[Optional[MigrationTarget], Optional[DiscoveryIssue]]:
    connection_company = _clean_company_code(connection_company_code)
    owner_company = _clean_company_code(owner_company_code)

    if connection_company and owner_company and connection_company != owner_company:
        return None, DiscoveryIssue(
            connection_id=connection_id,
            reason=(
                "connection.company_code does not match owner.company_id "
                f"({connection_company!r} != {owner_company!r})"
            ),
        )

    company_code = connection_company or owner_company
    if not company_code:
        return None, DiscoveryIssue(
            connection_id=connection_id,
            reason="no company code on the connection or its owner",
        )

    return MigrationTarget(company_code=company_code, connection_id=connection_id), None


async def _discover_migration_targets() -> Tuple[List[MigrationTarget], List[DiscoveryIssue]]:
    from sqlalchemy import select

    from config.database import db_manager
    from models import Connection, User

    stmt = (
        select(Connection.id, Connection.company_code, User.company_id)
        .outerjoin(User, User.id == Connection.user_id)
        .where(Connection.is_deleted == 0)
        .order_by(Connection.id.asc())
    )
    async with db_manager.SessionLocal() as db:
        rows = (await db.execute(stmt)).all()

    targets: List[MigrationTarget] = []
    issues: List[DiscoveryIssue] = []
    for connection_id, connection_company_code, owner_company_code in rows:
        target, issue = _resolve_discovered_target(
            connection_id=int(connection_id),
            connection_company_code=connection_company_code,
            owner_company_code=owner_company_code,
        )
        if target is not None:
            targets.append(target)
        if issue is not None:
            issues.append(issue)
    return targets, issues


def _legacy_collections(company_code: str) -> Dict[str, str]:
    cc = _sanitize_segment(company_code)
    return {
        "knowledge_base": f"knowledge_base_{cc}",
        "kb_values": f"kb_values_{cc}",
        "feedback_instruction": f"feedback_instruction_{cc}",
        "feedback_sql_example": f"feedback_sql_example_{cc}",
    }


def _target_collections(company_code: str, connection_id: int) -> Dict[str, str]:
    from knowledge_base.storage.qdrant_kb_store import (
        get_kb_collection_name,
        get_kb_values_collection_name,
    )
    from services.vector_db import (
        get_feedback_instruction_collection_name,
        get_feedback_sql_example_collection_name,
    )

    return {
        "knowledge_base": get_kb_collection_name(company_code, connection_id),
        "kb_values": get_kb_values_collection_name(company_code, connection_id),
        "feedback_instruction": get_feedback_instruction_collection_name(company_code, connection_id),
        "feedback_sql_example": get_feedback_sql_example_collection_name(company_code, connection_id),
    }


def _scroll_points(
    client,
    collection: str,
    batch_size: int = 256,
    with_vectors: bool = True,
    scroll_filter: Any = None,
) -> Iterator[Any]:
    next_offset: Optional[str] = None
    while True:
        points, next_offset = client.scroll(
            collection_name=collection,
            limit=batch_size,
            with_payload=True,
            with_vectors=with_vectors,
            offset=next_offset,
            scroll_filter=scroll_filter,
        )
        if not points:
            return
        for point in points:
            yield point
        if next_offset is None:
            return


def _normalize_payload(
    payload: Dict[str, Any],
    *,
    kind: str,
    company_code: str,
    connection_id: int,
) -> Dict[str, Any]:
    normalized = dict(payload or {})
    normalized["company_code"] = company_code
    normalized["connection_id"] = (
        str(connection_id) if kind == "kb_values" else int(connection_id)
    )
    normalized.setdefault("version", 1)
    if "status" not in normalized:
        if normalized.get("is_active") is False:
            normalized["status"] = "inactive"
        else:
            normalized["status"] = "accepted"
    if "type" not in normalized and normalized.get("doc_type"):
        normalized["type"] = normalized["doc_type"]
    return normalized


def _coerce_vectors(point: Any, kind: str) -> Optional[Any]:
    vector = getattr(point, "vector", None)
    if vector is None:
        return None
    if kind in ("feedback_instruction", "feedback_sql_example", "kb_values"):
        if isinstance(vector, dict):
            return vector.get("dense") or vector
        return vector
    if isinstance(vector, dict):
        if "dense" in vector:
            return vector
        return {"dense": vector}
    return {"dense": vector}


def _point_exists(client, collection: str, point_id: str) -> bool:
    try:
        rows = client.retrieve(collection_name=collection, ids=[point_id], with_payload=False)
        return bool(rows)
    except Exception:
        return False


def _migrate_qdrant_collection(
    *,
    client,
    kind: str,
    legacy_name: str,
    target_name: str,
    company_code: str,
    connection_id: int,
    dry_run: bool,
    stats: CollectionStats,
) -> None:
    if not client.collection_exists(legacy_name):
        logger.info("Legacy collection %s does not exist — skipping %s migrate.", legacy_name, kind)
        return

    logger.info("Migrating %s: %s → %s", kind, legacy_name, target_name)

    from knowledge_base.storage.qdrant_kb_store import connection_id_match_filter

    for point in _scroll_points(
        client,
        legacy_name,
        scroll_filter=connection_id_match_filter(connection_id),
    ):
        payload = point.payload or {}
        payload_conn = payload.get("connection_id")
        if payload_conn is None:
            stats.rejected += 1
            continue
        if not _connection_ids_match(payload_conn, connection_id):
            stats.skipped_other_connection += 1
            continue

        normalized = _normalize_payload(
            payload,
            kind=kind,
            company_code=company_code,
            connection_id=connection_id,
        )
        vectors = _coerce_vectors(point, kind)
        if vectors is None:
            logger.warning(
                "Rejecting point %s in %s: missing vector",
                point.id,
                legacy_name,
            )
            stats.rejected += 1
            continue

        if _point_exists(client, target_name, str(point.id)):
            stats.skipped_already_present += 1
            continue

        if dry_run:
            stats.migrated += 1
            continue

        try:
            client.upsert(
                collection_name=target_name,
                points=[PointStruct(id=point.id, vector=vectors, payload=normalized)],
                wait=True,
            )
            stats.migrated += 1
        except Exception as exc:
            logger.error("Failed to migrate point %s (%s → %s): %s", point.id, legacy_name, target_name, exc)
            stats.failed += 1


async def _ensure_target_collections(company_code: str, connection_id: int, dry_run: bool) -> None:
    if dry_run:
        return
    from knowledge_base.storage.qdrant_kb_store import init_kb_collection, init_kb_values_collection
    from services.vector_db import (
        _init_feedback_instruction_collection_sync,
        _init_feedback_sql_example_collection_sync,
    )

    await init_kb_collection(company_code, connection_id)
    await init_kb_values_collection(company_code, connection_id)
    await asyncio.to_thread(_init_feedback_instruction_collection_sync, company_code, connection_id)
    await asyncio.to_thread(_init_feedback_sql_example_collection_sync, company_code, connection_id)


def _migrate_all_qdrant(
    *,
    company_code: str,
    connection_id: int,
    dry_run: bool,
    report: MigrationReport,
) -> None:
    client = _get_remote_qdrant_client()
    legacy = _legacy_collections(company_code)
    targets = _target_collections(company_code, connection_id)

    for kind in legacy:
        stats = report.qdrant_stats(kind)
        _migrate_qdrant_collection(
            client=client,
            kind=kind,
            legacy_name=legacy[kind],
            target_name=targets[kind],
            company_code=company_code,
            connection_id=connection_id,
            dry_run=dry_run,
            stats=stats,
        )


async def _existing_point_ids(client, collection: str, point_ids: List[str]) -> Set[str]:
    if not point_ids or not await client.collection_exists(collection):
        return set()
    existing: Set[str] = set()
    batch_size = 256
    for i in range(0, len(point_ids), batch_size):
        chunk = point_ids[i : i + batch_size]
        try:
            rows = await client.retrieve(
                collection_name=collection,
                ids=chunk,
                with_payload=False,
            )
            existing.update(str(row.id) for row in rows)
        except Exception as exc:
            logger.warning("Could not retrieve point IDs from %s: %s", collection, exc)
    return existing


async def _backfill_governance(
    *,
    company_code: str,
    connection_id: int,
    dry_run: bool,
    report: MigrationReport,
) -> None:
    from sqlalchemy import select

    from config.database import db_manager
    from knowledge_base.governance.publication_service import enqueue_vector_outbox_for_promoted_rows
    from knowledge_base.governance.vector_outbox_worker import derive_point_id
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name, get_qdrant_client_async
    from models import KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule

    target_collection = get_kb_collection_name(company_code, connection_id)
    client = await get_qdrant_client_async()

    async with db_manager.SessionLocal() as db:
        models = (KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule)
        rows: List[Any] = []
        for model in models:
            stmt = select(model).where(
                model.company_code == company_code,
                model.connection_id == connection_id,
                model.is_current == 1,
                model.approval_status == "approved",
            )
            result = await db.execute(stmt)
            rows.extend(result.scalars().all())

        if not rows:
            logger.debug("No current approved governance rows for %s/%s", company_code, connection_id)
            return

        point_ids = [
            derive_point_id(company_code, connection_id, row.record_key, row.version)
            for row in rows
            if getattr(row, "record_key", None)
        ]
        existing = await _existing_point_ids(client, target_collection, point_ids)

        rows_to_backfill: List[Any] = []
        for row in rows:
            record_key = getattr(row, "record_key", None)
            if not record_key:
                continue
            point_id = derive_point_id(company_code, connection_id, record_key, row.version)
            if point_id in existing:
                report.mysql_governance_skipped += 1
                continue
            rows_to_backfill.append(row)

        if dry_run:
            report.mysql_governance_backfilled += len(rows_to_backfill)
            return

        if rows_to_backfill:
            inserted = await enqueue_vector_outbox_for_promoted_rows(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id="migration_connection_scope_v1",
                promoted_rows=rows_to_backfill,
                stale_rows=[],
            )
            await db.commit()
            report.mysql_governance_backfilled += inserted
            report.mysql_governance_skipped += len(rows_to_backfill) - inserted


async def _backfill_feedback(
    *,
    company_code: str,
    connection_id: int,
    dry_run: bool,
    report: MigrationReport,
) -> None:
    from sqlalchemy import select

    from config.database import db_manager
    from models import Feedback
    from services.vector_db import (
        get_feedback_instruction_collection_name,
        get_feedback_sql_example_collection_name,
        upsert_feedback_instruction,
        upsert_feedback_sql_example,
    )

    client = _get_remote_qdrant_client()
    instruction_col = get_feedback_instruction_collection_name(company_code, connection_id)
    sql_col = get_feedback_sql_example_collection_name(company_code, connection_id)

    async with db_manager.SessionLocal() as db:
        stmt = select(Feedback).where(
            Feedback.company_id == company_code,
            Feedback.connection_id == connection_id,
            Feedback.review_status == "accepted",
            Feedback.is_active == 1,
        )
        result = await db.execute(stmt)
        feedback_rows = result.scalars().all()

        if not feedback_rows:
            logger.debug("No accepted active feedback rows for %s/%s", company_code, connection_id)
            return

        instruction_collection_exists = client.collection_exists(instruction_col)
        sql_collection_exists = client.collection_exists(sql_col)

        for fb in feedback_rows:
            point_id = fb.qdrant_point_id
            has_instruction = bool((fb.rule_text or "").strip())
            has_sql = bool((fb.proposed_sql or fb.original_sql or "").strip())

            instruction_exists = (
                _point_exists(client, instruction_col, point_id)
                if has_instruction and instruction_collection_exists
                else not has_instruction
            )
            sql_exists = (
                _point_exists(client, sql_col, point_id)
                if has_sql and sql_collection_exists
                else not has_sql
            )
            if instruction_exists and sql_exists:
                report.mysql_feedback_skipped += 1
                continue

            if dry_run:
                report.mysql_feedback_backfilled += 1
                continue

            try:
                chosen_sql = fb.proposed_sql or fb.original_sql or ""
                extra = {
                    "sourceagent": "migration_backfill",
                    "feedback_id": fb.id,
                    "session_id": fb.session_id,
                    "message_id": fb.message_id,
                }
                if has_instruction and not instruction_exists:
                    await upsert_feedback_instruction(
                        company_code=company_code,
                        connection_id=connection_id,
                        rule_id=point_id,
                        rule_text=fb.rule_text or "",
                        source_question=fb.original_query or "",
                        extra_payload=extra,
                    )
                if has_sql and not sql_exists:
                    await upsert_feedback_sql_example(
                        company_code=company_code,
                        connection_id=connection_id,
                        rule_id=point_id,
                        user_question=fb.original_query or "",
                        approved_sql=chosen_sql,
                        extra_payload=extra,
                    )
                report.mysql_feedback_backfilled += 1
            except Exception as exc:
                logger.error("Feedback backfill failed feedback_id=%s: %s", fb.id, exc)
                report.mysql_feedback_failed += 1


def _drop_legacy_collections(company_code: str, dry_run: bool, report: MigrationReport) -> None:
    client = _get_remote_qdrant_client()
    for kind, legacy_name in _legacy_collections(company_code).items():
        if not client.collection_exists(legacy_name):
            continue
        if dry_run:
            logger.info("[dry-run] Would drop legacy collection %s (%s)", legacy_name, kind)
            report.legacy_dropped.append(legacy_name)
            continue
        try:
            client.delete_collection(collection_name=legacy_name)
            logger.info("Dropped legacy collection %s (%s)", legacy_name, kind)
            report.legacy_dropped.append(legacy_name)
        except Exception as exc:
            logger.error("Failed to drop legacy collection %s: %s", legacy_name, exc)


async def _migrate_target(
    args: argparse.Namespace,
    target: MigrationTarget,
    *,
    migrate_legacy_qdrant: Optional[bool] = None,
    print_report: bool = True,
) -> MigrationReport:
    report = MigrationReport(
        company_code=target.company_code,
        connection_id=target.connection_id,
        dry_run=args.dry_run,
    )

    await _ensure_target_collections(
        target.company_code,
        target.connection_id,
        args.dry_run,
    )

    if migrate_legacy_qdrant is None:
        migrate_legacy_qdrant = not args.skip_qdrant

    if migrate_legacy_qdrant:
        _migrate_all_qdrant(
            company_code=target.company_code,
            connection_id=target.connection_id,
            dry_run=args.dry_run,
            report=report,
        )

    if not args.skip_mysql:
        await _backfill_governance(
            company_code=target.company_code,
            connection_id=target.connection_id,
            dry_run=args.dry_run,
            report=report,
        )
        await _backfill_feedback(
            company_code=target.company_code,
            connection_id=target.connection_id,
            dry_run=args.dry_run,
            report=report,
        )

    if args.drop_legacy:
        total_failed = sum(s.failed for s in report.qdrant.values()) + report.mysql_feedback_failed
        if total_failed:
            logger.error(
                "Skipping --drop-legacy because %d item(s) failed during migration.",
                total_failed,
            )
        else:
            _drop_legacy_collections(target.company_code, args.dry_run, report)

    if print_report:
        report.print_summary()
    return report


def _report_has_failures(report: MigrationReport) -> bool:
    return (
        any(stats.failed for stats in report.qdrant.values())
        or report.mysql_feedback_failed > 0
    )


def _report_has_activity(report: MigrationReport) -> bool:
    return (
        any(
            stats.migrated
            or stats.rejected
            or stats.skipped_already_present
            or stats.failed
            for stats in report.qdrant.values()
        )
        or report.mysql_governance_backfilled > 0
        or report.mysql_governance_skipped > 0
        or report.mysql_feedback_backfilled > 0
        or report.mysql_feedback_skipped > 0
        or report.mysql_feedback_failed > 0
    )


async def _run_migration(args: argparse.Namespace) -> int:
    from config.database import db_manager

    await db_manager.initialize_connection()
    if not args.skip_qdrant or not args.skip_mysql:
        _get_remote_qdrant_client()

    if args.all_connections:
        targets, discovery_issues = await _discover_migration_targets()
        migrate_legacy_qdrant = bool(args.include_legacy_qdrant and not args.skip_qdrant)
        print(
            "\n=== Bulk migration inventory ===\n"
            f"targets={len(targets)} skipped={len(discovery_issues)} "
            f"dry_run={args.dry_run} "
            f"legacy_qdrant_copy={migrate_legacy_qdrant}\n"
            "================================\n"
        )
        if not migrate_legacy_qdrant:
            print(
                "Bulk mode uses RDBMS-first backfill by default. Legacy Qdrant "
                "points without connection_id remain quarantined; rerun with "
                "--include-legacy-qdrant to copy only points that already carry "
                "a matching connection_id.\n"
            )
        for issue in discovery_issues:
            logger.error(
                "Skipping connection_id=%s during discovery: %s",
                issue.connection_id,
                issue.reason,
            )

        failed_targets: List[MigrationTarget] = []
        reports: List[MigrationReport] = []
        for index, target in enumerate(targets, start=1):
            logger.info(
                "Bulk migration target %d/%d: company_code=%s connection_id=%s",
                index,
                len(targets),
                target.company_code,
                target.connection_id,
            )
            try:
                report = await _migrate_target(
                    args,
                    target,
                    migrate_legacy_qdrant=migrate_legacy_qdrant,
                    print_report=False,
                )
                reports.append(report)
                if _report_has_failures(report):
                    failed_targets.append(target)
            except Exception:
                logger.exception(
                    "Bulk migration crashed for company_code=%s connection_id=%s",
                    target.company_code,
                    target.connection_id,
                )
                failed_targets.append(target)

        print("\n=== Bulk migration final summary ===")
        print(
            f"processed={len(targets)} failed={len(failed_targets)} "
            f"discovery_skipped={len(discovery_issues)} dry_run={args.dry_run}"
        )
        print(
            "sql_backfill_totals: "
            f"governance_to_queue={sum(r.mysql_governance_backfilled for r in reports)} "
            f"governance_existing={sum(r.mysql_governance_skipped for r in reports)} "
            f"feedback={sum(r.mysql_feedback_backfilled for r in reports)} "
            f"feedback_existing={sum(r.mysql_feedback_skipped for r in reports)} "
            f"feedback_failed={sum(r.mysql_feedback_failed for r in reports)}"
        )
        active_reports = [report for report in reports if _report_has_activity(report)]
        print(f"targets_with_activity={len(active_reports)}")
        for report in active_reports:
            print(
                "  ACTIVITY "
                f"company_code={report.company_code} connection_id={report.connection_id} "
                f"governance_to_queue={report.mysql_governance_backfilled} "
                f"feedback_backfill={report.mysql_feedback_backfilled}"
            )
        for target in failed_targets:
            print(
                "  FAILED "
                f"company_code={target.company_code} connection_id={target.connection_id}"
            )
        for issue in discovery_issues:
            print(f"  SKIPPED connection_id={issue.connection_id}: {issue.reason}")
        print("====================================\n")

        governance_queued = sum(r.mysql_governance_backfilled for r in reports)
        if not args.dry_run and governance_queued:
            from services.job_dispatcher import dispatch_drain_vector_outbox

            dispatch_result = await dispatch_drain_vector_outbox(batch_size=50)
            print(
                "Vector outbox drain dispatched: "
                f"queued={governance_queued} result={dispatch_result}"
            )

        return 2 if failed_targets or discovery_issues else 0

    report = await _migrate_target(
        args,
        MigrationTarget(
            company_code=args.company_code,
            connection_id=args.connection_id,
        ),
    )
    return 2 if _report_has_failures(report) else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate legacy company-only Qdrant KB/feedback collections to "
            "connection-scoped collections for one pair or every active connection."
        ),
    )
    parser.add_argument(
        "--all-connections",
        action="store_true",
        help=(
            "Discover every non-deleted connection from MySQL and migrate each valid "
            "company/connection scope sequentially."
        ),
    )
    parser.add_argument(
        "--company-code",
        help="Company code whose legacy collections should be migrated.",
    )
    parser.add_argument(
        "--connection-id",
        type=int,
        help="Connection ID to migrate/backfill (only points/rows for this connection).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log actions and counts without writing to Qdrant or MySQL-driven backfill.",
    )
    parser.add_argument(
        "--skip-qdrant",
        action="store_true",
        help="Skip scrolling legacy Qdrant collections (MySQL backfill only).",
    )
    parser.add_argument(
        "--include-legacy-qdrant",
        action="store_true",
        help=(
            "With --all-connections, copy legacy Qdrant points that already contain "
            "a matching connection_id. Points without connection_id are not safe to "
            "assign and remain in legacy collections."
        ),
    )
    parser.add_argument(
        "--skip-mysql",
        action="store_true",
        help="Skip MySQL governance/feedback backfill (Qdrant scroll migrate only).",
    )
    parser.add_argument(
        "--drop-legacy",
        action="store_true",
        help=(
            "After a successful run, delete the four legacy company-only collections "
            "for --company-code. Ignored when failures occurred."
        ),
    )
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if args.all_connections:
        if args.company_code is not None or args.connection_id is not None:
            parser.error(
                "--all-connections cannot be combined with --company-code or --connection-id"
            )
        if args.drop_legacy:
            parser.error(
                "--drop-legacy is disabled with --all-connections; preserve legacy "
                "collections until post-migration verification is complete"
            )
        if args.skip_qdrant and args.include_legacy_qdrant:
            parser.error(
                "--skip-qdrant cannot be combined with --include-legacy-qdrant"
            )
    elif args.company_code is None or args.connection_id is None:
        parser.error(
            "provide both --company-code and --connection-id, or use --all-connections"
        )
    return asyncio.run(_run_migration_with_cleanup(args))


async def _run_migration_with_cleanup(args: argparse.Namespace) -> int:
    from config.database import db_manager

    try:
        return await _run_migration(args)
    finally:
        if db_manager.engine is not None:
            await db_manager.engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
