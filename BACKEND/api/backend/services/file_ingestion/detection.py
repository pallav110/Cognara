from __future__ import annotations

import gzip
import io
import math
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence

from openpyxl import load_workbook

from services.file_ingestion.models import (
    CellRange,
    DetectedColumn,
    DetectionResult,
    FileFormat,
    NormalizedTable,
    ParseResult,
    ParseWarning,
    ParseMode,
    SheetGrid,
    SheetParseResult,
    WarningSeverity,
)


_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)
_YEAR_ONLY_RE = re.compile(r"^\d{4}(?:\.0+)?$")


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _clean_value(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _sanitize_identifier(raw: str) -> str:
    normalized_text = unicodedata.normalize("NFKC", raw).casefold().strip()
    if not normalized_text:
        return ""

    buffer: list[str] = []
    previous_separator = False
    for char in normalized_text:
        category = unicodedata.category(char)
        is_word_char = char == "_" or char.isalnum() or category.startswith("M")
        if is_word_char:
            buffer.append(char)
            previous_separator = False
            continue
        if buffer and not previous_separator:
            buffer.append("_")
            previous_separator = True
    return "".join(buffer).strip("_")


def _normalize_column_base(value: Any) -> str:
    raw = _stringify(value).strip()
    if not raw:
        return ""

    if _YEAR_ONLY_RE.match(raw):
        year_value = int(float(raw))
        return f"year_{year_value}"

    normalized = _sanitize_identifier(raw)
    if not normalized:
        return ""
    if re.match(r"^\d{4}_", normalized):
        return f"year_{normalized}"
    if normalized[0].isdigit():
        return f"column_{normalized}"
    return normalized


def _nearest_left_header_alias(header_values: Sequence[Any], index: int) -> Optional[str]:
    for candidate_index in range(index - 1, -1, -1):
        candidate_alias = _normalize_column_base(header_values[candidate_index])
        if candidate_alias:
            return candidate_alias
    return None


def _build_contextual_duplicate_alias(
    *,
    header_values: Sequence[Any],
    index: int,
    base_name: str,
) -> Optional[str]:
    if base_name.startswith("year_"):
        return None

    if base_name in {"per", "pct", "percent", "percentage"}:
        left_alias = _nearest_left_header_alias(header_values, index)
        if left_alias:
            return f"{left_alias.removeprefix('column_')}_{base_name}"

    left_alias = _nearest_left_header_alias(header_values, index)
    if left_alias and left_alias != base_name:
        return f"{left_alias.removeprefix('column_')}_{base_name}"
    return None


def _normalize_column_name(
    *,
    header_values: Sequence[Any],
    index: int,
    base_occurrences: dict[str, int],
    used_names: dict[str, int],
) -> tuple[str, Optional[ParseWarning]]:
    base_name = _normalize_column_base(header_values[index])
    warning: Optional[ParseWarning] = None

    if not base_name:
        candidate = f"column_{index + 1}"
        counter = 2
        while candidate in used_names:
            candidate = f"column_{index + 1}_{counter}"
            counter += 1
        used_names[candidate] = 1
        warning = ParseWarning(
            code="unnamed_column",
            message=f"Column {index + 1} had no usable header and was auto-named {candidate}.",
            severity=WarningSeverity.WARNING,
        )
        return candidate, warning

    contextual_alias = None
    if base_name in {"per", "pct", "percent", "percentage"}:
        contextual_alias = _build_contextual_duplicate_alias(
            header_values=header_values,
            index=index,
            base_name=base_name,
        )

    occurrence = base_occurrences.get(base_name, 0) + 1
    base_occurrences[base_name] = occurrence

    candidate = contextual_alias or base_name
    if occurrence > 1 or candidate in used_names:
        alias = _build_contextual_duplicate_alias(
            header_values=header_values,
            index=index,
            base_name=base_name,
        )
        if alias:
            candidate = alias
        else:
            candidate = f"{base_name}_{occurrence}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{candidate}_{suffix}"
            suffix += 1
        warning = ParseWarning(
            code="duplicate_column_name",
            message=f"Column name {base_name} was duplicated and renamed to {candidate}.",
            severity=WarningSeverity.WARNING,
        )

    used_names[candidate] = used_names.get(candidate, 0) + 1
    return candidate, warning


def _cluster_indexes(indexes: Iterable[int], *, gap_tolerance: int = 1) -> List[tuple[int, int]]:
    ordered = sorted(set(indexes))
    if not ordered:
        return []
    groups: List[tuple[int, int]] = []
    start = ordered[0]
    prev = ordered[0]
    for current in ordered[1:]:
        if current - prev <= gap_tolerance + 1:
            prev = current
            continue
        groups.append((start, prev))
        start = prev = current
    groups.append((start, prev))
    return groups


def _row_nonempty_indexes(rows: Sequence[Sequence[Any]]) -> list[int]:
    return [idx for idx, row in enumerate(rows) if any(not _is_empty(cell) for cell in row)]


def _col_nonempty_indexes(rows: Sequence[Sequence[Any]]) -> list[int]:
    if not rows:
        return []
    width = max(len(row) for row in rows)
    cols: list[int] = []
    for idx in range(width):
        if any(idx < len(row) and not _is_empty(row[idx]) for row in rows):
            cols.append(idx)
    return cols


def _row_profile(row: Sequence[Any]) -> dict[str, float]:
    non_empty = [cell for cell in row if not _is_empty(cell)]
    if not non_empty:
        return {
            "non_empty_count": 0.0,
            "fill_ratio": 0.0,
            "text_ratio": 0.0,
            "numeric_ratio": 0.0,
        }
    text_values = [value for value in non_empty if isinstance(value, str)]
    numeric_like = [
        value for value in non_empty
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    return {
        "non_empty_count": float(len(non_empty)),
        "fill_ratio": len(non_empty) / max(len(row), 1),
        "text_ratio": len(text_values) / max(len(non_empty), 1),
        "numeric_ratio": len(numeric_like) / max(len(non_empty), 1),
    }


def _estimate_header_row_span(
    block_rows: Sequence[Sequence[Any]],
    *,
    header_index: int,
    max_header_rows: int = 3,
) -> tuple[int, int]:
    header_start_index = header_index
    for candidate_index in range(header_index - 1, max(-1, header_index - max_header_rows), -1):
        row = block_rows[candidate_index]
        profile = _row_profile(row)
        non_empty = [cell for cell in row if not _is_empty(cell)]
        distinct_values = {str(cell).strip() for cell in non_empty if str(cell).strip()}
        has_year_marker = any(_YEAR_ONLY_RE.match(_stringify(cell).strip()) for cell in non_empty)

        is_group_header = (
            profile["non_empty_count"] > 0
            and len(distinct_values) > 1
            and (
                (has_year_marker and profile["text_ratio"] >= 0.15)
                or (profile["numeric_ratio"] <= 0.35 and profile["text_ratio"] >= 0.5)
            )
        )
        if not is_group_header:
            break
        header_start_index = candidate_index
    return header_start_index, (header_index - header_start_index + 1)


def _compose_header_value(header_rows: Sequence[Sequence[Any]], column_index: int) -> str:
    parts: list[str] = []
    for row in header_rows:
        if column_index >= len(row):
            continue
        raw_value = _stringify(row[column_index]).strip()
        if not raw_value:
            continue
        if parts and parts[-1] == raw_value:
            continue
        parts.append(raw_value)
    return " ".join(parts)


class DefaultHeaderDetector:
    def detect_header(self, block_rows: Sequence[Sequence[object]]) -> tuple[int, float, list[str]]:
        candidates = min(len(block_rows), 8)
        best_index = 0
        best_score = -1.0
        reasons: list[str] = []

        for idx in range(candidates):
            row = block_rows[idx]
            non_empty = [cell for cell in row if not _is_empty(cell)]
            if not non_empty:
                continue

            text_values = [value for value in non_empty if isinstance(value, str)]
            numeric_like = [
                value for value in non_empty
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            ]
            fill_ratio = len(non_empty) / max(len(row), 1)
            unique_ratio = len({str(value).strip().lower() for value in non_empty}) / max(len(non_empty), 1)
            text_ratio = len(text_values) / max(len(non_empty), 1)
            numeric_ratio = len(numeric_like) / max(len(non_empty), 1)
            below_density = 0.0
            for later_row in block_rows[idx + 1: idx + 4]:
                below_density += len([cell for cell in later_row if not _is_empty(cell)]) / max(len(later_row), 1)
            below_density = below_density / max(min(len(block_rows[idx + 1: idx + 4]), 3), 1)

            repeated_single_value = len({str(value).strip() for value in non_empty}) == 1 and len(non_empty) > 1
            long_text_penalty = 0.2 if any(len(str(value)) > 40 for value in non_empty) else 0.0

            score = (
                (0.30 * fill_ratio)
                + (0.25 * unique_ratio)
                + (0.25 * text_ratio)
                + (0.20 * min(below_density, 1.0))
                - (0.45 * numeric_ratio)
                - (0.25 if repeated_single_value else 0.0)
                - long_text_penalty
            )

            if score > best_score:
                best_score = score
                best_index = idx
                reasons = [
                    f"fill_ratio={fill_ratio:.2f}",
                    f"text_ratio={text_ratio:.2f}",
                    f"unique_ratio={unique_ratio:.2f}",
                ]

        return best_index, max(best_score, 0.0), reasons


class GridTableDetector:
    def __init__(self, header_detector: Optional[DefaultHeaderDetector] = None) -> None:
        self.header_detector = header_detector or DefaultHeaderDetector()

    def detect_tables(self, grid: SheetGrid) -> list[DetectionResult]:
        row_groups = _cluster_indexes(_row_nonempty_indexes(grid.rows), gap_tolerance=1)
        results: list[DetectionResult] = []
        table_index = 0
        for row_start, row_end in row_groups:
            row_slice = grid.rows[row_start: row_end + 1]
            col_groups = _cluster_indexes(_col_nonempty_indexes(row_slice), gap_tolerance=1)
            for col_start, col_end in col_groups:
                block_rows = [
                    list(row[col_start: col_end + 1])
                    for row in row_slice
                ]
                if len(block_rows) < 2:
                    continue

                header_index, header_score, _ = self.header_detector.detect_header(block_rows)
                block_range = CellRange(
                    start_row=grid.used_range.start_row + row_start,
                    end_row=grid.used_range.start_row + row_end,
                    start_col=grid.used_range.start_col + col_start,
                    end_col=grid.used_range.start_col + col_end,
                )

                warnings: list[ParseWarning] = []
                if header_score < 0.45:
                    warnings.append(
                        ParseWarning(
                            code="low_header_confidence",
                            message="Header row confidence is low for this block.",
                            severity=WarningSeverity.WARNING,
                            sheet_name=grid.sheet_name,
                            context={"score": round(header_score, 3)},
                        )
                    )

                header_start_index, header_row_count = _estimate_header_row_span(
                    block_rows,
                    header_index=header_index,
                )
                title_values = [
                    _stringify(cell).strip()
                    for row in block_rows[:header_start_index]
                    for cell in row
                    if not _is_empty(cell)
                ]
                title = title_values[0] if title_values else None
                table_name_seed = title or f"{grid.sheet_name}_table_{table_index + 1}"
                normalized_name = _sanitize_identifier(table_name_seed) or (
                    f"sheet_{grid.sheet_index + 1}_table_{table_index + 1}"
                )

                results.append(
                    DetectionResult(
                        sheet_name=grid.sheet_name,
                        sheet_index=grid.sheet_index,
                        table_index=table_index,
                        table_name=normalized_name,
                        table_key=f"{grid.sheet_name}:{table_index}:{block_range.start_row}:{block_range.start_col}",
                        header_row_index=header_start_index,
                        block_range=block_range,
                        title=title,
                        confidence=round(min(max(header_score, 0.2), 0.99), 3),
                        header_row_count=header_row_count,
                        warnings=warnings,
                    )
                )
                table_index += 1
        return results


class DefaultSheetNormalizer:
    def normalize(self, grid: SheetGrid, detection: DetectionResult) -> NormalizedTable:
        local_start_row = detection.block_range.start_row - grid.used_range.start_row
        local_end_row = detection.block_range.end_row - grid.used_range.start_row
        local_start_col = detection.block_range.start_col - grid.used_range.start_col
        local_end_col = detection.block_range.end_col - grid.used_range.start_col

        block_rows = [
            list(row[local_start_col: local_end_col + 1])
            for row in grid.rows[local_start_row: local_end_row + 1]
        ]

        header_rows = block_rows[
            detection.header_row_index: detection.header_row_index + detection.header_row_count
        ] if block_rows else []
        header_values = [
            _compose_header_value(header_rows, idx)
            for idx in range(max((len(row) for row in header_rows), default=0))
        ]
        base_occurrences: dict[str, int] = {}
        used_names: dict[str, int] = {}
        columns: list[DetectedColumn] = []
        warnings = list(detection.warnings)
        normalized_headers: list[str] = []

        for idx, header_value in enumerate(header_values):
            column_name, warning = _normalize_column_name(
                header_values=header_values,
                index=idx,
                base_occurrences=base_occurrences,
                used_names=used_names,
            )
            normalized_headers.append(column_name)
            if warning:
                warning.sheet_name = detection.sheet_name
                warning.table_name = detection.table_name
                warnings.append(warning)

        data_rows: list[dict[str, Any]] = []
        data_row_start = detection.header_row_index + detection.header_row_count
        for row in block_rows[data_row_start:]:
            if not any(not _is_empty(cell) for cell in row):
                continue
            row_payload = {
                normalized_headers[idx]: _clean_value(row[idx]) if idx < len(row) else None
                for idx in range(len(normalized_headers))
            }
            data_rows.append(row_payload)

        if not data_rows:
            warnings.append(
                ParseWarning(
                    code="empty_table_rows",
                    message="Detected a table block but found no data rows below the header.",
                    severity=WarningSeverity.WARNING,
                    sheet_name=detection.sheet_name,
                    table_name=detection.table_name,
                )
            )

        for idx, column_name in enumerate(normalized_headers):
            sample_values = [
                _stringify(row.get(column_name))
                for row in data_rows
                if row.get(column_name) is not None
            ][:5]
            columns.append(
                DetectedColumn(
                    name=column_name,
                    source_header=_stringify(header_values[idx]).strip() or None,
                    inferred_type="TEXT",
                    nullable=any(row.get(column_name) is None for row in data_rows) or not data_rows,
                    sample_values=[value for value in sample_values if value],
                    confidence=detection.confidence,
                )
            )

        confidence = detection.confidence
        if warnings:
            confidence = max(0.1, round(confidence - min(len(warnings) * 0.05, 0.25), 3))

        return NormalizedTable(
            detection=detection,
            columns=columns,
            rows=data_rows,
            confidence=confidence,
            warnings=warnings,
        )


class DefaultSchemaProfiler:
    def profile(self, table: NormalizedTable) -> NormalizedTable:
        profiled_columns: list[DetectedColumn] = []
        for column in table.columns:
            values = [row.get(column.name) for row in table.rows if row.get(column.name) is not None]
            inferred_type, confidence = self._infer_type(values)
            profiled_columns.append(
                DetectedColumn(
                    name=column.name,
                    source_header=column.source_header,
                    inferred_type=inferred_type,
                    nullable=column.nullable,
                    sample_values=column.sample_values,
                    confidence=confidence,
                )
            )

        table.columns = profiled_columns
        if profiled_columns:
            table.confidence = round(
                (table.confidence + sum(column.confidence for column in profiled_columns) / len(profiled_columns)) / 2,
                3,
            )
        return table

    def _infer_type(self, values: Sequence[Any]) -> tuple[str, float]:
        if not values:
            return "TEXT", 0.3
        non_null_count = len(values)
        bool_count = sum(isinstance(value, bool) for value in values)
        int_count = sum(isinstance(value, int) and not isinstance(value, bool) for value in values)
        float_count = sum(isinstance(value, float) for value in values)
        date_count = sum(isinstance(value, date) and not isinstance(value, datetime) for value in values)
        datetime_count = sum(isinstance(value, datetime) for value in values)

        if bool_count == non_null_count:
            return "BOOLEAN", 0.95
        if datetime_count == non_null_count:
            return "TIMESTAMP", 0.95
        if date_count == non_null_count:
            return "DATE", 0.95
        if int_count == non_null_count:
            return "BIGINT", 0.9
        if int_count + float_count == non_null_count:
            return "DOUBLE", 0.85

        numeric_like = 0
        datetime_like = 0
        for value in values:
            if isinstance(value, str):
                stripped = value.strip()
                if not stripped:
                    continue
                try:
                    float(stripped.replace(",", ""))
                    numeric_like += 1
                    continue
                except Exception:
                    pass
                try:
                    datetime.fromisoformat(stripped)
                    datetime_like += 1
                except Exception:
                    pass
        if numeric_like == non_null_count:
            return "DOUBLE", 0.7
        if datetime_like == non_null_count:
            return "TIMESTAMP", 0.65
        return "TEXT", 0.8


def _trim_matrix(rows: List[List[Any]]) -> tuple[List[List[Any]], CellRange]:
    used_rows = _row_nonempty_indexes(rows)
    used_cols = _col_nonempty_indexes(rows)
    if not used_rows or not used_cols:
        return [], CellRange(start_row=1, end_row=1, start_col=1, end_col=1)
    min_row, max_row = min(used_rows), max(used_rows)
    min_col, max_col = min(used_cols), max(used_cols)
    trimmed = [
        [row[col] if col < len(row) else None for col in range(min_col, max_col + 1)]
        for row in rows[min_row: max_row + 1]
    ]
    return trimmed, CellRange(
        start_row=min_row + 1,
        end_row=max_row + 1,
        start_col=min_col + 1,
        end_col=max_col + 1,
    )


def _extract_sheet_grid_from_workbook(path: str) -> List[SheetGrid]:
    workbook = load_workbook(path, data_only=True)
    grids: list[SheetGrid] = []
    for sheet_index, worksheet in enumerate(workbook.worksheets):
        merged_value_map: dict[tuple[int, int], Any] = {}
        for merged_range in worksheet.merged_cells.ranges:
            start_cell = worksheet.cell(merged_range.min_row, merged_range.min_col).value
            for row in range(merged_range.min_row, merged_range.max_row + 1):
                for col in range(merged_range.min_col, merged_range.max_col + 1):
                    merged_value_map[(row, col)] = start_cell

        raw_rows: list[list[Any]] = []
        for row_idx in range(1, worksheet.max_row + 1):
            current_row: list[Any] = []
            for col_idx in range(1, worksheet.max_column + 1):
                value = worksheet.cell(row_idx, col_idx).value
                if value is None and (row_idx, col_idx) in merged_value_map:
                    value = merged_value_map[(row_idx, col_idx)]
                current_row.append(_clean_value(value))
            raw_rows.append(current_row)

        trimmed_rows, used_range = _trim_matrix(raw_rows)
        if trimmed_rows:
            grids.append(
                SheetGrid(
                    sheet_name=worksheet.title,
                    sheet_index=sheet_index,
                    rows=trimmed_rows,
                    used_range=used_range,
                )
            )
    workbook.close()
    return grids


def _extract_sheet_grid_from_csv(path: str) -> List[SheetGrid]:
    import pandas as pd

    raw_bytes = Path(path).read_bytes()
    if raw_bytes.startswith(b"\x1f\x8b"):
        raw_bytes = gzip.decompress(raw_bytes)

    last_error: Optional[Exception] = None
    frame = None
    for encoding in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            decoded_text = raw_bytes.decode(encoding)
            frame = pd.read_csv(
                io.StringIO(decoded_text),
                header=None,
                dtype=object,
                keep_default_na=False,
                sep=None,
                engine="python",
            )
            break
        except (UnicodeDecodeError, pd.errors.ParserError) as exc:
            last_error = exc

    if frame is None:
        if last_error is not None:
            raise last_error
        raise ValueError("Unable to decode CSV content.")

    rows = [[_clean_value(value) for value in row] for row in frame.values.tolist()]
    trimmed_rows, used_range = _trim_matrix(rows)
    if not trimmed_rows:
        return []
    return [
        SheetGrid(
            sheet_name="sheet1",
            sheet_index=0,
            rows=trimmed_rows,
            used_range=used_range,
        )
    ]


class SpreadsheetParsingPipeline:
    def __init__(
        self,
        *,
        table_detector: Optional[GridTableDetector] = None,
        normalizer: Optional[DefaultSheetNormalizer] = None,
        profiler: Optional[DefaultSchemaProfiler] = None,
    ) -> None:
        self.table_detector = table_detector or GridTableDetector()
        self.normalizer = normalizer or DefaultSheetNormalizer()
        self.profiler = profiler or DefaultSchemaProfiler()

    def parse(self, *, file_handle, mode: ParseMode, parser_version: str) -> ParseResult:
        if file_handle.file_format == FileFormat.CSV:
            grids = _extract_sheet_grid_from_csv(str(file_handle.local_path))
        else:
            grids = _extract_sheet_grid_from_workbook(str(file_handle.local_path))

        tables: list[NormalizedTable] = []
        sheet_results: list[SheetParseResult] = []
        warnings: list[ParseWarning] = []

        for grid in grids:
            detected = self.table_detector.detect_tables(grid)
            sheet_tables: list[NormalizedTable] = []
            sheet_warnings: list[ParseWarning] = []
            for detection in detected:
                normalized = self.normalizer.normalize(grid, detection)
                profiled = self.profiler.profile(normalized)
                tables.append(profiled)
                sheet_tables.append(profiled)
                sheet_warnings.extend(profiled.warnings)
            if not detected:
                sheet_warnings.append(
                    ParseWarning(
                        code="no_table_detected",
                        message="No structured table block could be detected in this sheet.",
                        severity=WarningSeverity.WARNING,
                        sheet_name=grid.sheet_name,
                    )
                )
            warnings.extend(sheet_warnings)
            sheet_results.append(
                SheetParseResult(
                    sheet_name=grid.sheet_name,
                    sheet_index=grid.sheet_index,
                    used_range=grid.used_range,
                    table_count=len(sheet_tables),
                    row_count=len(grid.rows),
                    column_count=max((len(row) for row in grid.rows), default=0),
                    confidence=round(
                        sum(table.confidence for table in sheet_tables) / max(len(sheet_tables), 1),
                        3,
                    ) if sheet_tables else 0.0,
                    warnings=sheet_warnings,
                )
            )

        overall_confidence = round(sum(table.confidence for table in tables) / max(len(tables), 1), 3) if tables else 0.0
        requires_review = overall_confidence < 0.55 or any(
            warning.severity == WarningSeverity.ERROR for warning in warnings
        ) or any(warning.code == "no_table_detected" for warning in warnings)

        return ParseResult(
            file_handle=file_handle,
            mode=mode,
            parser_version=parser_version,
            tables=tables,
            sheets=sheet_results,
            warnings=warnings,
            confidence=overall_confidence,
            requires_review=requires_review,
        )
