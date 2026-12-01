from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class FileAccessKind(str, Enum):
    LOCAL_PATH = "local_path"
    HTTP_URL = "http_url"
    GSHEET = "gsheet"


class FileFormat(str, Enum):
    CSV = "csv"
    XLSX = "xlsx"


class ParseMode(str, Enum):
    SCHEMA_ONLY = "schema_only"
    QUERY_EXECUTION = "query_execution"


class ParseJobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"


class WarningSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class RefreshTrigger(str, Enum):
    MANUAL = "manual"
    SOURCE_CHANGED = "source_changed"
    PARSER_VERSION_CHANGED = "parser_version_changed"
    RETRY = "retry"
    QUERY_EXECUTION = "query_execution"


class RetryDisposition(str, Enum):
    RETRYABLE = "retryable"
    TERMINAL = "terminal"
    REVIEW = "review"


@dataclass(slots=True)
class FileSource:
    connection_id: int
    locator: str
    access_kind: FileAccessKind
    format_hint: Optional[FileFormat] = None
    source_name: Optional[str] = None
    connection_name: Optional[str] = None
    user_id: Optional[int] = None


@dataclass(slots=True)
class FileHandle:
    source: FileSource
    local_path: Path
    file_format: FileFormat
    file_name: str
    content_type: Optional[str]
    size_bytes: int
    fingerprint: str
    fetched_at: datetime
    cleanup_callback: Optional[Callable[[], None]] = None

    def cleanup(self) -> None:
        if self.cleanup_callback is not None:
            self.cleanup_callback()


@dataclass(slots=True)
class CellRange:
    start_row: int
    end_row: int
    start_col: int
    end_col: int

    def as_dict(self) -> Dict[str, int]:
        return {
            "start_row": self.start_row,
            "end_row": self.end_row,
            "start_col": self.start_col,
            "end_col": self.end_col,
        }


@dataclass(slots=True)
class SheetGrid:
    sheet_name: str
    sheet_index: int
    rows: List[List[Any]]
    used_range: CellRange


@dataclass(slots=True)
class ParseWarning:
    code: str
    message: str
    severity: WarningSeverity = WarningSeverity.WARNING
    sheet_name: Optional[str] = None
    table_name: Optional[str] = None
    context: Dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class DetectionResult:
    sheet_name: str
    sheet_index: int
    table_index: int
    table_name: str
    table_key: str
    header_row_index: int
    block_range: CellRange
    title: Optional[str]
    confidence: float
    header_row_count: int = 1
    warnings: List[ParseWarning] = field(default_factory=list)


@dataclass(slots=True)
class DetectedColumn:
    name: str
    source_header: Optional[str]
    inferred_type: str
    nullable: bool
    semantic_hint: Optional[str] = None
    sample_values: List[str] = field(default_factory=list)
    confidence: float = 0.0


@dataclass(slots=True)
class NormalizedTable:
    detection: DetectionResult
    columns: List[DetectedColumn]
    rows: List[Dict[str, Any]]
    confidence: float
    warnings: List[ParseWarning] = field(default_factory=list)

    @property
    def table_name(self) -> str:
        return self.detection.table_name

    def to_table_metadata(self, *, database_name: str, source_type: str) -> Dict[str, Any]:
        def _column_comment(column: DetectedColumn) -> Optional[str]:
            source_header = (column.source_header or "").strip()
            semantic_hint = (column.semantic_hint or "").strip()
            if source_header and semantic_hint and semantic_hint.casefold() != source_header.casefold():
                return f"source_header={source_header}; semantic_hint={semantic_hint}"
            if semantic_hint:
                return semantic_hint
            if source_header and source_header != column.name:
                return source_header
            return None

        return {
            "database_name": database_name,
            "schema_name": self.detection.sheet_name,
            "table_name": self.table_name,
            "table_comment": self.detection.title,
            "schema_info": {
                "database_name": database_name,
                "schema_name": self.detection.sheet_name,
                "table_name": self.table_name,
                "table_comment": self.detection.title,
                "columns": [
                    {
                        "name": column.name,
                        "type": column.inferred_type,
                        "nullable": column.nullable,
                        "default": None,
                        "comment": _column_comment(column),
                    }
                    for column in self.columns
                ],
                "row_count": len(self.rows),
                "column_count": len(self.columns),
                "confidence": self.confidence,
                "range": self.detection.block_range.as_dict(),
                "header_row_index": self.detection.header_row_index,
                "header_row_count": self.detection.header_row_count,
                "data_start_row_index": self.detection.header_row_index + self.detection.header_row_count,
                "sheet_name": self.detection.sheet_name,
                "table_key": self.detection.table_key,
                "source_type": source_type,
            },
            "description": None,
        }


@dataclass(slots=True)
class SheetParseResult:
    sheet_name: str
    sheet_index: int
    used_range: CellRange
    table_count: int
    row_count: int
    column_count: int
    confidence: float
    warnings: List[ParseWarning] = field(default_factory=list)


@dataclass(slots=True)
class ParseResult:
    file_handle: FileHandle
    mode: ParseMode
    parser_version: str
    tables: List[NormalizedTable]
    sheets: List[SheetParseResult]
    warnings: List[ParseWarning]
    confidence: float
    requires_review: bool

    def to_table_metadata(self, *, database_name: str, source_type: str) -> List[Dict[str, Any]]:
        return [
            table.to_table_metadata(database_name=database_name, source_type=source_type)
            for table in self.tables
        ]


@dataclass(slots=True)
class ExecutionResult:
    columns: List[str]
    rows: List[Dict[str, Any]]
    row_count: int
    truncated: bool
    duration_ms: int
    query: str
    normalized_query: str
    table_names: List[str]


@dataclass(slots=True)
class ParserJob:
    connection_id: int
    user_id: Optional[int]
    mode: ParseMode
    parser_version: str
    triggered_by: RefreshTrigger
    force_refresh: bool = False
    max_attempts: int = 1


# Backward-compatible alias for package exports and orchestration imports.
ParseJob = ParserJob
