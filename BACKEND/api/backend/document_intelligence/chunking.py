"""Phase-2 Slice A: heading/table-aware chunking over ParsedDocument.

Does not reparse or mutate ParsedDocument. Character budget for v0 (not tokens).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Optional

from document_intelligence.chunk_quality import is_noisy_index_chunk
from document_intelligence.excel_citations import format_workbook_citation, is_workbook_filename
from document_intelligence.models import (
    BlockCitation,
    ChunkPack,
    DocumentBlock,
    DocumentChunk,
    DocumentTable,
    ParsedDocument,
    TableCellCitation,
    format_citation,
)

POLICY = "heading_table_char_budget_v0"
DEFAULT_MAX_CHARS = 4000  # v0 budget: target ≤ 3000–4000 chars; record actual char_count


def _append_chunk(out: list[DocumentChunk], chunk: Optional[DocumentChunk]) -> None:
    if chunk is not None:
        out.append(chunk)


def _blocks_in_page_order(blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    """The blocks in page order, keeping their existing order within a page.

    A chunk's `page_start`/`page_end` is the min/max page of the blocks it
    was built from, so that range only describes the chunk when the blocks
    are in page order. Docling's body order is not page order -- its groups
    are walked after the body -- so a chunk could span hundreds of pages and
    the citation a reader saw named pages the passage was not on.

    The sort is stable and keyed on `(page, original position)`, so blocks
    sharing a page keep their relative order and nothing is reordered within
    a page.
    """
    return [
        b
        for _i, b in sorted(
            enumerate(blocks),
            key=lambda pair: (
                pair[1].page_start if pair[1].page_start is not None else 10**9,
                pair[0],
            ),
        )
    ]


def deterministic_chunk_id(
    *,
    document_id: str,
    policy: str,
    block_ids: list[str],
    table_id: str = "",
    part: int = 0,
    heading_text: str = "",
) -> str:
    payload = "|".join(
        [
            document_id,
            policy,
            ",".join(block_ids),
            f"table:{table_id}",
            f"part:{part}",
            f"heading:{heading_text}",
        ]
    )
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
    return f"{document_id}:{digest}"


def _block_cite(b: DocumentBlock) -> BlockCitation:
    return BlockCitation(
        block_id=b.block_id,
        page=b.page_start,
        line_start=b.line_start,
        line_end=b.line_end,
        content_type=b.content_type,
        text=b.text or "",
    )


def _workbook_chunk_citation(
    *,
    filename: str,
    table: Optional[DocumentTable],
    table_id: str,
    cells: list[TableCellCitation],
) -> str:
    if not table or not table.sheet_name or not is_workbook_filename(filename):
        return ""
    tid = table.workbook_table_id or table.table_id or table_id
    if cells:
        first = cells[0]
        last = cells[-1]
        return format_workbook_citation(
            filename=filename,
            sheet_name=table.sheet_name,
            table_id=tid,
            row=first.row,
            col=first.col,
            row_end=last.row if (last.row, last.col) != (first.row, first.col) else None,
            col_end=last.col if (last.row, last.col) != (first.row, first.col) else None,
        )
    return table.citation(filename=filename)


def _span_citation(
    *,
    filename: str,
    page_start: Optional[int],
    page_end: Optional[int],
    line_start: Optional[int],
    line_end: Optional[int],
    table_id: str = "",
) -> str:
    if page_start is None:
        base = filename or ""
    elif page_end is not None and page_end != page_start:
        # Multi-page: do not invent cross-page line ranges (lines are per-page).
        parts = [p for p in (filename, f"p.{page_start}-{page_end}") if p]
        base = " ".join(parts)
    else:
        base = format_citation(
            filename=filename,
            page=page_start,
            line_start=line_start,
            line_end=line_end,
        )
    if table_id:
        extra = f"table:{table_id}"
        return f"{base} {extra}".strip() if base else extra
    return base


def _pages_lines(blocks: list[DocumentBlock]) -> tuple[Optional[int], Optional[int], Optional[int], Optional[int]]:
    pages = [b.page_start for b in blocks if b.page_start is not None]
    if not pages:
        return None, None, None, None
    page_start, page_end = min(pages), max(pages)
    if page_start != page_end:
        return page_start, page_end, None, None
    lines: list[int] = []
    for b in blocks:
        if b.line_start is not None:
            lines.append(b.line_start)
        if b.line_end is not None:
            lines.append(b.line_end)
    if not lines:
        return page_start, page_end, None, None
    return page_start, page_end, min(lines), max(lines)


def _table_text(table: DocumentTable) -> str:
    if not table.cells:
        return f"[table {table.table_id}]"
    rows: dict[int, dict[int, str]] = {}
    for c in table.cells:
        rows.setdefault(c.row, {})[c.col] = c.text
    lines = []
    for r in sorted(rows):
        cols = rows[r]
        lines.append(" | ".join(cols.get(c, "") for c in sorted(cols)))
    return "\n".join(lines)


def _with_heading(heading: str, body: str, *, continuation: bool) -> str:
    body = (body or "").strip()
    heading = (heading or "").strip()
    if not heading:
        return body
    prefix = f"{heading}\n\n"
    if continuation:
        prefix = f"{heading}\n\n"  # same heading context on every continuation
    if not body:
        return heading
    return prefix + body


def _emit_chunk(
    *,
    doc: ParsedDocument,
    policy: str,
    max_chars: int,
    blocks: list[DocumentBlock],
    text: str,
    heading_text: str,
    is_continuation: bool,
    table_id: str = "",
    part: int = 0,
    table_cell_citations: Optional[list[TableCellCitation]] = None,
    table: Optional[DocumentTable] = None,
) -> Optional[DocumentChunk]:
    text = (text or "").strip()
    if is_noisy_index_chunk(text, heading_text=heading_text):
        return None
    # Dedupe by block_id while preserving order (heading may be prepended every flush).
    seen: set[str] = set()
    ordered: list[DocumentBlock] = []
    for b in blocks:
        if b.block_id in seen:
            continue
        seen.add(b.block_id)
        ordered.append(b)
    block_ids = [b.block_id for b in ordered]
    page_start, page_end, line_start, line_end = _pages_lines(ordered)
    cells = list(table_cell_citations or [])
    citation = _workbook_chunk_citation(
        filename=doc.filename,
        table=table,
        table_id=table_id,
        cells=cells,
    )
    if not citation:
        citation = _span_citation(
            filename=doc.filename,
            page_start=page_start,
            page_end=page_end,
            line_start=line_start,
            line_end=line_end,
            table_id=table_id,
        )
    return DocumentChunk(
        chunk_id=deterministic_chunk_id(
            document_id=doc.document_id,
            policy=policy,
            block_ids=block_ids,
            table_id=table_id,
            part=part,
            heading_text=heading_text,
        ),
        document_id=doc.document_id,
        filename=doc.filename,
        policy=policy,
        text=text,
        char_count=len(text),
        max_chars_budget=max_chars,
        page_start=page_start,
        page_end=page_end,
        line_start=line_start,
        line_end=line_end,
        block_ids=block_ids,
        block_citations=[_block_cite(b) for b in ordered],
        table_cell_citations=cells,
        heading_text=heading_text,
        is_continuation=is_continuation,
        table_id=table_id,
        citation=citation,
    )


def _cell_citations(
    table: DocumentTable,
    *,
    rows: Optional[set[int]] = None,
) -> list[TableCellCitation]:
    out: list[TableCellCitation] = []
    for c in table.cells:
        if rows is not None and c.row not in rows:
            continue
        out.append(
            TableCellCitation(
                table_id=table.table_id,
                workbook_table_id=table.workbook_table_id or table.table_id,
                row=c.row,
                col=c.col,
                text=c.text,
                page=c.page if c.page is not None else table.page_start,
                line_start=c.line_start if c.line_start is not None else table.line_start,
                line_end=c.line_end if c.line_end is not None else table.line_end,
                sheet_name=c.sheet_name or table.sheet_name,
                cell_reference=c.cell_reference,
            )
        )
    return out


def _flush_text_blocks(
    *,
    doc: ParsedDocument,
    policy: str,
    max_chars: int,
    heading_text: str,
    blocks: list[DocumentBlock],
    out: list[DocumentChunk],
) -> None:
    if not blocks:
        return

    heading_blocks = [b for b in blocks if b.content_type == "heading"]
    body_blocks = [b for b in blocks if b.content_type != "heading"]

    def provenance(body: list[DocumentBlock]) -> list[DocumentBlock]:
        # Heading provenance on every piece; body text still comes only from body_blocks.
        return list(heading_blocks) + list(body)

    if not body_blocks:
        # Heading-only section
        text = heading_text or (heading_blocks[0].text if heading_blocks else "")
        if text.strip() or heading_blocks:
            _append_chunk(
                out,
                _emit_chunk(
                    doc=doc,
                    policy=policy,
                    max_chars=max_chars,
                    blocks=provenance([]),
                    text=text.strip(),
                    heading_text=heading_text,
                    is_continuation=False,
                    part=0,
                ),
            )
        return

    part = 0
    current: list[DocumentBlock] = []
    current_body_parts: list[str] = []

    for b in body_blocks:
        piece = (b.text or "").strip()
        if not piece and b.content_type != "table":
            current.append(b)
            continue

        trial_parts = current_body_parts + ([piece] if piece else [])
        trial_text = _with_heading(
            heading_text,
            "\n\n".join(p for p in trial_parts if p),
            continuation=part > 0,
        )
        if current and len(trial_text) > max_chars:
            text = _with_heading(
                heading_text,
                "\n\n".join(p for p in current_body_parts if p),
                continuation=part > 0,
            )
            _append_chunk(
                out,
                _emit_chunk(
                    doc=doc,
                    policy=policy,
                    max_chars=max_chars,
                    blocks=provenance(current),
                    text=text,
                    heading_text=heading_text,
                    is_continuation=part > 0,
                    part=part,
                ),
            )
            part += 1
            current = []
            current_body_parts = []

        current.append(b)
        if piece:
            current_body_parts.append(piece)

        alone = _with_heading(heading_text, piece, continuation=part > 0)
        if len(current) == 1 and len(alone) > max_chars:
            _append_chunk(
                out,
                _emit_chunk(
                    doc=doc,
                    policy=policy,
                    max_chars=max_chars,
                    blocks=provenance(current),
                    text=alone,
                    heading_text=heading_text,
                    is_continuation=part > 0,
                    part=part,
                ),
            )
            part += 1
            current = []
            current_body_parts = []

    if current:
        text = _with_heading(
            heading_text,
            "\n\n".join(p for p in current_body_parts if p),
            continuation=part > 0,
        )
        if not text.strip() and heading_text:
            text = heading_text
        if text.strip() or current or heading_blocks:
            _append_chunk(
                out,
                _emit_chunk(
                    doc=doc,
                    policy=policy,
                    max_chars=max_chars,
                    blocks=provenance(current),
                    text=text or heading_text,
                    heading_text=heading_text,
                    is_continuation=part > 0,
                    part=part,
                ),
            )


def _emit_table_chunks(
    *,
    doc: ParsedDocument,
    policy: str,
    max_chars: int,
    heading_text: str,
    heading_block: Optional[DocumentBlock],
    table_block: DocumentBlock,
    table: Optional[DocumentTable],
    out: list[DocumentChunk],
) -> None:
    table_id = table.table_id if table else table_block.block_id
    full = _table_text(table) if table else (table_block.text or f"[table {table_id}]")
    prefix_heading = heading_text
    prov_blocks = ([heading_block] if heading_block is not None else []) + [table_block]

    def emit(
        *,
        text: str,
        part: int,
        continuation: bool,
        cells: list[TableCellCitation],
    ) -> None:
        _append_chunk(
            out,
            _emit_chunk(
                doc=doc,
                policy=policy,
                max_chars=max_chars,
                blocks=prov_blocks,
                text=text,
                heading_text=heading_text,
                is_continuation=continuation,
                table_id=table_id,
                part=part,
                table_cell_citations=cells,
                table=table,
            ),
        )

    all_cells = _cell_citations(table) if table else []

    if len(_with_heading(prefix_heading, full, continuation=False)) <= max_chars:
        emit(
            text=_with_heading(prefix_heading, full, continuation=False),
            part=0,
            continuation=False,
            cells=all_cells,
        )
        return

    if not table or not table.cells:
        emit(
            text=_with_heading(prefix_heading, full, continuation=False),
            part=0,
            continuation=False,
            cells=all_cells,
        )
        return

    rows: dict[int, dict[int, str]] = {}
    for c in table.cells:
        rows.setdefault(c.row, {})[c.col] = c.text
    ordered_rows = sorted(rows)
    row_lines = [
        (r, " | ".join(rows[r].get(c, "") for c in sorted(rows[r])))
        for r in ordered_rows
    ]

    header_r, header_line = row_lines[0] if row_lines else (None, None)
    part = 0
    buf_lines: list[str] = []
    buf_rows: list[int] = []

    def _reset_with_header() -> None:
        nonlocal buf_lines, buf_rows
        if header_line is not None and part > 0:
            buf_lines = [header_line]
            buf_rows = [header_r]  # type: ignore[list-item]
        else:
            buf_lines = []
            buf_rows = []

    for r, line in row_lines:
        trial = _with_heading(
            prefix_heading, "\n".join(buf_lines + [line]), continuation=part > 0
        )
        if buf_lines and len(trial) > max_chars:
            emit(
                text=_with_heading(prefix_heading, "\n".join(buf_lines), continuation=part > 0),
                part=part,
                continuation=part > 0,
                cells=_cell_citations(table, rows=set(buf_rows)),
            )
            part += 1
            _reset_with_header()
            if header_line is not None and line == header_line and r == header_r:
                continue
        if not buf_lines:
            buf_lines.append(line)
            buf_rows.append(r)
            continue
        if buf_lines == [header_line] and line == header_line:
            continue
        buf_lines.append(line)
        buf_rows.append(r)
    if buf_lines:
        emit(
            text=_with_heading(prefix_heading, "\n".join(buf_lines), continuation=part > 0),
            part=part,
            continuation=part > 0,
            cells=_cell_citations(table, rows=set(buf_rows)),
        )


def _emit_figure_chunks(
    *,
    doc: ParsedDocument,
    policy: str,
    max_chars: int,
    figures: list[dict[str, Any]],
    out: list[DocumentChunk],
) -> None:
    """One chunk per figure, holding its caption and description.

    A figure has no prose of its own -- the caption line and the
    model-written description are all there is. Both are indexed so the
    question "show me the VGGNet architecture diagram" finds it.
    """
    for figure in figures:
        figure_id = str(figure.get("figure_id") or "").strip()
        if not figure_id:
            continue
        text = str(figure.get("retrieval_text") or "").strip()
        if not text:
            text = str(figure.get("description") or "").strip()
        if not text:
            continue

        page = figure.get("page_number") or figure.get("page_start")
        try:
            page_number = int(page) if page is not None else None
        except (TypeError, ValueError):
            page_number = None

        heading_text = str(figure.get("heading") or "").strip()
        if heading_text and not text.startswith(heading_text):
            text = f"{heading_text}\n\n{text}"

        citation = format_citation(filename=doc.filename, page=page_number)
        chunk_id = deterministic_chunk_id(
            document_id=doc.document_id,
            policy=policy,
            block_ids=[f"figure:{figure_id}"],
            table_id="",
            part=0,
            heading_text=heading_text,
        )
        out.append(
            DocumentChunk(
                chunk_id=chunk_id,
                document_id=doc.document_id,
                filename=doc.filename,
                policy=policy,
                text=text,
                char_count=len(text),
                max_chars_budget=max_chars,
                page_start=page_number,
                page_end=page_number,
                block_ids=[f"figure:{figure_id}"],
                block_citations=[],
                heading_text=heading_text,
                is_continuation=False,
                table_id="",
                citation=citation,
                figure_id=figure_id,
            )
        )


def chunk_document(
    doc: ParsedDocument,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    policy: str = POLICY,
    figures: Optional[list[dict[str, Any]]] = None,
) -> ChunkPack:
    """Heading/table-aware chunker. Orphans pack under empty heading until a heading appears.

    `figures` are the figures detected for this document (see
    `document_intelligence.figures`). Each one becomes its own chunk, so a
    question like "show me the VGGNet architecture diagram" retrieves the
    figure's description through the same BM25 path as any other passage
    -- and the chunk carries the figure id, which is how the chat knows
    which image to show.
    """
    tables_by_locator = {t.source_locator: t for t in doc.tables if t.source_locator}
    chunks: list[DocumentChunk] = []
    heading_text = ""
    heading_block: Optional[DocumentBlock] = None
    pending: list[DocumentBlock] = []

    # The chunk's page range is the min/max page of its blocks, so the blocks
    # must be in page order for that range to describe the chunk.
    #
    # Parsed documents written before the parser sorted blocks are still in
    # Docling body order, and a chunk built from them spanned up to 755 pages
    # -- the citation then named pages the passage was not on. Sorting here
    # fixes those documents on re-index without re-parsing the PDF.
    for b in _blocks_in_page_order(doc.blocks):
        if b.content_type == "heading":
            _flush_text_blocks(
                doc=doc,
                policy=policy,
                max_chars=max_chars,
                heading_text=heading_text,
                blocks=pending,
                out=chunks,
            )
            pending = []
            heading_text = (b.text or "").strip()
            heading_block = b
            pending = [b]
            continue

        if b.content_type == "table":
            # Flush paragraphs under this heading; skip heading-only emit (table carries heading).
            body_pending = [x for x in pending if x.content_type != "heading"]
            if body_pending:
                _flush_text_blocks(
                    doc=doc,
                    policy=policy,
                    max_chars=max_chars,
                    heading_text=heading_text,
                    blocks=pending,
                    out=chunks,
                )
            pending = []
            table = tables_by_locator.get(b.source_locator)
            if table is None:
                for t in doc.tables:
                    if t.table_id and t.table_id in (b.block_id or ""):
                        table = t
                        break
            _emit_table_chunks(
                doc=doc,
                policy=policy,
                max_chars=max_chars,
                heading_text=heading_text,
                heading_block=heading_block,
                table_block=b,
                table=table,
                out=chunks,
            )
            continue

        pending.append(b)

    _flush_text_blocks(
        doc=doc,
        policy=policy,
        max_chars=max_chars,
        heading_text=heading_text,
        blocks=pending,
        out=chunks,
    )

    if figures:
        _emit_figure_chunks(
            doc=doc,
            policy=policy,
            max_chars=max_chars,
            figures=list(figures),
            out=chunks,
        )

    return ChunkPack(
        document_id=doc.document_id,
        filename=doc.filename,
        policy=policy,
        max_chars_budget=max_chars,
        chunk_count=len(chunks),
        chunks=chunks,
    )


def load_parsed_document(path: Path, *, doc_id: Optional[str] = None) -> ParsedDocument:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "normalized" in data and data["normalized"]:
        return ParsedDocument.model_validate(data["normalized"])
    if isinstance(data, dict) and data.get("parsed") and isinstance(data["parsed"], dict):
        return ParsedDocument.model_validate(data["parsed"])
    if isinstance(data, dict) and "blocks" in data and "document_id" in data:
        return ParsedDocument.model_validate(data)
    if isinstance(data, dict) and "documents" in data:
        docs = data["documents"]
        if doc_id:
            for d in docs:
                if d.get("document_id") == doc_id and d.get("normalized"):
                    return ParsedDocument.model_validate(d["normalized"])
            raise ValueError(f"doc_id={doc_id!r} not found or missing normalized")
        if len(docs) == 1 and docs[0].get("normalized"):
            return ParsedDocument.model_validate(docs[0]["normalized"])
        raise ValueError("aggregate report requires --doc-id")
    raise ValueError(f"unrecognized parsed JSON shape: {path}")


def write_chunks_json(pack: ChunkPack, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(pack.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Chunk a ParsedDocument (Phase-2 Slice A)")
    p.add_argument("--parsed", type=Path, required=True, help="ParsedDocument or report JSON")
    p.add_argument("--out", type=Path, required=True, help="Output chunks JSON path")
    p.add_argument("--doc-id", type=str, default=None)
    p.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    doc = load_parsed_document(args.parsed, doc_id=args.doc_id)
    pack = chunk_document(doc, max_chars=args.max_chars)
    path = write_chunks_json(pack, args.out)
    print(path)
    print(f"chunks={pack.chunk_count} policy={pack.policy} max_chars={pack.max_chars_budget}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
