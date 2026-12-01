from __future__ import annotations

import asyncio
from typing import Any, Optional

from services.file_ingestion import (
    DefaultRetryPolicy,
    DuckDBSessionManager,
    ParseJob,
    ParseMode,
    RefreshTrigger,
    SpreadsheetParsingPipeline,
    build_file_source_from_connection,
    fetch_file_handle,
)
from services.file_ingestion.ai_hints import FileParserAIHintService
from services.file_ingestion.persistence import FileIngestionPersistence


class SpreadsheetIngestionOrchestrator:
    def __init__(
        self,
        *,
        parser_version: str,
        parse_max_attempts: int = 2,
        query_timeout_seconds: int,
        query_memory_limit_mb: int,
        query_row_limit: int,
        retry_policy: Optional[DefaultRetryPolicy] = None,
        pipeline: Optional[SpreadsheetParsingPipeline] = None,
        persistence: Optional[FileIngestionPersistence] = None,
        ai_hint_service: Optional[FileParserAIHintService] = None,
    ) -> None:
        self.parser_version = parser_version
        self.parse_max_attempts = max(int(parse_max_attempts), 1)
        self.query_timeout_seconds = query_timeout_seconds
        self.query_memory_limit_mb = query_memory_limit_mb
        self.query_row_limit = query_row_limit
        self.retry_policy = retry_policy or DefaultRetryPolicy()
        self.pipeline = pipeline or SpreadsheetParsingPipeline()
        self.persistence = persistence or FileIngestionPersistence()
        self.ai_hint_service = ai_hint_service

    async def parse_connection_source(
        self,
        db,
        *,
        connection,
        user,
        mode: ParseMode,
        trigger: RefreshTrigger,
        force_refresh: bool,
        max_attempts: int,
    ):
        source = build_file_source_from_connection(connection)
        file_handle = await asyncio.to_thread(fetch_file_handle, source)
        refresh_run = None
        parse_job_row = None
        try:
            file_asset = await self.persistence.upsert_file_asset(
                db,
                connection=connection,
                file_handle=file_handle,
                parser_version=self.parser_version,
            )
            previous_schema_hash = file_asset.schema_version_hash

            stale_reason = None
            if force_refresh:
                stale_reason = "manual_refresh"
            elif file_asset.parser_version != self.parser_version:
                stale_reason = "parser_version_changed"
            elif file_asset.fingerprint and file_asset.fingerprint != file_handle.fingerprint:
                stale_reason = "source_changed"

            refresh_run = await self.persistence.start_refresh_run(
                db,
                connection_id=connection.id,
                file_asset_id=file_asset.id,
                triggered_by_user_id=getattr(user, "id", None),
                trigger_kind=trigger.value,
                parser_version=self.parser_version,
                stale_reason=stale_reason,
            )

            parser_job = ParseJob(
                connection_id=connection.id,
                user_id=getattr(user, "id", None),
                mode=mode,
                parser_version=self.parser_version,
                triggered_by=trigger,
                force_refresh=force_refresh,
                max_attempts=max_attempts,
            )
            parse_job_row = await self.persistence.start_parse_job(
                db,
                parse_job=parser_job,
                file_asset_id=file_asset.id,
            )

            parse_result = await self.retry_policy.run_with_retry(
                parser_job,
                lambda: self.pipeline.parse(
                    file_handle=file_handle,
                    mode=mode,
                    parser_version=self.parser_version,
                ),
            )
            if self.ai_hint_service is not None:
                parse_result = await self.ai_hint_service.enrich_parse_result(parse_result)
            schema_hash = await self.persistence.replace_parse_metadata(
                db,
                connection=connection,
                file_asset=file_asset,
                parse_job_row=parse_job_row,
                parse_result=parse_result,
            )
            await self.persistence.complete_parse_job(
                db,
                row=parse_job_row,
                parse_result=parse_result,
            )
            schema_changed = previous_schema_hash != schema_hash
            await self.persistence.complete_refresh_run(
                db,
                refresh_run=refresh_run,
                schema_changed=schema_changed,
            )

            from services.connection_metadata_service import replace_connection_table_metadata

            metadata_bundle = await replace_connection_table_metadata(
                db,
                user_id=getattr(user, "id"),
                connection=connection,
                tables=parse_result.to_table_metadata(
                    database_name=connection.database,
                    source_type=connection.type,
                ),
                metadata_status=f"refreshed:file_parser:{mode.value}",
            )
            return {
                "parse_result": parse_result,
                "file_asset": file_asset,
                "parse_job": parse_job_row,
                "metadata_bundle": metadata_bundle,
                "schema_changed": schema_changed,
            }
        except Exception as exc:
            await self.persistence.fail_parse_job(
                db,
                row=parse_job_row,
                error_code=type(exc).__name__,
                error_summary=str(exc),
            )
            await self.persistence.fail_refresh_run(
                db,
                refresh_run=refresh_run,
                error_summary=str(exc),
            )
            raise
        finally:
            file_handle.cleanup()

    async def execute_query(self, db, *, connection, user, query: str):
        parse_bundle = await self.parse_connection_source(
            db,
            connection=connection,
            user=user,
            mode=ParseMode.QUERY_EXECUTION,
            trigger=RefreshTrigger.QUERY_EXECUTION,
            force_refresh=False,
            max_attempts=self.parse_max_attempts,
        )
        parse_result = parse_bundle["parse_result"]
        file_asset = parse_bundle["file_asset"]
        parse_job_row = parse_bundle["parse_job"]

        session_manager = DuckDBSessionManager(
            memory_limit_mb=self.query_memory_limit_mb,
            row_limit=self.query_row_limit,
            timeout_seconds=self.query_timeout_seconds,
        )
        audit = await self.persistence.create_query_audit(
            db,
            connection_id=connection.id,
            file_asset_id=file_asset.id if file_asset else None,
            parse_job_id=parse_job_row.id if parse_job_row else None,
            executed_by_user_id=getattr(user, "id", None),
            query_text=query,
            normalized_query=query,
            timeout_ms=self.query_timeout_seconds * 1000,
            memory_limit_mb=self.query_memory_limit_mb,
        )
        try:
            def _run_query():
                with session_manager as active_session:
                    return active_session.execute(
                        query=query,
                        parse_result=parse_result,
                    )

            execution_result = await asyncio.to_thread(_run_query)
            audit.normalized_query = execution_result.normalized_query
            await self.persistence.complete_query_audit(
                db,
                audit=audit,
                execution_result=execution_result,
            )
            return execution_result
        except Exception as exc:
            await self.persistence.fail_query_audit(
                db,
                audit=audit,
                error_summary=str(exc),
            )
            raise
