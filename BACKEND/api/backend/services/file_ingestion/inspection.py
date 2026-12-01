from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Dict, List, Optional

from services.file_ingestion.persistence import FileIngestionPersistence


def _loads_json_text(value: Optional[str], *, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def serialize_sheet_snapshot(row) -> Dict[str, Any]:
    return {
        "id": row.id,
        "sheet_name": row.sheet_name,
        "sheet_index": row.sheet_index,
        "used_range": _loads_json_text(row.used_range_json, fallback={}),
        "row_count": row.row_count,
        "column_count": row.column_count,
        "detected_table_count": row.detected_table_count,
        "confidence_score": row.confidence_score,
        "status": row.status,
        "summary": row.summary,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def serialize_detected_column(row) -> Dict[str, Any]:
    return {
        "id": row.id,
        "ordinal_position": row.ordinal_position,
        "column_name": row.column_name,
        "source_header_value": row.source_header_value,
        "inferred_type": row.inferred_type,
        "is_nullable": bool(row.is_nullable),
        "sample_values": _loads_json_text(row.sample_values_json, fallback=[]),
        "confidence_score": row.confidence_score,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def serialize_parse_warning(row) -> Dict[str, Any]:
    return {
        "id": row.id,
        "sheet_snapshot_id": row.sheet_snapshot_id,
        "detected_table_id": row.detected_table_id,
        "warning_code": row.warning_code,
        "severity": row.severity,
        "message": row.message,
        "context": _loads_json_text(row.context_json, fallback={}),
        "created_at": row.created_at,
    }


def serialize_detected_table(row, *, columns: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "id": row.id,
        "sheet_snapshot_id": row.sheet_snapshot_id,
        "table_key": row.table_key,
        "table_name": row.table_name,
        "table_index": row.table_index,
        "header_row_index": row.header_row_index,
        "start_row": row.start_row,
        "end_row": row.end_row,
        "start_col": row.start_col,
        "end_col": row.end_col,
        "row_count": row.row_count,
        "column_count": row.column_count,
        "confidence_score": row.confidence_score,
        "schema_hash": row.schema_hash,
        "warning_count": row.warning_count,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "columns": columns,
    }


class FileIngestionInspectionService:
    def __init__(self, persistence: Optional[FileIngestionPersistence] = None) -> None:
        self.persistence = persistence or FileIngestionPersistence()

    async def get_parse_status(self, db, *, connection_id: int) -> Dict[str, Any]:
        file_asset = await self.persistence.get_file_asset(db, connection_id=connection_id)
        parse_job = await self.persistence.get_latest_parse_job(db, connection_id=connection_id)
        refresh_run = await self.persistence.get_latest_refresh_run(db, connection_id=connection_id)

        sheet_count = 0
        table_count = 0
        warnings_count = 0
        if parse_job is not None:
            sheets = await self.persistence.list_sheet_snapshots(db, parse_job_id=parse_job.id)
            tables = await self.persistence.list_detected_tables(db, parse_job_id=parse_job.id)
            warnings = await self.persistence.list_parse_warnings(db, parse_job_id=parse_job.id)
            sheet_count = len(sheets)
            table_count = len(tables)
            warnings_count = len(warnings)

        return {
            "connection_id": connection_id,
            "file_asset_id": getattr(file_asset, "id", None),
            "parse_job_id": getattr(parse_job, "id", None),
            "refresh_run_id": getattr(refresh_run, "id", None),
            "source_name": getattr(file_asset, "source_name", None),
            "file_format": getattr(file_asset, "file_format", None),
            "fingerprint": getattr(file_asset, "fingerprint", None),
            "parser_version": getattr(file_asset, "parser_version", None),
            "parse_status": getattr(parse_job, "status", "not_started") if parse_job else "not_started",
            "refresh_status": getattr(refresh_run, "status", None),
            "parse_mode": getattr(parse_job, "parse_mode", None),
            "trigger_kind": getattr(parse_job, "trigger_kind", None) or getattr(refresh_run, "trigger_kind", None),
            "confidence_score": getattr(parse_job, "confidence_score", None),
            "requires_review": bool(getattr(parse_job, "requires_review", 0) or 0),
            "stale_reason": getattr(refresh_run, "stale_reason", None),
            "schema_changed": None if refresh_run is None else bool(getattr(refresh_run, "schema_changed", 0) or 0),
            "warnings_count": warnings_count,
            "table_count": table_count,
            "sheet_count": sheet_count,
            "last_seen_at": getattr(file_asset, "last_seen_at", None),
            "last_parsed_at": getattr(file_asset, "last_parsed_at", None),
            "last_refresh_at": getattr(file_asset, "last_refresh_at", None),
            "parse_started_at": getattr(parse_job, "started_at", None),
            "parse_finished_at": getattr(parse_job, "finished_at", None),
            "refresh_started_at": getattr(refresh_run, "started_at", None),
            "refresh_finished_at": getattr(refresh_run, "finished_at", None),
            "error_code": getattr(parse_job, "error_code", None),
            "error_summary": getattr(parse_job, "error_summary", None) or getattr(refresh_run, "error_summary", None),
        }

    async def list_sheets(self, db, *, connection_id: int) -> Dict[str, Any]:
        parse_job = await self.persistence.get_latest_parse_job(db, connection_id=connection_id)
        if parse_job is None:
            return {"connection_id": connection_id, "parse_job_id": None, "sheets": []}
        sheets = await self.persistence.list_sheet_snapshots(db, parse_job_id=parse_job.id)
        return {
            "connection_id": connection_id,
            "parse_job_id": parse_job.id,
            "sheets": [serialize_sheet_snapshot(row) for row in sheets],
        }

    async def list_tables(self, db, *, connection_id: int) -> Dict[str, Any]:
        parse_job = await self.persistence.get_latest_parse_job(db, connection_id=connection_id)
        if parse_job is None:
            return {"connection_id": connection_id, "parse_job_id": None, "tables": []}

        tables = await self.persistence.list_detected_tables(db, parse_job_id=parse_job.id)
        table_ids = [row.id for row in tables]
        columns = await self.persistence.list_detected_columns(db, detected_table_ids=table_ids)
        columns_by_table: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for column in columns:
            columns_by_table[column.detected_table_id].append(serialize_detected_column(column))

        return {
            "connection_id": connection_id,
            "parse_job_id": parse_job.id,
            "tables": [
                serialize_detected_table(
                    row,
                    columns=columns_by_table.get(row.id, []),
                )
                for row in tables
            ],
        }

    async def list_warnings(self, db, *, connection_id: int) -> Dict[str, Any]:
        parse_job = await self.persistence.get_latest_parse_job(db, connection_id=connection_id)
        if parse_job is None:
            return {"connection_id": connection_id, "parse_job_id": None, "warnings": []}
        warnings = await self.persistence.list_parse_warnings(db, parse_job_id=parse_job.id)
        return {
            "connection_id": connection_id,
            "parse_job_id": parse_job.id,
            "warnings": [serialize_parse_warning(row) for row in warnings],
        }

