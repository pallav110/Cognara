from __future__ import annotations

from config.settings import (
    FILE_PARSE_MAX_ATTEMPTS,
    FILE_PARSER_VERSION,
    FILE_QUERY_MAX_ROWS,
    FILE_QUERY_MEMORY_LIMIT_MB,
    FILE_QUERY_TIMEOUT_SECONDS,
)
from services.file_ingestion.orchestrator import SpreadsheetIngestionOrchestrator
from services.file_ingestion.inspection import FileIngestionInspectionService
from services.file_ingestion.refresh import RefreshCoordinator


spreadsheet_ingestion_orchestrator = SpreadsheetIngestionOrchestrator(
    parser_version=FILE_PARSER_VERSION,
    parse_max_attempts=FILE_PARSE_MAX_ATTEMPTS,
    query_timeout_seconds=FILE_QUERY_TIMEOUT_SECONDS,
    query_memory_limit_mb=FILE_QUERY_MEMORY_LIMIT_MB,
    query_row_limit=FILE_QUERY_MAX_ROWS,
)

spreadsheet_refresh_coordinator = RefreshCoordinator(spreadsheet_ingestion_orchestrator)
spreadsheet_inspection_service = FileIngestionInspectionService()

__all__ = [
    "spreadsheet_ingestion_orchestrator",
    "spreadsheet_inspection_service",
    "spreadsheet_refresh_coordinator",
    "FILE_PARSE_MAX_ATTEMPTS",
]
