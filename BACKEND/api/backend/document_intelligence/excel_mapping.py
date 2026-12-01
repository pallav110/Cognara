"""XLSX → ParsedDocument mapping (openpyxl test path + Docling post-enrichment)."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from document_intelligence.excel_citations import excel_cell_reference, is_workbook_filename
from document_intelligence.models import (
    DocumentBlock,
    DocumentTable,
    ParsedDocument,
    TableCell,
)

PARSER_NAME = "openpyxl"


def infer_source_kind(filename: str) -> Optional[str]:
    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        return "pdf"
    if lower.endswith((".xlsx", ".xlsm", ".xls")):
        return "xlsx"
    if lower.endswith(".docx"):
        return "docx"
    return None


def sheet_names_from_docling_raw(raw: dict[str, Any]) -> dict[int, str]:
    """Map 1-based sheet/page index → sheet name from Docling export."""
    names: dict[int, str] = {}
    pages = raw.get("pages") or {}
    if isinstance(pages, dict):
        for key, page in pages.items():
            if not isinstance(page, dict):
                continue
            name = (
                page.get("sheet_name")
                or page.get("name")
                or page.get("title")
                or page.get("label")
            )
            try:
                idx = int(key) + 1 if str(key).isdigit() else int(key)
            except (TypeError, ValueError):
                idx = len(names) + 1
            if name:
                names[idx] = str(name)
            elif not str(key).isdigit():
                names[idx] = str(key)
    meta = raw.get("metadata") or raw.get("meta") or {}
    if isinstance(meta, dict):
        sheets = meta.get("sheets") or meta.get("sheet_names")
        if isinstance(sheets, list):
            for i, s in enumerate(sheets, start=1):
                if i not in names and s:
                    names[i] = str(s)
    return names


def sheet_names_from_workbook(path: Path) -> tuple[dict[int, str], list[str]]:
    """Recover visible worksheet names when Docling omits XLSX metadata."""
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True, data_only=False)
    names: dict[int, str] = {}
    errors: list[str] = []
    visible_index = 0
    for worksheet in workbook.worksheets:
        if worksheet.sheet_state == "hidden":
            errors.append(f"hidden sheet skipped: {worksheet.title}")
            continue
        visible_index += 1
        names[visible_index] = worksheet.title
    return names, errors


def _cell_text(
    value: Any,
    number_format: str = "",
    *,
    is_formula: bool = False,
    sheet_name: str = "",
    cell_reference: str = "",
    errors: Optional[list[str]] = None,
) -> str:
    if value is None:
        if is_formula and errors is not None:
            errors.append(
                f"formula without cached value: {sheet_name}!{cell_reference}"
            )
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (date, datetime)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, float) and number_format and "%" in number_format:
        return f"{value * 100:.2f}%"
    return str(value)


def parsed_from_openpyxl(
    path: Path,
    *,
    document_id: str,
    filename: Optional[str] = None,
) -> ParsedDocument:
    """Build ParsedDocument from an XLSX workbook (tests + gold fixtures)."""
    import openpyxl

    fname = filename or path.name
    wb = openpyxl.load_workbook(path, data_only=True)
    wb_formulas = openpyxl.load_workbook(path, data_only=False)
    errors: list[str] = []
    tables: list[DocumentTable] = []
    blocks: list[DocumentBlock] = []
    table_i = 0

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        ws_f = wb_formulas[sheet_name]
        if ws.sheet_state == "hidden":
            errors.append(f"hidden sheet skipped: {sheet_name}")
            continue

        merged = list(ws.merged_cells.ranges)
        if merged:
            errors.append(
                f"merged cells on sheet {sheet_name!r} ({len(merged)} range(s)) — "
                "values taken from top-left cell only"
            )

        max_row = ws.max_row or 0
        max_col = ws.max_column or 0
        if max_row == 0 or max_col == 0:
            continue

        if max_row >= 1:
            header_vals = [
                ws.cell(row=1, column=c + 1).value for c in range(max_col)
            ]
            non_empty = [str(h) for h in header_vals if h is not None and str(h).strip()]
            if len(non_empty) != len(set(non_empty)):
                errors.append(f"duplicate column names on sheet {sheet_name!r}")

        cells: list[TableCell] = []
        for r in range(max_row):
            for c in range(max_col):
                cell = ws.cell(row=r + 1, column=c + 1)
                cell_f = ws_f.cell(row=r + 1, column=c + 1)
                ref = excel_cell_reference(r, c)
                is_formula = getattr(cell_f, "data_type", "") == "f"
                text = _cell_text(
                    cell.value,
                    str(cell.number_format or ""),
                    is_formula=is_formula,
                    sheet_name=sheet_name,
                    cell_reference=ref,
                    errors=errors,
                )
                cells.append(
                    TableCell(
                        row=r,
                        col=c,
                        text=text,
                        sheet_name=sheet_name,
                        cell_reference=excel_cell_reference(r, c),
                    )
                )

        locator = f"#/sheets/{sheet_name}"
        table_id = f"table-{table_i}"
        table = DocumentTable(
            table_id=table_id,
            workbook_table_id="table-0",
            sheet_name=sheet_name,
            page_start=table_i + 1,
            page_end=table_i + 1,
            rows=max_row,
            columns=max_col,
            cells=cells,
            source_locator=locator,
        )
        tables.append(table)
        blocks.append(
            DocumentBlock(
                block_id=f"table-block-{table_i}",
                content_type="table",
                text="",
                page_start=table_i + 1,
                page_end=table_i + 1,
                source_locator=locator,
            )
        )
        table_i += 1

    return ParsedDocument(
        document_id=document_id,
        filename=fname,
        parser_name=PARSER_NAME,
        pages_count=len(tables),
        source_kind="xlsx",
        block_order="sheet_order",
        blocks=blocks,
        tables=tables,
        errors=errors,
    )


def enrich_xlsx_tables_from_docling(
    raw: dict[str, Any],
    tables: list[DocumentTable],
    *,
    filename: str,
    errors: list[str],
) -> None:
    """Attach sheet/cell provenance to Docling tables when parsing XLSX."""
    if not is_workbook_filename(filename):
        return

    sheet_names = sheet_names_from_docling_raw(raw)
    if not sheet_names:
        errors.append("xlsx: no sheet names found in Docling export metadata")

    per_sheet_counter: dict[str, int] = {}
    for table in tables:
        page = table.page_start
        sheet = sheet_names.get(page) if page is not None else None
        if not sheet and page is not None:
            errors.append(
                f"xlsx: table {table.table_id} page_start={page} has no sheet name mapping"
            )
            sheet = f"sheet-{page}"
        if sheet:
            table.sheet_name = sheet
            idx = per_sheet_counter.get(sheet, 0)
            wb_tid = f"table-{idx}"
            table.workbook_table_id = wb_tid
            per_sheet_counter[sheet] = idx + 1
            for cell in table.cells:
                cell.sheet_name = sheet
                cell.cell_reference = excel_cell_reference(cell.row, cell.col)
