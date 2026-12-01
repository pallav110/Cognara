from __future__ import annotations

from typing import Protocol, Sequence

from services.file_ingestion.models import (
    DetectionResult,
    ExecutionResult,
    FileHandle,
    FileSource,
    NormalizedTable,
    ParseResult,
    ParserJob,
    SheetGrid,
)


class SourceConnector(Protocol):
    def fetch(self, source: FileSource) -> FileHandle:
        ...


class TableDetector(Protocol):
    def detect_tables(self, grid: SheetGrid) -> list[DetectionResult]:
        ...


class HeaderDetector(Protocol):
    def detect_header(self, block_rows: Sequence[Sequence[object]]) -> tuple[int, float, list[str]]:
        ...


class SheetNormalizer(Protocol):
    def normalize(self, grid: SheetGrid, detection: DetectionResult) -> NormalizedTable:
        ...


class SchemaProfiler(Protocol):
    def profile(self, table: NormalizedTable) -> NormalizedTable:
        ...


class QueryExecutor(Protocol):
    def execute(self, *, query: str, parse_result: ParseResult) -> ExecutionResult:
        ...


class RetryPolicy(Protocol):
    def run_with_retry(self, job: ParserJob, operation):
        ...

