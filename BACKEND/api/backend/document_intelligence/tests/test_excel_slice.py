"""Excel slice-1: schema, fixture, parse, cell provenance, retrieval."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from document_intelligence.excel_fixture import build_financials_qa_workbook
from document_intelligence.chunking import chunk_document
from document_intelligence.excel_citations import (
    excel_cell_reference,
    format_workbook_citation,
    format_workbook_table_citation,
)
from document_intelligence.excel_mapping import parsed_from_openpyxl
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentTable, ParsedDocument, TableCell, TableCellCitation
from document_intelligence.parsers import normalize_docling_dict

FIXTURE_DIR = Path(__file__).parent / "fixtures"


def test_workbook_citation_format():
    assert (
        format_workbook_citation(
            filename="financials.xlsx",
            sheet_name="Revenue",
            table_id="table-0",
            row=3,
            col=2,
        )
        == "financials.xlsx sheet:Revenue table:table-0 r3c2"
    )
    assert (
        format_workbook_citation(
            filename="report.xlsx",
            sheet_name="Revenue",
            table_id="table-0",
            row=3,
            col=2,
            row_end=5,
            col_end=4,
        )
        == "report.xlsx sheet:Revenue table:table-0 r3c2-r5c4"
    )
    assert (
        format_workbook_table_citation(
            filename="financials.xlsx",
            sheet_name="Revenue",
            table_id="table-0",
        )
        == "financials.xlsx sheet:Revenue table:table-0"
    )
    assert excel_cell_reference(2, 1) == "B3"


def test_table_cell_citation_workbook_vs_pdf():
    wb = TableCellCitation(
        table_id="table-0",
        workbook_table_id="table-0",
        row=1,
        col=1,
        text="1250000",
        sheet_name="Revenue",
    )
    assert (
        wb.format(filename="financials.xlsx")
        == "financials.xlsx sheet:Revenue table:table-0 r1c1"
    )
    pdf = TableCellCitation(
        table_id="table-0",
        row=1,
        col=1,
        text="10",
        page=4,
        line_start=5,
    )
    assert "p.4" in pdf.format(filename="report.pdf")
    assert "sheet:" not in pdf.format(filename="report.pdf")


def test_financials_fixture_parse_provenance(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    parsed = parsed_from_openpyxl(xlsx, document_id="fin1", filename="financials.xlsx")

    assert parsed.source_kind == "xlsx"
    assert parsed.filename == "financials.xlsx"
    assert len(parsed.tables) >= 4  # hidden sheet skipped
    assert any("hidden sheet skipped" in e for e in parsed.errors)

    revenue = next(t for t in parsed.tables if t.sheet_name == "Revenue")
    assert revenue.workbook_table_id == "table-0"
    q1_sales = next(
        c for c in revenue.cells if c.row == 1 and c.col == 1
    )
    assert q1_sales.text == "1250000"
    assert q1_sales.cell_reference == "B2"
    assert q1_sales.sheet_name == "Revenue"

    blank = next(c for c in revenue.cells if c.row == 3 and c.col == 1)
    assert blank.text == ""

    expenses = next(t for t in parsed.tables if t.sheet_name == "Expenses")
    cafe = next(c for c in expenses.cells if "café" in c.text)
    assert cafe.sheet_name == "Expenses"


def test_excel_chunking_workbook_citations(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    parsed = parsed_from_openpyxl(xlsx, document_id="fin1", filename="financials.xlsx")
    pack = chunk_document(parsed, max_chars=4000)

    revenue_chunks = [
        c
        for c in pack.chunks
        if c.table_id and any(
            t.sheet_name == "Revenue" and t.table_id == c.table_id for t in parsed.tables
        )
    ]
    assert revenue_chunks
    chunk = revenue_chunks[0]
    assert "sheet:Revenue" in chunk.citation
    assert "table:table-0" in chunk.citation
    assert "p." not in chunk.citation
    pins = [p.format(filename="financials.xlsx") for p in chunk.table_cell_citations]
    assert any("sheet:Revenue" in p and "r1c1" in p for p in pins)


def test_excel_retrieval_q1_sales(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    parsed = parsed_from_openpyxl(xlsx, document_id="fin1", filename="financials.xlsx")
    pack = chunk_document(parsed, max_chars=4000)
    index = ChunkIndex.build(pack, with_dense=False)

    hits = index.search("Q1 sales revenue", top_k=3, mode="bm25")
    assert hits
    top = hits[0]
    assert "1250000" in top["text_preview"]
    assert "sheet:Revenue" in top["citation"]
    pins = top["table_cell_citations"]
    assert pins
    assert any(
        "financials.xlsx" in p and "sheet:Revenue" in p and "r1c1" in p for p in pins
    )


def test_excel_large_table_splits_with_header(tmp_path: Path):
    import openpyxl

    path = tmp_path / "large.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Large"
    ws.append(["ID", "Value"])
    for i in range(1, 201):
        ws.append([f"row-{i}", f"value-{i}"])
    wb.save(path)

    parsed = parsed_from_openpyxl(path, document_id="lg", filename="large.xlsx")
    pack = chunk_document(parsed, max_chars=120)
    table_chunks = [c for c in pack.chunks if c.table_id]
    assert len(table_chunks) > 1
    for c in table_chunks[1:]:
        assert c.is_continuation
        assert "ID" in c.text.splitlines()[0] or "ID | Value" in c.text


def test_pdf_citations_unchanged_after_workbook_fields():
    table = DocumentTable(
        table_id="table-0",
        page_start=4,
        line_start=5,
        rows=2,
        columns=2,
        cells=[
            TableCell(row=1, col=1, text="10", page=4, line_start=5),
        ],
    )
    assert "p.4" in table.citation(filename="report.pdf", row=1, col=1)
    assert "sheet:" not in table.citation(filename="report.pdf", row=1, col=1)


def test_docling_xlsx_sheet_enrichment():
    raw = {
        "pages": {
            "0": {"sheet_name": "Revenue"},
            "1": {"sheet_name": "Expenses"},
        },
        "texts": [],
        "tables": [
            {
                "self_ref": "#/tables/0",
                "prov": [{"page_no": 1}],
                "data": {
                    "grid": [[{"text": "A"}, {"text": "B"}]],
                    "num_rows": 1,
                    "num_cols": 2,
                },
            },
            {
                "self_ref": "#/tables/1",
                "prov": [{"page_no": 2}],
                "data": {
                    "grid": [[{"text": "Payroll"}, {"text": "450000"}]],
                    "num_rows": 1,
                    "num_cols": 2,
                },
            },
        ],
    }
    parsed = normalize_docling_dict(
        raw,
        document_id="x1",
        filename="financials.xlsx",
        parser_version="test",
    )
    assert parsed.source_kind == "xlsx"
    assert parsed.tables[0].sheet_name == "Revenue"
    assert parsed.tables[0].workbook_table_id == "table-0"
    assert parsed.tables[1].sheet_name == "Expenses"
    assert parsed.tables[1].workbook_table_id == "table-0"
    cite = parsed.tables[0].citation(filename="financials.xlsx", row=0, col=1)
    assert cite == "financials.xlsx sheet:Revenue table:table-0 r0c1"


@pytest.mark.skipif(
    not (FIXTURE_DIR / "docling_sample.json").exists(),
    reason="pdf fixture only",
)
def test_docling_pdf_fixture_still_passes():
    raw = json.loads((FIXTURE_DIR / "docling_sample.json").read_text(encoding="utf-8"))
    parsed = normalize_docling_dict(
        raw,
        document_id="fixture_doc",
        filename="fixture.pdf",
        parser_version="test",
    )
    assert parsed.source_kind == "pdf"
    assert "p.1" in parsed.blocks[0].citation(filename=parsed.filename)


def test_docling_parse_xlsx_if_available(tmp_path: Path):
    pytest.importorskip("docling")
    from document_intelligence.parsers import parse_file

    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    parsed, raw = parse_file(xlsx, document_id="fin_docling")
    assert parsed.errors == [] or any("xlsx" in e for e in parsed.errors)
    assert parsed.tables, "Docling should emit at least one table from XLSX"
    if parsed.tables[0].sheet_name:
        assert parsed.tables[0].cells
        cite = parsed.tables[0].citation(filename="financials_qa.xlsx", row=0, col=0)
        assert "sheet:" in cite
