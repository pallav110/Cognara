"""Parser-neutral document schema for the document_intelligence benchmark.

Page numbers are 1-based. Line numbers are 1-based *reading-order on that page*,
assigned in `blocks[]` order (`block_order=docling_body` when body walk succeeds).
Docling does not emit printer line numbers — missing provenance stays None/empty.
Optional fields (charspan, bbox, citations, rich content_type) are unvalidated until
a real Docling PDF parse is inspected.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from document_intelligence.excel_citations import (
    format_workbook_citation,
    format_workbook_table_citation,
    is_workbook_filename,
)


ContentType = Literal[
    "heading",
    "paragraph",
    "table",
    "figure",
    "list",
    "caption",
    "formula",
    "code",
    "other",
]


class BBox(BaseModel):
    l: float
    t: float
    r: float
    b: float
    coord_origin: str = ""  # e.g. BOTTOMLEFT from Docling when present


class DocumentBlock(BaseModel):
    block_id: str
    content_type: ContentType = "other"
    text: str = ""
    page_start: Optional[int] = None  # 1-based
    page_end: Optional[int] = None
    line_start: Optional[int] = None  # 1-based reading-order on page_start
    line_end: Optional[int] = None
    charspan_start: Optional[int] = None  # Docling charspan within item text
    charspan_end: Optional[int] = None
    bbox: Optional[BBox] = None
    source_locator: str = ""

    def citation(self, *, filename: str = "") -> str:
        """Human citation, e.g. `report.pdf p.2 l.5-6`."""
        return format_citation(
            filename=filename,
            page=self.page_start,
            line_start=self.line_start,
            line_end=self.line_end,
        )


class TableCell(BaseModel):
    row: int
    col: int
    text: str = ""
    row_span: int = 1
    col_span: int = 1
    page: Optional[int] = None
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    bbox: Optional[BBox] = None
    sheet_name: Optional[str] = None
    cell_reference: Optional[str] = None


class DocumentTable(BaseModel):
    table_id: str
    page_start: Optional[int] = None
    page_end: Optional[int] = None
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    caption: str = ""
    rows: int = 0
    columns: int = 0
    cells: list[TableCell] = Field(default_factory=list)
    bbox: Optional[BBox] = None
    source_locator: str = ""
    sheet_name: Optional[str] = None
    workbook_table_id: Optional[str] = None

    def citation(self, *, filename: str = "", row: Optional[int] = None, col: Optional[int] = None) -> str:
        table_id = self.workbook_table_id or self.table_id
        if self.sheet_name and is_workbook_filename(filename):
            if row is None:
                return format_workbook_table_citation(
                    filename=filename,
                    sheet_name=self.sheet_name,
                    table_id=table_id,
                )
            return format_workbook_citation(
                filename=filename,
                sheet_name=self.sheet_name,
                table_id=table_id,
                row=row,
                col=col or 0,
            )
        base = format_citation(
            filename=filename,
            page=self.page_start,
            line_start=self.line_start,
            line_end=self.line_end,
        )
        if row is None:
            return f"{base} table:{table_id}" if base else f"table:{table_id}"
        cell = f"r{row}"
        if col is not None:
            cell += f"c{col}"
        return f"{base} table:{table_id} {cell}".strip()


class Citation(BaseModel):
    """Pin for answers / reports — page + reading-order lines (+ optional table cell)."""

    document_id: str = ""
    filename: str = ""
    page: Optional[int] = None
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    block_id: str = ""
    table_id: str = ""
    row: Optional[int] = None
    col: Optional[int] = None
    quote: str = ""
    source_locator: str = ""
    sheet_name: Optional[str] = None
    cell_reference: Optional[str] = None
    workbook_table_id: Optional[str] = None

    def format(self) -> str:
        if self.sheet_name and is_workbook_filename(self.filename):
            return format_workbook_citation(
                filename=self.filename,
                sheet_name=self.sheet_name,
                table_id=self.workbook_table_id or self.table_id,
                row=int(self.row or 0),
                col=int(self.col or 0),
            )
        base = format_citation(
            filename=self.filename,
            page=self.page,
            line_start=self.line_start,
            line_end=self.line_end,
        )
        if self.table_id:
            cell = ""
            if self.row is not None:
                cell = f" r{self.row}"
                if self.col is not None:
                    cell += f"c{self.col}"
            extra = f" table:{self.table_id}{cell}"
            return f"{base}{extra}".strip() if base else extra.strip()
        return base


def format_citation(
    *,
    filename: str = "",
    page: Optional[int] = None,
    line_start: Optional[int] = None,
    line_end: Optional[int] = None,
) -> str:
    parts: list[str] = []
    if filename:
        parts.append(filename)
    if page is not None:
        parts.append(f"p.{page}")
    if line_start is not None:
        if line_end is not None and line_end != line_start:
            parts.append(f"l.{line_start}-{line_end}")
        else:
            parts.append(f"l.{line_start}")
    return " ".join(parts)


class ParsedDocument(BaseModel):
    document_id: str
    filename: str
    parser_name: str
    parser_version: str = ""
    parse_started_at: str = ""
    parse_seconds: Optional[float] = None
    pages_count: int = 0
    line_numbering: str = "reading_order_on_page"
    """How line_* were assigned. Not PDF printer line numbers."""
    block_order: str = "unknown"
    """docling_body | by_kind_fallback — whether blocks[] preserve Docling order."""
    blocks: list[DocumentBlock] = Field(default_factory=list)
    tables: list[DocumentTable] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    source_kind: Optional[Literal["pdf", "docx", "xlsx"]] = None
    """Inferred from filename when not set by the parser."""
    pipeline_settings: dict[str, Any] = Field(default_factory=dict)
    """How the text was extracted, e.g. `{"do_ocr": false}`.

    Provenance, not inference: a reader of a citation can then tell whether the
    passage came from the PDF's own text layer or from OCR. An empty dict means
    the parser did not report it; callers must not assume either way.
    """

    def cite_block(self, block_id: str) -> Optional[Citation]:
        for b in self.blocks:
            if b.block_id == block_id:
                return Citation(
                    document_id=self.document_id,
                    filename=self.filename,
                    page=b.page_start,
                    line_start=b.line_start,
                    line_end=b.line_end,
                    block_id=b.block_id,
                    quote=(b.text or "")[:240],
                    source_locator=b.source_locator,
                )
        return None


class BlockCitation(BaseModel):
    """Per-block pin inside a chunk (needed when a chunk spans pages)."""

    block_id: str
    page: Optional[int] = None
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    content_type: ContentType = "other"
    text: str = ""
    """Source text for this block — used for page-specific gold checks."""


class TableCellCitation(BaseModel):
    """Cell-level pin for table-derived chunks (supports rNcM citations)."""

    table_id: str
    row: int
    col: int
    text: str = ""
    page: Optional[int] = None
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    sheet_name: Optional[str] = None
    cell_reference: Optional[str] = None
    workbook_table_id: Optional[str] = None

    def format(self, *, filename: str = "") -> str:
        """PDF: `file.pdf p.4 l.5 table:table-0 r1c0`. XLSX: workbook cell pin."""
        if self.sheet_name and is_workbook_filename(filename):
            return format_workbook_citation(
                filename=filename,
                sheet_name=self.sheet_name,
                table_id=self.workbook_table_id or self.table_id,
                row=self.row,
                col=self.col,
            )
        base = format_citation(
            filename=filename,
            page=self.page,
            line_start=self.line_start,
            line_end=self.line_end,
        )
        cell = f"table:{self.table_id} r{self.row}c{self.col}"
        return f"{base} {cell}".strip() if base else cell


class DocumentChunk(BaseModel):
    """Phase-2 retrieval unit. Does not alter ParsedDocument."""

    chunk_id: str
    document_id: str
    filename: str
    policy: str
    text: str
    char_count: int
    max_chars_budget: int
    page_start: Optional[int] = None
    page_end: Optional[int] = None
    line_start: Optional[int] = None
    """Only meaningful when page_start == page_end; else use block_citations."""
    line_end: Optional[int] = None
    block_ids: list[str] = Field(default_factory=list)
    block_citations: list[BlockCitation] = Field(default_factory=list)
    table_cell_citations: list[TableCellCitation] = Field(default_factory=list)
    heading_text: str = ""
    is_continuation: bool = False
    table_id: str = ""
    citation: str = ""
    figure_id: str = ""
    """Set when this chunk is a figure's description rather than prose.

    A figure's caption and model-written description are the only text that
    describes the picture, so they are indexed as their own chunk. The id
    links the chunk to the stored PNG, which is what lets the chat show the
    image that answered the question.
    """


class ChunkPack(BaseModel):
    document_id: str
    filename: str
    policy: str
    max_chars_budget: int
    chunk_count: int
    chunks: list[DocumentChunk] = Field(default_factory=list)


class GoldSpec(BaseModel):
    expected_pages: Optional[int] = None
    must_find_text: list[str] = Field(default_factory=list)
    """Phrases that must appear anywhere in extracted text."""
    must_find_text_on_page: list[dict[str, Any]] = Field(default_factory=list)
    """Stronger: [{"text": "Risk Factors", "page": 12}, ...]."""
    must_find_text_on_page_line: list[dict[str, Any]] = Field(default_factory=list)
    """Strongest auto check: [{"text": "...", "page": 2, "line": 5}, ...]."""
    must_find_tables: Optional[int] = None
    """Table *count* only — does not assert cell correctness."""
    notes: str = ""


class ManifestEntry(BaseModel):
    id: str
    path: str
    type: str = "pdf"
    tags: list[str] = Field(default_factory=list)
    gold: GoldSpec = Field(default_factory=GoldSpec)
