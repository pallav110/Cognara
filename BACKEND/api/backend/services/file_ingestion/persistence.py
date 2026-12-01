from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    FileAsset,
    FileDetectedColumn,
    FileDetectedTable,
    FileParseJob,
    FileParseWarning,
    FileQueryAudit,
    FileRefreshRun,
    FileSheetSnapshot,
)
from services.file_ingestion.models import ExecutionResult, FileHandle, ParseJob, ParseResult


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _json(value: Any) -> str:
    return json.dumps(value, default=str)


def _json_hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


class FileIngestionPersistence:
    async def get_file_asset(self, db: AsyncSession, *, connection_id: int) -> Optional[FileAsset]:
        result = await db.execute(
            select(FileAsset)
            .where(FileAsset.connection_id == connection_id)
            .order_by(FileAsset.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest_parse_job(
        self,
        db: AsyncSession,
        *,
        connection_id: int,
    ) -> Optional[FileParseJob]:
        result = await db.execute(
            select(FileParseJob)
            .where(FileParseJob.connection_id == connection_id)
            .order_by(FileParseJob.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest_refresh_run(
        self,
        db: AsyncSession,
        *,
        connection_id: int,
    ) -> Optional[FileRefreshRun]:
        result = await db.execute(
            select(FileRefreshRun)
            .where(FileRefreshRun.connection_id == connection_id)
            .order_by(FileRefreshRun.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_sheet_snapshots(
        self,
        db: AsyncSession,
        *,
        parse_job_id: int,
    ) -> list[FileSheetSnapshot]:
        result = await db.execute(
            select(FileSheetSnapshot)
            .where(FileSheetSnapshot.parse_job_id == parse_job_id)
            .order_by(FileSheetSnapshot.sheet_index.asc(), FileSheetSnapshot.id.asc())
        )
        return list(result.scalars().all())

    async def list_detected_tables(
        self,
        db: AsyncSession,
        *,
        parse_job_id: int,
    ) -> list[FileDetectedTable]:
        result = await db.execute(
            select(FileDetectedTable)
            .where(FileDetectedTable.parse_job_id == parse_job_id)
            .order_by(
                FileDetectedTable.sheet_snapshot_id.asc(),
                FileDetectedTable.table_index.asc(),
                FileDetectedTable.id.asc(),
            )
        )
        return list(result.scalars().all())

    async def list_detected_columns(
        self,
        db: AsyncSession,
        *,
        detected_table_ids: list[int],
    ) -> list[FileDetectedColumn]:
        if not detected_table_ids:
            return []
        result = await db.execute(
            select(FileDetectedColumn)
            .where(FileDetectedColumn.detected_table_id.in_(detected_table_ids))
            .order_by(
                FileDetectedColumn.detected_table_id.asc(),
                FileDetectedColumn.ordinal_position.asc(),
            )
        )
        return list(result.scalars().all())

    async def list_parse_warnings(
        self,
        db: AsyncSession,
        *,
        parse_job_id: int,
    ) -> list[FileParseWarning]:
        result = await db.execute(
            select(FileParseWarning)
            .where(FileParseWarning.parse_job_id == parse_job_id)
            .order_by(FileParseWarning.id.asc())
        )
        return list(result.scalars().all())

    async def upsert_file_asset(
        self,
        db: AsyncSession,
        *,
        connection,
        file_handle: FileHandle,
        parser_version: str,
    ) -> FileAsset:
        existing = await self.get_file_asset(db, connection_id=connection.id)
        if existing is None:
            existing = FileAsset(
                connection_id=connection.id,
                user_id=getattr(connection, "user_id", None),
                source_kind=file_handle.source.access_kind.value,
                source_locator=file_handle.source.locator,
                source_name=file_handle.file_name,
                file_format=file_handle.file_format.value,
            )
            db.add(existing)
            await db.flush()

        existing.user_id = getattr(connection, "user_id", None)
        existing.source_kind = file_handle.source.access_kind.value
        existing.source_locator = file_handle.source.locator
        existing.source_name = file_handle.file_name
        existing.file_format = file_handle.file_format.value
        existing.content_type = file_handle.content_type
        existing.size_bytes = file_handle.size_bytes
        existing.fingerprint = file_handle.fingerprint
        existing.parser_version = parser_version
        existing.asset_status = "active"
        existing.last_seen_at = _utcnow()
        existing.updated_at = _utcnow()
        await db.commit()
        await db.refresh(existing)
        return existing

    async def start_refresh_run(
        self,
        db: AsyncSession,
        *,
        connection_id: int,
        file_asset_id: int,
        triggered_by_user_id: Optional[int],
        trigger_kind: str,
        parser_version: str,
        stale_reason: Optional[str],
    ) -> FileRefreshRun:
        refresh_run = FileRefreshRun(
            connection_id=connection_id,
            file_asset_id=file_asset_id,
            triggered_by_user_id=triggered_by_user_id,
            trigger_kind=trigger_kind,
            status="running",
            parser_version=parser_version,
            stale_reason=stale_reason,
            started_at=_utcnow(),
        )
        db.add(refresh_run)
        await db.commit()
        await db.refresh(refresh_run)
        return refresh_run

    async def complete_refresh_run(
        self,
        db: AsyncSession,
        *,
        refresh_run: FileRefreshRun,
        schema_changed: bool,
    ) -> None:
        refresh_run.status = "succeeded"
        refresh_run.schema_changed = 1 if schema_changed else 0
        refresh_run.finished_at = _utcnow()
        refresh_run.updated_at = _utcnow()
        await db.commit()

    async def fail_refresh_run(
        self,
        db: AsyncSession,
        *,
        refresh_run: Optional[FileRefreshRun],
        error_summary: str,
    ) -> None:
        if refresh_run is None:
            return
        refresh_run.status = "failed"
        refresh_run.error_summary = error_summary[:5000]
        refresh_run.finished_at = _utcnow()
        refresh_run.updated_at = _utcnow()
        await db.commit()

    async def start_parse_job(
        self,
        db: AsyncSession,
        *,
        parse_job: ParseJob,
        file_asset_id: int,
    ) -> FileParseJob:
        row = FileParseJob(
            connection_id=parse_job.connection_id,
            file_asset_id=file_asset_id,
            triggered_by_user_id=parse_job.user_id,
            parse_mode=parse_job.mode.value,
            trigger_kind=parse_job.triggered_by.value,
            status="running",
            attempt_number=1,
            parser_version=parse_job.parser_version,
            started_at=_utcnow(),
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row

    async def complete_parse_job(
        self,
        db: AsyncSession,
        *,
        row: FileParseJob,
        parse_result: ParseResult,
    ) -> None:
        row.status = "needs_review" if parse_result.requires_review else "succeeded"
        row.confidence_score = parse_result.confidence
        row.requires_review = 1 if parse_result.requires_review else 0
        row.finished_at = _utcnow()
        row.updated_at = _utcnow()
        await db.commit()

    async def fail_parse_job(
        self,
        db: AsyncSession,
        *,
        row: Optional[FileParseJob],
        error_code: str,
        error_summary: str,
    ) -> None:
        if row is None:
            return
        row.status = "failed"
        row.error_code = error_code[:64]
        row.error_summary = error_summary[:5000]
        row.finished_at = _utcnow()
        row.updated_at = _utcnow()
        await db.commit()

    async def replace_parse_metadata(
        self,
        db: AsyncSession,
        *,
        connection,
        file_asset: FileAsset,
        parse_job_row: FileParseJob,
        parse_result: ParseResult,
    ) -> str:
        table_id_result = await db.execute(
            select(FileDetectedTable.id).where(FileDetectedTable.file_asset_id == file_asset.id)
        )
        table_ids = list(table_id_result.scalars().all())

        await db.execute(delete(FileParseWarning).where(FileParseWarning.parse_job_id == parse_job_row.id))
        if table_ids:
            await db.execute(
                delete(FileDetectedColumn).where(FileDetectedColumn.detected_table_id.in_(table_ids))
            )
        await db.execute(delete(FileDetectedTable).where(FileDetectedTable.file_asset_id == file_asset.id))
        await db.execute(delete(FileSheetSnapshot).where(FileSheetSnapshot.file_asset_id == file_asset.id))
        await db.commit()

        for sheet in parse_result.sheets:
            sheet_row = FileSheetSnapshot(
                parse_job_id=parse_job_row.id,
                file_asset_id=file_asset.id,
                sheet_name=sheet.sheet_name,
                sheet_index=sheet.sheet_index,
                used_range_json=_json(sheet.used_range.as_dict()),
                row_count=sheet.row_count,
                column_count=sheet.column_count,
                detected_table_count=sheet.table_count,
                confidence_score=sheet.confidence,
                status="needs_review" if any(w.severity.value == "error" for w in sheet.warnings) else "ready",
                summary=f"{sheet.table_count} table(s) detected",
            )
            db.add(sheet_row)
            await db.flush()
            for warning in sheet.warnings:
                db.add(
                    FileParseWarning(
                        parse_job_id=parse_job_row.id,
                        sheet_snapshot_id=sheet_row.id,
                        warning_code=warning.code,
                        severity=warning.severity.value,
                        message=warning.message,
                        context_json=_json(warning.context),
                    )
                )

        schema_hash_payload = []
        for table in parse_result.tables:
            sheet_result = next(
                sheet for sheet in parse_result.sheets
                if sheet.sheet_name == table.detection.sheet_name and sheet.sheet_index == table.detection.sheet_index
            )
            sheet_row_result = await db.execute(
                select(FileSheetSnapshot)
                .where(
                    FileSheetSnapshot.parse_job_id == parse_job_row.id,
                    FileSheetSnapshot.sheet_name == sheet_result.sheet_name,
                    FileSheetSnapshot.sheet_index == sheet_result.sheet_index,
                )
                .limit(1)
            )
            sheet_row = sheet_row_result.scalar_one()
            table_row = FileDetectedTable(
                parse_job_id=parse_job_row.id,
                file_asset_id=file_asset.id,
                sheet_snapshot_id=sheet_row.id,
                connection_id=connection.id,
                table_key=table.detection.table_key,
                table_name=table.table_name,
                table_index=table.detection.table_index,
                header_row_index=table.detection.header_row_index,
                start_row=table.detection.block_range.start_row,
                end_row=table.detection.block_range.end_row,
                start_col=table.detection.block_range.start_col,
                end_col=table.detection.block_range.end_col,
                row_count=len(table.rows),
                column_count=len(table.columns),
                confidence_score=table.confidence,
                schema_hash=_json_hash(
                    table.to_table_metadata(
                        database_name=connection.database,
                        source_type=connection.type,
                    )
                ),
                warning_count=len(table.warnings),
            )
            db.add(table_row)
            await db.flush()

            for ordinal, column in enumerate(table.columns, start=1):
                db.add(
                    FileDetectedColumn(
                        detected_table_id=table_row.id,
                        ordinal_position=ordinal,
                        column_name=column.name,
                        source_header_value=column.source_header,
                        inferred_type=column.inferred_type,
                        is_nullable=1 if column.nullable else 0,
                        sample_values_json=_json(column.sample_values),
                        confidence_score=column.confidence,
                    )
                )

            for warning in table.warnings:
                db.add(
                    FileParseWarning(
                        parse_job_id=parse_job_row.id,
                        sheet_snapshot_id=sheet_row.id,
                        detected_table_id=table_row.id,
                        warning_code=warning.code,
                        severity=warning.severity.value,
                        message=warning.message,
                        context_json=_json(warning.context),
                    )
                )

            schema_hash_payload.append(table.to_table_metadata(database_name=connection.database, source_type=connection.type))

        schema_hash = _json_hash(schema_hash_payload)
        file_asset.schema_version_hash = schema_hash
        file_asset.last_parsed_at = _utcnow()
        file_asset.last_refresh_at = _utcnow()
        file_asset.updated_at = _utcnow()
        await db.commit()
        return schema_hash

    async def create_query_audit(
        self,
        db: AsyncSession,
        *,
        connection_id: int,
        file_asset_id: Optional[int],
        parse_job_id: Optional[int],
        executed_by_user_id: Optional[int],
        query_text: str,
        normalized_query: str,
        timeout_ms: int,
        memory_limit_mb: int,
    ) -> FileQueryAudit:
        audit = FileQueryAudit(
            connection_id=connection_id,
            file_asset_id=file_asset_id,
            parse_job_id=parse_job_id,
            executed_by_user_id=executed_by_user_id,
            query_text=query_text,
            normalized_query=normalized_query,
            status="running",
            timeout_ms=timeout_ms,
            memory_limit_mb=memory_limit_mb,
            executed_at=_utcnow(),
        )
        db.add(audit)
        await db.commit()
        await db.refresh(audit)
        return audit

    async def complete_query_audit(
        self,
        db: AsyncSession,
        *,
        audit: FileQueryAudit,
        execution_result: ExecutionResult,
    ) -> None:
        audit.status = "succeeded"
        audit.row_count = execution_result.row_count
        audit.result_truncated = 1 if execution_result.truncated else 0
        audit.duration_ms = execution_result.duration_ms
        audit.detected_tables_json = _json(execution_result.table_names)
        audit.updated_at = _utcnow()
        await db.commit()

    async def fail_query_audit(
        self,
        db: AsyncSession,
        *,
        audit: Optional[FileQueryAudit],
        error_summary: str,
    ) -> None:
        if audit is None:
            return
        audit.status = "failed"
        audit.error_summary = error_summary[:5000]
        audit.updated_at = _utcnow()
        await db.commit()
