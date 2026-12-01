from __future__ import annotations

from typing import Any, Dict, List

from config.settings import (
    FILE_PARSER_VERSION,
    FILE_QUERY_MAX_ROWS,
    FILE_QUERY_MEMORY_LIMIT_MB,
    FILE_QUERY_TIMEOUT_SECONDS,
)
from services.file_ingestion import (
    DuckDBSessionManager,
    FileAccessKind,
    FileFormat,
    FileSource,
    ParseMode,
    SpreadsheetParsingPipeline,
    build_file_source_from_connection,
    fetch_file_handle,
)


def _source_dict_to_file_source(source: Dict[str, Any]) -> FileSource:
    source_type = str((source or {}).get("type", "")).strip().lower()
    if source_type == "gsheet":
        locator = str(source.get("url", "")).strip()
        if not locator:
            raise ValueError("Google Sheet URL is required.")
        return FileSource(
            connection_id=0,
            locator=locator,
            access_kind=FileAccessKind.GSHEET,
            format_hint=FileFormat.CSV,
            source_name="google_sheet.csv",
        )

    if source_type == "excel":
        locator = str(source.get("file_path", "")).strip()
        if not locator:
            raise ValueError("Excel/CSV file path is required.")
        format_hint = None
        if locator.lower().endswith(".csv"):
            format_hint = FileFormat.CSV
        elif locator.lower().endswith(".xlsx"):
            format_hint = FileFormat.XLSX
        access_kind = (
            FileAccessKind.HTTP_URL
            if locator.lower().startswith(("http://", "https://"))
            else FileAccessKind.LOCAL_PATH
        )
        return FileSource(
            connection_id=0,
            locator=locator,
            access_kind=access_kind,
            format_hint=format_hint,
            source_name=locator.rsplit("/", 1)[-1] or "uploaded_file",
        )

    raise ValueError(f"Unsupported source type: {source_type}")


def _load_parse_result(source: Dict[str, Any], *, mode: ParseMode):
    file_source = _source_dict_to_file_source(source)
    file_handle = fetch_file_handle(file_source)
    try:
        pipeline = SpreadsheetParsingPipeline()
        return pipeline.parse(
            file_handle=file_handle,
            mode=mode,
            parser_version=FILE_PARSER_VERSION,
        )
    finally:
        file_handle.cleanup()


def execute_query(query: str, source: Dict[str, Any], timeout_seconds: int = 15) -> List[Dict[str, Any]]:
    parse_result = _load_parse_result(source, mode=ParseMode.QUERY_EXECUTION)
    with DuckDBSessionManager(
        memory_limit_mb=FILE_QUERY_MEMORY_LIMIT_MB,
        row_limit=FILE_QUERY_MAX_ROWS,
        timeout_seconds=max(int(timeout_seconds), 1),
    ) as session:
        return session.execute(query=query, parse_result=parse_result).rows


def query_gsheet(csv_url: str, query: str, timeout_seconds: int = 15) -> List[Dict[str, Any]]:
    return execute_query(
        query,
        {"type": "gsheet", "url": csv_url},
        timeout_seconds=timeout_seconds,
    )


def query_excel(file_path: str, query: str, timeout_seconds: int = 15) -> List[Dict[str, Any]]:
    return execute_query(
        query,
        {"type": "excel", "file_path": file_path},
        timeout_seconds=timeout_seconds,
    )


def get_schema_from_source(source: Dict[str, Any]) -> str:
    parse_result = _load_parse_result(source, mode=ParseMode.SCHEMA_ONLY)
    if not parse_result.tables:
        return "No tables were detected in the file."

    lines: List[str] = []
    for table in parse_result.tables:
        lines.append(f"Table: {table.table_name}")
        lines.append(f"Sheet: {table.detection.sheet_name}")
        if table.detection.title:
            lines.append(f"Title: {table.detection.title}")
        lines.append("Columns: " + ", ".join(column.name for column in table.columns))
        if table.warnings:
            lines.append(
                "Warnings: " + "; ".join(warning.message for warning in table.warnings[:3])
            )
        lines.append("")
    return "\n".join(lines).strip()


def source_from_connection(connection: Any) -> Dict[str, Any]:
    file_source = build_file_source_from_connection(connection)
    if file_source.access_kind == FileAccessKind.GSHEET:
        return {"type": "gsheet", "url": file_source.locator}
    return {"type": "excel", "file_path": file_source.locator}
