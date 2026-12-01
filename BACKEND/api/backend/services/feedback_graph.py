"""Promote schema-valid joins from admin-approved SQL into governed knowledge."""

from __future__ import annotations

import hashlib
import json
import logging
from types import SimpleNamespace
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope
from sqlalchemy import and_, func, or_, select, update

from config.database import db_manager
from knowledge_base.governance.constants import ApprovalStatus, GovernanceState, VectorOutboxStatus
from knowledge_base.governance.publication_service import (
    _generate_vector_payload,
    rebuild_graph_projection,
)
from knowledge_base.governance.vector_outbox_worker import derive_point_id
from knowledge_base.governance.utils import canonical_json, generate_relationship_key, utcnow
from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name
from models import (
    Connection,
    KBKnowledgeRelationship,
    KBPipelineArtifact,
    KBVectorOutbox,
    TableInfo,
    User,
)

logger = logging.getLogger(__name__)


def _feedback_outbox_idempotency_key(
    company_code: str,
    connection_id: int,
    record_key: str,
    version: int,
    operation: str = "upsert",
) -> str:
    raw = f"{company_code}|{connection_id}|{record_key}|{version}|{operation}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _feedback_outbox_payload(
    row: KBKnowledgeRelationship,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    operation: str,
) -> dict[str, Any]:
    point_id = derive_point_id(company_code, connection_id, row.record_key, row.version)
    if operation == "delete":
        return {
            "collection_name": get_kb_collection_name(company_code, connection_id),
            "point_id": point_id,
            "operation": operation,
            "record_key": row.record_key,
            "record_version": row.version,
        }
    vector_text, metadata = _generate_vector_payload(
        row,
        company_code,
        connection_id,
        run_id,
        operation,
    )
    return {
        "company_code": company_code,
        "connection_id": connection_id,
        "run_id": run_id,
        "collection_name": get_kb_collection_name(company_code, connection_id),
        "point_id": point_id,
        "operation": operation,
        "record_type": metadata.get("record_kind", "relationship"),
        "record_key": row.record_key,
        "record_version": row.version,
        "vector_text": vector_text,
        "metadata": metadata,
        "payload": {"vector_text": vector_text, "metadata": metadata},
    }


async def _load_tenant_connection(db: Any, company_code: str, connection_id: int) -> Connection:
    connection = (
        await db.execute(
            select(Connection)
            .join(User, User.id == Connection.user_id)
            .where(
                Connection.id == connection_id,
                Connection.is_deleted == 0,
                or_(
                    Connection.company_code == company_code,
                    and_(
                        Connection.company_code.is_(None),
                        User.company_id == company_code,
                    ),
                ),
            )
        )
    ).scalar_one_or_none()
    if connection is None:
        raise ValueError("Connection is not available in the feedback tenant scope")
    return connection


def parse_joins_from_sql(sql: str, dialect: str = "mysql") -> list[dict[str, str]]:
    """Extract real-table equality joins with SQLGlot scope resolution."""
    if not sql or not sql.strip():
        return []
    read_dialect = {"postgresql": "postgres", "mariadb": "mysql"}.get(
        str(dialect or "mysql").lower(),
        str(dialect or "mysql").lower(),
    )
    parsed = sqlglot.parse_one(sql, read=read_dialect)
    joins: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for scope in traverse_scope(parsed):
        alias_to_table = {
            alias.lower(): source.name
            for alias, source in scope.sources.items()
            if isinstance(source, exp.Table)
        }
        for join in scope.expression.args.get("joins") or []:
            on_expression = join.args.get("on")
            if on_expression is None:
                continue
            for equality in on_expression.find_all(exp.EQ):
                left = equality.this
                right = equality.expression
                if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                    continue
                left_table = alias_to_table.get((left.table or "").lower())
                right_table = alias_to_table.get((right.table or "").lower())
                if not left_table or not right_table:
                    continue
                key = (
                    left_table.lower(),
                    left.name.lower(),
                    right_table.lower(),
                    right.name.lower(),
                )
                reverse = (key[2], key[3], key[0], key[1])
                if key in seen or reverse in seen:
                    continue
                seen.add(key)
                joins.append({
                    "left_table": left_table,
                    "left_column": left.name,
                    "right_table": right_table,
                    "right_column": right.name,
                })
    return joins


def _columns_from_table_info(rows: list[TableInfo]) -> dict[str, dict[str, str]]:
    catalog: dict[str, dict[str, str]] = {}
    for row in rows:
        try:
            schema_info = json.loads(row.schema_info or "{}")
        except (TypeError, json.JSONDecodeError):
            schema_info = {}
        columns: dict[str, str] = {}
        for column in schema_info.get("columns", []) if isinstance(schema_info, dict) else []:
            if isinstance(column, dict):
                name = str(column.get("name") or column.get("column") or column.get("column_name") or "")
            else:
                name = str(column)
            if name:
                columns[name.lower()] = name
        catalog[row.table_name.lower()] = columns
    return catalog


async def apply_feedback_to_graph(
    *,
    company_code: str,
    connection_id: int,
    approved_sql: str,
    rule_text: str,
    feedback_id: int,
    approved_by_user_id: int | None = None,
) -> dict[str, Any]:
    """Persist approved joins only after tenant and schema validation."""
    async with db_manager.SessionLocal() as db:
        connection = await _load_tenant_connection(db, company_code, connection_id)

        try:
            parsed_joins = parse_joins_from_sql(approved_sql, connection.type or "mysql")
        except Exception as exc:
            logger.warning("Approved feedback SQL could not be parsed: %s", exc)
            return {"status": "parse_failed", "feedback_id": feedback_id, "accepted": 0}
        if not parsed_joins:
            return {"status": "no_joins", "feedback_id": feedback_id, "accepted": 0}

        metadata_rows = (
            await db.execute(
                select(TableInfo).where(TableInfo.connection_id == connection_id)
            )
        ).scalars().all()
        catalog = _columns_from_table_info(metadata_rows)
        metadata_available = bool(catalog)
        now = utcnow()
        accepted_rows: list[KBKnowledgeRelationship] = []
        pending_rows: list[KBKnowledgeRelationship] = []

        for join in parsed_joins:
            left_columns = catalog.get(join["left_table"].lower(), {})
            right_columns = catalog.get(join["right_table"].lower(), {})
            valid = (
                metadata_available
                and join["left_column"].lower() in left_columns
                and join["right_column"].lower() in right_columns
            )
            if valid:
                join["left_table"] = next(
                    row.table_name for row in metadata_rows
                    if row.table_name.lower() == join["left_table"].lower()
                )
                join["right_table"] = next(
                    row.table_name for row in metadata_rows
                    if row.table_name.lower() == join["right_table"].lower()
                )
                join["left_column"] = left_columns[join["left_column"].lower()]
                join["right_column"] = right_columns[join["right_column"].lower()]

            record_key = generate_relationship_key(
                join["left_table"],
                join["left_column"],
                join["right_table"],
                join["right_column"],
            )
            run_id = f"feedback:{feedback_id}"
            row = (
                await db.execute(
                    select(KBKnowledgeRelationship).where(
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                        KBKnowledgeRelationship.record_key == record_key,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = KBKnowledgeRelationship(
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    record_key=record_key,
                    left_table=join["left_table"],
                    left_column=join["left_column"],
                    right_table=join["right_table"],
                    right_column=join["right_column"],
                    relationship_type="FEEDBACK",
                    join_type="INNER",
                    confidence_score=1.0,
                    created_at=now,
                )
                db.add(row)
            row.join_sql = (
                f"{join['left_table']}.{join['left_column']} = "
                f"{join['right_table']}.{join['right_column']}"
            )
            row.reason = rule_text or f"Approved feedback #{feedback_id}"
            row.evidence_json = canonical_json({
                "feedback_id": feedback_id,
                "approved_sql_hash": hashlib.sha256(approved_sql.encode("utf-8")).hexdigest(),
                "approved_by_user_id": approved_by_user_id,
            })
            row.updated_at = now

            if not valid:
                row.approval_status = ApprovalStatus.PENDING_REVIEW.value
                row.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                row.is_current = 0
                pending_rows.append(row)
                continue

            previous_version = (
                await db.execute(
                    select(func.max(KBKnowledgeRelationship.version)).where(
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.record_key == record_key,
                        KBKnowledgeRelationship.id != row.id,
                    )
                )
            ).scalar_one_or_none() or 0
            await db.execute(
                update(KBKnowledgeRelationship)
                .where(
                    KBKnowledgeRelationship.company_code == company_code,
                    KBKnowledgeRelationship.connection_id == connection_id,
                    KBKnowledgeRelationship.record_key == record_key,
                    KBKnowledgeRelationship.id != row.id,
                    KBKnowledgeRelationship.is_current == 1,
                )
                .values(is_current=0, updated_at=now)
            )
            row.version = max(int(row.version or 1), int(previous_version) + 1)
            row.approval_status = ApprovalStatus.APPROVED.value
            row.governance_state = GovernanceState.APPROVED.value
            row.is_current = 1
            row.approved_by = approved_by_user_id
            row.approved_at = now
            await db.flush()

            payload = _feedback_outbox_payload(
                row,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                operation="upsert",
            )
            idem_key = _feedback_outbox_idempotency_key(
                company_code, connection_id, record_key, row.version
            )
            if (
                await db.execute(
                    select(KBVectorOutbox.id).where(KBVectorOutbox.idempotency_key == idem_key)
                )
            ).scalar_one_or_none() is None:
                db.add(KBVectorOutbox(
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    record_key=record_key,
                    record_version=row.version,
                    operation="upsert",
                    idempotency_key=idem_key,
                    payload_json=canonical_json(payload),
                    status=VectorOutboxStatus.PENDING.value,
                    created_at=now,
                    updated_at=now,
                ))
            accepted_rows.append(row)

        if accepted_rows:
            scope = SimpleNamespace(
                company_code=company_code,
                connection_id=connection_id,
                run_id=f"feedback:{feedback_id}",
                graph_version=None,
            )
            await rebuild_graph_projection(
                db,
                run=scope,
                update_pipeline_artifact_status=False,
            )
        await db.commit()

    if accepted_rows:
        from nlsql.agent_core.graph_join_planner import invalidate_graph_cache
        from services.job_dispatcher import dispatch_kb_vector_outbox

        invalidate_graph_cache(company_code, connection_id)
        await dispatch_kb_vector_outbox()

    return {
        "status": "applied" if accepted_rows else "pending_schema_validation",
        "feedback_id": feedback_id,
        "accepted": len(accepted_rows),
        "pending": len(pending_rows),
    }


async def deactivate_feedback_graph(
    *,
    company_code: str,
    connection_id: int,
    feedback_id: int,
    approved_by_user_id: int | None = None,
) -> dict[str, Any]:
    """Retire feedback joins and restore the latest prior approved projection."""
    async with db_manager.SessionLocal() as db:
        await _load_tenant_connection(db, company_code, connection_id)
        run_id = f"feedback:{feedback_id}"
        rows = (
            await db.execute(
                select(KBKnowledgeRelationship).where(
                    KBKnowledgeRelationship.company_code == company_code,
                    KBKnowledgeRelationship.connection_id == connection_id,
                    KBKnowledgeRelationship.run_id == run_id,
                )
            )
        ).scalars().all()
        now = utcnow()
        retired = 0
        restored = 0

        for row in rows:
            was_current = bool(row.is_current)
            row.is_current = 0
            row.approval_status = ApprovalStatus.REJECTED.value
            row.governance_state = GovernanceState.REJECTED.value
            row.updated_at = now
            retired += 1
            if not was_current:
                continue

            previous = (
                await db.execute(
                    select(KBKnowledgeRelationship)
                    .where(
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.record_key == row.record_key,
                        KBKnowledgeRelationship.run_id != run_id,
                        KBKnowledgeRelationship.approval_status == ApprovalStatus.APPROVED.value,
                    )
                    .order_by(KBKnowledgeRelationship.version.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

            if previous is not None:
                previous.is_current = 1
                previous.updated_at = now
                payload = _feedback_outbox_payload(
                    previous,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    operation="upsert",
                )
                operation = f"restore-feedback-{feedback_id}"
                outbox_operation = "upsert"
                restored += 1
            else:
                payload = _feedback_outbox_payload(
                    row,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    operation="delete",
                )
                operation = f"delete-feedback-{feedback_id}"
                outbox_operation = "delete"

            idem_key = _feedback_outbox_idempotency_key(
                company_code,
                connection_id,
                row.record_key,
                int(previous.version if previous is not None else row.version),
                operation,
            )
            if (
                await db.execute(
                    select(KBVectorOutbox.id).where(KBVectorOutbox.idempotency_key == idem_key)
                )
            ).scalar_one_or_none() is None:
                db.add(KBVectorOutbox(
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    record_key=row.record_key,
                    record_version=int(previous.version if previous is not None else row.version),
                    operation=outbox_operation,
                    idempotency_key=idem_key,
                    payload_json=canonical_json(payload),
                    status=VectorOutboxStatus.PENDING.value,
                    created_at=now,
                    updated_at=now,
                ))

        if retired:
            scope = SimpleNamespace(
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                graph_version=None,
            )
            await rebuild_graph_projection(
                db,
                run=scope,
                update_pipeline_artifact_status=False,
            )
        await db.commit()

    if retired:
        from nlsql.agent_core.graph_join_planner import invalidate_graph_cache
        from services.job_dispatcher import dispatch_kb_vector_outbox

        invalidate_graph_cache(company_code, connection_id)
        await dispatch_kb_vector_outbox()

    return {
        "status": "deactivated" if retired else "no_feedback_joins",
        "feedback_id": feedback_id,
        "retired": retired,
        "restored": restored,
        "approved_by_user_id": approved_by_user_id,
    }


async def reconcile_feedback_joins_after_rebuild(
    company_code: str,
    connection_id: int,
) -> int:
    """Re-apply current approved feedback edges after a legacy KB graph rebuild."""
    async with db_manager.SessionLocal() as db:
        artifact = (
            await db.execute(
                select(KBPipelineArtifact).where(
                    KBPipelineArtifact.company_code == company_code,
                    KBPipelineArtifact.connection_id == connection_id,
                )
            )
        ).scalar_one_or_none()
        if artifact is None or not artifact.graph_data:
            return 0
        try:
            graph_data = json.loads(artifact.graph_data)
        except (TypeError, json.JSONDecodeError):
            return 0

        rows = (
            await db.execute(
                select(KBKnowledgeRelationship).where(
                    KBKnowledgeRelationship.company_code == company_code,
                    KBKnowledgeRelationship.connection_id == connection_id,
                    KBKnowledgeRelationship.relationship_type == "FEEDBACK",
                    KBKnowledgeRelationship.approval_status == ApprovalStatus.APPROVED.value,
                    KBKnowledgeRelationship.is_current == 1,
                )
            )
        ).scalars().all()

        joins = [
            join for join in (graph_data.get("joins") or [])
            if str(join.get("edge_type") or "").upper() != "FEEDBACK"
        ]
        for row in rows:
            joins.append({
                "join_id": hashlib.md5(
                    f"{row.left_table}:{row.left_column}:{row.right_table}:{row.right_column}".encode("utf-8")
                ).hexdigest(),
                "left_table": row.left_table,
                "left_column": row.left_column,
                "right_table": row.right_table,
                "right_column": row.right_column,
                "join_sql": row.join_sql,
                "condition": row.join_sql,
                "edge_type": "FEEDBACK",
                "join_type": row.join_type,
                "confidence": float(row.confidence_score or 1.0),
                "weight": 0.10,
                "origin": "approved_feedback",
                "is_best_for_pair": False,
            })

        from knowledge_base.graph.build_graph import connected_components
        from routers._graph_patch import (
            _rebuild_indexes,
            _rebuild_table_join_refs,
            _recompute_is_best_for_pair,
            _recompute_statistics,
        )

        joins = _recompute_is_best_for_pair(joins)
        graph_data["joins"] = joins
        graph_data["indexes"] = _rebuild_indexes(joins)
        graph_data["tables"] = _rebuild_table_join_refs(graph_data.get("tables", {}), joins)
        graph_data["components"] = connected_components(graph_data["tables"], joins)
        graph_data["statistics"] = _recompute_statistics(graph_data)
        graph_json = canonical_json(graph_data)
        checksum = hashlib.sha256(graph_json.encode("utf-8")).hexdigest()
        artifact.graph_data = graph_json
        artifact.graph_checksum = checksum
        artifact.graph_version = f"legacy-feedback:{checksum[:12]}"
        artifact.updated_at = utcnow()
        await db.commit()

    from nlsql.agent_core.graph_join_planner import invalidate_graph_cache
    invalidate_graph_cache(company_code, connection_id)
    return len(rows)
