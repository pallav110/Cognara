"""Docling-only document parsing. No alternate parser adapters in this module."""
from __future__ import annotations

import importlib.metadata
import inspect
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union

from document_intelligence.excel_citations import excel_cell_reference, is_workbook_filename
from document_intelligence.excel_mapping import (
    enrich_xlsx_tables_from_docling,
    infer_source_kind,
    sheet_names_from_docling_raw,
    sheet_names_from_workbook,
)
from document_intelligence.models import (
    BBox,
    DocumentBlock,
    DocumentTable,
    ParsedDocument,
    TableCell,
)
from document_intelligence.text_parser import is_plain_text_format

PARSER_NAME = "docling"

_LABEL_TO_TYPE = {
    "title": "heading",
    "section_header": "heading",
    "paragraph": "paragraph",
    "text": "paragraph",
    "list_item": "list",
    "caption": "caption",
    "formula": "formula",
    "code": "code",
    "picture": "figure",
    "table": "table",
}


def docling_version() -> str:
    try:
        return importlib.metadata.version("docling")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _bbox_from(obj: Any) -> Optional[BBox]:
    if obj is None:
        return None
    if isinstance(obj, dict):
        keys = ("l", "t", "r", "b")
        if all(k in obj for k in keys):
            origin = str(obj.get("coord_origin") or "")
            return BBox(
                l=float(obj["l"]),
                t=float(obj["t"]),
                r=float(obj["r"]),
                b=float(obj["b"]),
                coord_origin=origin,
            )
        return None
    try:
        origin = str(getattr(obj, "coord_origin", "") or "")
        return BBox(
            l=float(obj.l),
            t=float(obj.t),
            r=float(obj.r),
            b=float(obj.b),
            coord_origin=origin,
        )
    except (AttributeError, TypeError, ValueError):
        return None


def _charspan_from(prov_item: Any) -> tuple[Optional[int], Optional[int]]:
    raw = (
        prov_item.get("charspan")
        if isinstance(prov_item, dict)
        else getattr(prov_item, "charspan", None)
    )
    if not raw or len(raw) < 2:
        return None, None
    try:
        return int(raw[0]), int(raw[1])
    except (TypeError, ValueError):
        return None, None


def _prov_fields(
    prov: Any,
) -> tuple[Optional[int], Optional[int], Optional[BBox], Optional[int], Optional[int]]:
    """page_start, page_end, bbox, charspan_start, charspan_end from Docling prov list."""
    if not prov:
        return None, None, None, None, None
    pages: list[int] = []
    first_bbox: Optional[BBox] = None
    cs0: Optional[int] = None
    cs1: Optional[int] = None
    for p in prov:
        page_no = p.get("page_no") if isinstance(p, dict) else getattr(p, "page_no", None)
        if page_no is not None:
            pages.append(int(page_no))
        if first_bbox is None:
            bbox_raw = p.get("bbox") if isinstance(p, dict) else getattr(p, "bbox", None)
            first_bbox = _bbox_from(bbox_raw)
        if cs0 is None:
            cs0, cs1 = _charspan_from(p)
    if not pages:
        return None, None, first_bbox, cs0, cs1
    return min(pages), max(pages), first_bbox, cs0, cs1


def _content_type(label: str) -> str:
    return _LABEL_TO_TYPE.get((label or "").lower(), "other")


def _verified_span(
    text: str, cs0: Optional[int], cs1: Optional[int]
) -> tuple[Optional[int], Optional[int]]:
    """Charspan only when it actually indexes `text`; otherwise `None`.

    Docling reports a charspan for list items, formulas and pictures that does
    not always fit the text it stores beside it (a 92-character list item with
    `charspan=[0, 94]`, or an empty formula with `[0, 42]`). Storing an offset
    that cannot be applied to its own text invites a consumer to slice the
    wrong characters, so it is dropped instead of clamped: a missing offset is
    honest, a guessed one is not.
    """
    if cs0 is None or cs1 is None:
        return None, None
    length = len(text or "")
    if cs0 < 0 or cs1 < cs0 or cs1 > length:
        return None, None
    return cs0, cs1


def _line_span_for_text(text: str) -> int:
    if not (text or "").strip():
        return 1
    return max(1, text.count("\n") + 1)


def _ref_key(ref: Any) -> Optional[str]:
    if isinstance(ref, str):
        return ref
    if isinstance(ref, dict):
        return ref.get("$ref") or ref.get("self_ref")
    return None


def _index_by_self_ref(raw: dict[str, Any]) -> dict[str, tuple[str, int, dict[str, Any]]]:
    """Map `#/texts/0` → (kind, index, item)."""
    out: dict[str, tuple[str, int, dict[str, Any]]] = {}
    for kind in ("texts", "tables", "pictures"):
        for i, item in enumerate(raw.get(kind) or []):
            if not isinstance(item, dict):
                continue
            ref = str(item.get("self_ref") or f"#/{kind}/{i}")
            out[ref] = (kind, i, item)
    return out


def _walk_body_refs(node: Any, refs: list[str], seen: set[str]) -> None:
    if node is None:
        return
    if isinstance(node, list):
        for child in node:
            _walk_body_refs(child, refs, seen)
        return
    if not isinstance(node, dict):
        return
    ref = _ref_key(node)
    if ref and ref not in seen and (
        ref.startswith("#/texts/")
        or ref.startswith("#/tables/")
        or ref.startswith("#/pictures/")
    ):
        seen.add(ref)
        refs.append(ref)
    # Nested groups / body children
    for key in ("children", "body"):
        if key in node:
            _walk_body_refs(node[key], refs, seen)
    # Some exports put $ref wrappers only
    if "$ref" in node and len(node) == 1:
        return


def resolve_item_order(raw: dict[str, Any]) -> tuple[list[str], str]:
    """Return ordered self_refs and how order was obtained.

    Prefer Docling body tree. Fallback: texts then tables then pictures (explicitly marked).
    """
    index = _index_by_self_ref(raw)
    refs: list[str] = []
    seen: set[str] = set()
    body = raw.get("body")
    if body is not None:
        _walk_body_refs(body, refs, seen)
    # Also walk top-level groups if present
    for g in raw.get("groups") or []:
        _walk_body_refs(g, refs, seen)

    ordered = [r for r in refs if r in index]
    if ordered:
        # Append any items missing from body (furniture etc.) in stable kind order
        for ref in index:
            if ref not in seen:
                ordered.append(ref)
        return ordered, "docling_body"

    # Fallback — not true reading order
    fallback = list(index.keys())
    return fallback, "by_kind_fallback"


def _table_from_item(
    item: dict[str, Any],
    *,
    index: int,
    locator: str,
    sheet_name: Optional[str] = None,
    workbook_table_id: Optional[str] = None,
) -> tuple[DocumentTable, DocumentBlock]:
    page_start, page_end, bbox, _cs0, _cs1 = _prov_fields(item.get("prov"))
    data = item.get("data") or {}
    grid = data.get("grid") or []
    cells: list[TableCell] = []
    for r, row in enumerate(grid):
        for c, cell in enumerate(row or []):
            if isinstance(cell, dict):
                text = str(cell.get("text") or "")
                row_span = int(cell.get("row_span") or cell.get("rowspan") or 1)
                col_span = int(cell.get("col_span") or cell.get("colspan") or 1)
                cell_bbox = _bbox_from(cell.get("bbox"))
            else:
                text = str(getattr(cell, "text", cell) or "")
                row_span = int(getattr(cell, "row_span", 1) or 1)
                col_span = int(getattr(cell, "col_span", 1) or 1)
                cell_bbox = _bbox_from(getattr(cell, "bbox", None))
            cell_ref = excel_cell_reference(r, c) if sheet_name else None
            cells.append(
                TableCell(
                    row=r,
                    col=c,
                    text=text,
                    row_span=row_span,
                    col_span=col_span,
                    page=page_start,
                    bbox=cell_bbox,
                    sheet_name=sheet_name,
                    cell_reference=cell_ref,
                )
            )
    n_rows = int(data.get("num_rows") or len(grid) or 0)
    n_cols = int(data.get("num_cols") or (len(grid[0]) if grid else 0) or 0)
    table = DocumentTable(
        table_id=f"table-{index}",
        workbook_table_id=workbook_table_id or f"table-{index}",
        sheet_name=sheet_name,
        page_start=page_start,
        page_end=page_end,
        caption="",
        rows=n_rows,
        columns=n_cols,
        cells=cells,
        bbox=bbox,
        source_locator=locator,
    )
    block = DocumentBlock(
        block_id=f"table-block-{index}",
        content_type="table",
        text="",
        page_start=page_start,
        page_end=page_end,
        # A table's charspan points into cell text, not into this empty block
        # text, so it can never index the block it is stored on.
        charspan_start=None,
        charspan_end=None,
        bbox=bbox,
        source_locator=locator,
    )
    return table, block


def sort_blocks_into_page_order(blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    """Return the blocks in page order, keeping Docling's order within a page.

    Docling's body tree is *not* page order. Its `body` holds the reading
    order it detected, but the top-level `groups` (key/value areas, list
    groups) are walked afterwards and appended wholesale, so a block from page
    2 can land between blocks from pages 770 and 2 of a different section.

    The chunker groups blocks under one heading and takes `page_start`/`page_end`
    as the min/max page of that group. With an out-of-order block list a
    single chunk ended up spanning 755 pages, and the citation a reader saw
    ("pp. 311-773") named pages the passage was not on. Sorting into page
    order makes the min/max range describe the pages the chunk really covers.

    The sort is stable and keyed on `(page, original position)`, so blocks that
    share a page keep Docling's relative order and reading order is preserved
    exactly where it was already correct.
    """
    indexed = list(enumerate(blocks))
    indexed.sort(
        key=lambda pair: (
            pair[1].page_start if pair[1].page_start is not None else 10**9,
            pair[0],
        )
    )
    return [b for _i, b in indexed]


def assign_reading_order_lines(
    blocks: list[DocumentBlock],
    tables: list[DocumentTable],
) -> None:
    """Assign 1-based line_start/line_end in existing block order, per page.

    Block list order must already be Docling body order (or declared fallback).
    Multi-line block text consumes consecutive line indices on that page.
    """
    by_page: dict[int, list[DocumentBlock]] = {}
    for b in blocks:
        if b.page_start is None:
            continue
        by_page.setdefault(b.page_start, []).append(b)

    for page_blocks in by_page.values():
        # Preserve input order (body order), do not re-sort by bbox
        cursor = 1
        for b in page_blocks:
            n = _line_span_for_text(b.text) if b.content_type != "table" else 1
            b.line_start = cursor
            b.line_end = cursor + n - 1
            cursor = b.line_end + 1

    table_block_lines = {
        b.source_locator: (b.line_start, b.line_end, b.page_start)
        for b in blocks
        if b.content_type == "table"
    }
    for t in tables:
        loc = t.source_locator
        if loc in table_block_lines:
            ls, le, page = table_block_lines[loc]
            t.line_start, t.line_end = ls, le
            for cell in t.cells:
                cell.page = page
                if ls is not None:
                    cell.line_start = ls
                    cell.line_end = ls


def normalize_docling_dict(
    raw: dict[str, Any],
    *,
    document_id: str,
    filename: str,
    parser_version: str = "",
    parse_started_at: str = "",
    parse_seconds: Optional[float] = None,
    errors: Optional[list[str]] = None,
    source_path: Optional[str] = None,
) -> ParsedDocument:
    """Map Docling `export_to_dict()` into ParsedDocument (fixtures + saved raw JSON)."""
    blocks: list[DocumentBlock] = []
    tables: list[DocumentTable] = []

    pages = raw.get("pages") or {}
    pages_count = len(pages) if isinstance(pages, dict) else 0
    index = _index_by_self_ref(raw)
    order, block_order = resolve_item_order(raw)
    sheet_names = sheet_names_from_docling_raw(raw) if is_workbook_filename(filename) else {}
    per_sheet_table_i: dict[str, int] = {}

    text_i = table_i = picture_i = 0
    for ref in order:
        kind, _idx, item = index[ref]
        locator = str(item.get("self_ref") or ref)
        if kind == "texts":
            label = str(item.get("label") or "text")
            page_start, page_end, bbox, cs0, cs1 = _prov_fields(item.get("prov"))
            text = str(item.get("text") or "")
            cs0, cs1 = _verified_span(text, cs0, cs1)
            blocks.append(
                DocumentBlock(
                    block_id=f"text-{text_i}",
                    content_type=_content_type(label),  # type: ignore[arg-type]
                    text=text,
                    page_start=page_start,
                    page_end=page_end,
                    charspan_start=cs0,
                    charspan_end=cs1,
                    bbox=bbox,
                    source_locator=locator,
                )
            )
            text_i += 1
        elif kind == "tables":
            page_start, _, _, _, _ = _prov_fields(item.get("prov"))
            sheet_name = sheet_names.get(page_start) if page_start is not None else None
            wb_tid = None
            if sheet_name:
                wb_tid = f"table-{per_sheet_table_i.get(sheet_name, 0)}"
                per_sheet_table_i[sheet_name] = per_sheet_table_i.get(sheet_name, 0) + 1
            table, block = _table_from_item(
                item,
                index=table_i,
                locator=locator,
                sheet_name=sheet_name,
                workbook_table_id=wb_tid,
            )
            tables.append(table)
            blocks.append(block)
            table_i += 1
        elif kind == "pictures":
            page_start, page_end, bbox, _cs0, _cs1 = _prov_fields(item.get("prov"))
            blocks.append(
                DocumentBlock(
                    block_id=f"picture-{picture_i}",
                    content_type="figure",
                    text="",
                    page_start=page_start,
                    page_end=page_end,
                    # Same reasoning as tables: a picture block has no text for
                    # the span to index.
                    charspan_start=None,
                    charspan_end=None,
                    bbox=bbox,
                    source_locator=locator,
                )
            )
            picture_i += 1

    assign_reading_order_lines(blocks, tables)
    blocks = sort_blocks_into_page_order(blocks)

    # Docling's OCR drops the hyphen and the line break where a PDF word
    # continues on the next line, so "works best-" + "the mean" arrives as
    # "works bestthe". The PDF's own text layer has the correct text, so
    # the damaged words are repaired from it.
    if source_path:
        from document_intelligence.text_repair import repair_blocks_against_pdf

        repairs = repair_blocks_against_pdf(
            [{"text": b.text, "page_start": b.page_start} for b in blocks],
            pdf_path=source_path,
        )
        for index, new_text in repairs.items():
            blocks[index] = blocks[index].model_copy(update={"text": new_text})

    merged_errors = list(errors or [])
    if is_workbook_filename(filename):
        enrich_xlsx_tables_from_docling(
            raw, tables, filename=filename, errors=merged_errors
        )

    return ParsedDocument(
        document_id=document_id,
        filename=filename,
        parser_name=PARSER_NAME,
        parser_version=parser_version or docling_version(),
        parse_started_at=parse_started_at,
        parse_seconds=parse_seconds,
        pages_count=pages_count,
        line_numbering="reading_order_on_page",
        block_order=block_order,
        blocks=blocks,
        tables=tables,
        errors=merged_errors,
        source_kind=infer_source_kind(filename),
    )


def normalize_docling_document(
    doc: Any,
    *,
    document_id: str,
    filename: str,
    parser_version: str = "",
    parse_started_at: str = "",
    parse_seconds: Optional[float] = None,
    errors: Optional[list[str]] = None,
) -> ParsedDocument:
    return normalize_docling_dict(
        doc.export_to_dict(),
        document_id=document_id,
        filename=filename,
        parser_version=parser_version,
        parse_started_at=parse_started_at,
        parse_seconds=parse_seconds,
        errors=errors,
    )


class DoclingParser:
    """Docling DocumentConverter adapter. Native JSON kept beside normalized output."""

    name = PARSER_NAME

    def __init__(self) -> None:
        self._converter = None
        self.setup_seconds: Optional[float] = None
        # What the pipeline actually ran with. Recorded on the document so a
        # later reader can tell whether text came from the PDF text layer or
        # from OCR — provenance the citation UI must not guess at.
        self.pipeline_settings: dict[str, Any] = {}
        # Probed once in setup() rather than retried around each convert(): a bare
        # ``except TypeError`` there could mask an unrelated error and re-run the
        # entire parse.
        self._supports_progress_callback = False

    def setup(self) -> None:
        t0 = time.perf_counter()
        import os as _os
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        # Speed profile. The Goodfellow PDF is a real text-layer PDF (no scans) and
        # the default docling pipeline (OCR + TableFormer ACCURATE) is what made it
        # take ~1.5h on 1 CPU. We keep table structure but switch it to FAST mode and
        # turn OCR off unless the user explicitly opts in via DOC_INTEL_DO_OCR=1.
        # This is the evidence-backed speed lever; it does NOT change chunk_count or
        # the extracted text for text-layer PDFs.
        do_ocr = _os.getenv("DOC_INTEL_DO_OCR", "0").strip() == "1"
        table_mode = _os.getenv("DOC_INTEL_TABLE_MODE", "fast").strip().lower()
        do_tables = _os.getenv("DOC_INTEL_DO_TABLES", "1").strip() != "0"

        opts = PdfPipelineOptions()
        opts.do_ocr = do_ocr
        opts.do_table_structure = do_tables
        if do_tables and table_mode == "accurate":
            from docling.datamodel.pipeline_options import TableFormerMode
            opts.table_structure_options.mode = TableFormerMode.ACCURATE
        elif do_tables and table_mode == "fast":
            from docling.datamodel.pipeline_options import TableFormerMode
            opts.table_structure_options.mode = TableFormerMode.FAST
        # Use all available threads inside the container cap.
        try:
            import os as _os2
            n = int(_os2.getenv("DOC_INTEL_NUM_THREADS", "0") or "0")
            if n <= 0:
                n = min(_os2.cpu_count() or 4, 4)
            opts.accelerator_options.num_threads = n
        except Exception:  # noqa: BLE001
            pass

        self._converter = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
        )
        # DOCX/XLSX fall back to docling's defaults (no pipeline options needed).
        try:
            params = inspect.signature(self._converter.convert).parameters
        except (TypeError, ValueError):  # builtins / C callables
            params = {}
        self._supports_progress_callback = "progress_callback" in params
        self.pipeline_settings = {
            "parser": self.name,
            "do_ocr": bool(do_ocr),
            "do_table_structure": bool(do_tables),
            "table_mode": table_mode,
        }
        self.setup_seconds = time.perf_counter() - t0

    def _convert(self, path: Path, progress_callback: Any = None):
        """convert(), with docling's per-page progress callback when this build has it.

        Docling gained ``progress_callback`` after the version some deployments pin;
        where it is absent we silently convert without progress.
        """
        if progress_callback is not None and self._supports_progress_callback:
            return self._converter.convert(str(path), progress_callback=progress_callback)
        return self._converter.convert(str(path))

    def parse(
        self,
        path: Path,
        *,
        document_id: str,
        keep_raw: bool = True,
        progress_callback: Any = None,
    ) -> tuple[ParsedDocument, Optional[dict[str, Any]]]:
        if self._converter is None:
            self.setup()

        started = datetime.now(timezone.utc).isoformat()
        t0 = time.perf_counter()
        errors: list[str] = []
        raw: Optional[dict[str, Any]] = None

        try:
            result = self._convert(path, progress_callback)
            status = getattr(result, "status", None)
            if status is not None and str(status).endswith("FAILURE"):
                errors.append(f"docling status={status}")
            doc = result.document
            raw = doc.export_to_dict() if keep_raw else None
            if raw is not None and is_workbook_filename(path.name):
                if not sheet_names_from_docling_raw(raw):
                    sheet_names, workbook_errors = sheet_names_from_workbook(path)
                    metadata = raw.setdefault("metadata", {})
                    if isinstance(metadata, dict):
                        metadata["sheet_names"] = [
                            sheet_names[i] for i in sorted(sheet_names)
                        ]
                    errors.extend(workbook_errors)
            elapsed = time.perf_counter() - t0
            if raw is not None:
                parsed = normalize_docling_dict(
                    raw,
                    document_id=document_id,
                    filename=path.name,
                    parser_version=docling_version(),
                    # The source PDF, so the words the OCR glued at a line
                    # break can be repaired from the PDF's own text layer.
                    source_path=str(path),
                    parse_started_at=started,
                    parse_seconds=elapsed,
                    errors=errors,
                )
            else:
                parsed = normalize_docling_document(
                    doc,
                    document_id=document_id,
                    filename=path.name,
                    parser_version=docling_version(),
                    parse_started_at=started,
                    parse_seconds=elapsed,
                    errors=errors,
                )
            # Record how the text was produced. A block whose text came from OCR
            # is not the same evidence as one read from the PDF text layer, and
            # a citation UI must be able to say which it is showing.
            if self.pipeline_settings:
                parsed = parsed.model_copy(
                    update={"pipeline_settings": dict(self.pipeline_settings)}
                )
            return parsed, raw
        except Exception as exc:  # noqa: BLE001
            elapsed = time.perf_counter() - t0
            parsed = ParsedDocument(
                document_id=document_id,
                filename=path.name,
                parser_name=PARSER_NAME,
                parser_version=docling_version(),
                parse_started_at=started,
                parse_seconds=elapsed,
                errors=[f"{type(exc).__name__}: {exc}"],
            )
            return parsed, raw


def parse_file(
    path: Union[str, Path],
    *,
    document_id: Optional[str] = None,
    keep_raw: bool = True,
) -> tuple[ParsedDocument, Optional[dict[str, Any]]]:
    """Public entry: parse one document → (ParsedDocument, raw dict|None).

    Docling converts the document formats. Formats with no Docling
    backend -- plain JSON, YAML, SQL -- are read as text instead, because
    they ARE text and refusing them would mean a user's config file
    could not be cited. See `text_parser`.
    """
    p = Path(path)
    if is_plain_text_format(p.name):
        from document_intelligence.text_parser import parse_plain_text

        return (
            parse_plain_text(p, document_id=document_id or p.stem, filename=p.name),
            None,
        )
    return DoclingParser().parse(p, document_id=document_id or p.stem, keep_raw=keep_raw)
