"""CSV → Markdown table converter for KB SOP ingestion.

Uploaded CSV documents otherwise fall through `_extract_text_from_doc_bytes`
to a raw `bytes.decode(...)`, which lands a tabular blob inside the SOP
string. This helper turns the bytes into a readable markdown table so the
downstream KB agents can actually consume the content.

Failure mode is "render less prettily than ideal" — never lose content.
"""
from __future__ import annotations

import csv
import io
import logging
from typing import List, Optional

logger = logging.getLogger(__name__)

_PREFERRED_DELIMITERS = ",;\t|"


def _decode_bytes(file_bytes: bytes) -> str:
    """Try utf-8-sig (handles BOM), then cp1252, then utf-8 with replacement."""
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return file_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return file_bytes.decode("utf-8", errors="replace")


def _sniff_delimiter(sample: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=_PREFERRED_DELIMITERS)
        return dialect.delimiter
    except csv.Error:
        return ","


def _escape_cell(value: Optional[str]) -> str:
    if value is None:
        return ""
    # Collapse newlines so a multi-line cell stays in one row, and escape pipes
    # so they don't break the markdown table syntax.
    return value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "\\|").strip()


def _render_markdown_table(rows: List[List[str]]) -> Optional[str]:
    if not rows:
        return None
    header = [_escape_cell(c) for c in rows[0]]
    if not any(h for h in header):
        return None
    width = len(header)
    lines: List[str] = []
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * width) + " |")
    for row in rows[1:]:
        cells = [_escape_cell(c) for c in row]
        if len(cells) < width:
            cells = cells + [""] * (width - len(cells))
        elif len(cells) > width:
            # Merge overflow into the last cell so we don't truncate data.
            cells = cells[: width - 1] + [_escape_cell(",".join(row[width - 1 :]))]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _fenced_fallback(filename: str, decoded: str) -> str:
    return f"### CSV: {filename}\n\n```\n{decoded}\n```"


def csv_bytes_to_markdown(file_bytes: bytes, filename: str) -> str:
    """Render uploaded CSV bytes as a readable markdown table.

    On any parse failure, returns the decoded text inside a fenced block so we
    never silently lose the document's content.
    """
    if not file_bytes:
        return f"### CSV: {filename}\n\n(empty file)"

    decoded = _decode_bytes(file_bytes)
    sample = decoded[:8192] if decoded else ""
    delimiter = _sniff_delimiter(sample) if sample else ","

    try:
        reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)
        rows = [row for row in reader if any((cell or "").strip() for cell in row)]
    except csv.Error as exc:
        logger.warning("csv_to_markdown: parse failed for %s: %s", filename, exc)
        return _fenced_fallback(filename, decoded)

    table = _render_markdown_table(rows)
    if table is None:
        return _fenced_fallback(filename, decoded)

    return f"### CSV: {filename}\n\n{table}"
