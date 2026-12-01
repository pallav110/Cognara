"""Workbook (XLSX) citation formatting — separate from PDF page/line citations."""
from __future__ import annotations

from typing import Optional


def excel_cell_reference(row: int, col: int) -> str:
    """0-based row/col → Excel-style reference (e.g. r2c1 → C3)."""
    letters = ""
    c = col
    while True:
        letters = chr(ord("A") + (c % 26)) + letters
        c = c // 26 - 1
        if c < 0:
            break
    return f"{letters}{row + 1}"


def format_workbook_table_citation(
    *,
    filename: str,
    sheet_name: str,
    table_id: str,
) -> str:
    """Table-level pin without a specific cell."""
    return f"{filename} sheet:{sheet_name} table:{table_id}"


def format_workbook_citation(
    *,
    filename: str,
    sheet_name: str,
    table_id: str,
    row: int,
    col: int,
    row_end: Optional[int] = None,
    col_end: Optional[int] = None,
) -> str:
    """e.g. `financials.xlsx sheet:Revenue table:table-0 r3c2` or range `r3c2-r5c4`."""
    cell = f"r{row}c{col}"
    if row_end is not None and col_end is not None and (
        row_end != row or col_end != col
    ):
        cell = f"r{row}c{col}-r{row_end}c{col_end}"
    parts = [filename, f"sheet:{sheet_name}", f"table:{table_id}", cell]
    return " ".join(p for p in parts if p)


def is_workbook_filename(filename: str) -> bool:
    return (filename or "").lower().endswith((".xlsx", ".xlsm", ".xls"))
