"""Plain-text parsing for formats Docling has no backend for.

Docling reads PDF, DOCX, XLSX, PPTX, HTML, MD, CSV, RTF, ODT and a dozen
more. It does NOT read plain JSON, YAML or SQL -- there is no backend for
them, only `JSON_DOCLING`, which is Docling's own export schema and has
nothing to do with a user's config file.

Those formats are plain text, so they are read as plain text: the content
is the content, and the structure a reader cares about is a heading
(line 1), a key, or a comment. The output is a normal `ParsedDocument`
with blocks and lines, so everything downstream -- chunking, citation,
the answer -- works exactly as it does for a PDF.

The result is a document that is *citable*: a JSON config is a real
source of facts, and "what is the rate limit" should be answerable from
it with a page-and-line citation, not refused.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from document_intelligence.models import DocumentBlock, ParsedDocument

PARSER_NAME = "plain_text"

# The formats handled here: text-based config and query files with no
# Docling backend.
PLAIN_TEXT_EXTENSIONS = frozenset(
    {".json", ".jsonl", ".yaml", ".yml", ".sql", ".xml", ".toml", ".ini", ".log"}
)

# A line that names a key or a section, e.g. `  "gateway": {` or
# `-- name: something` or `## A heading`.
_KEY_LINE_RE = re.compile(
    r"""^\s*(?:
        ["']?(?P<json>[A-Za-z0-9_.\-]+)["']?\s*[:=]\s*\S   # json/yaml/toml key
      | \#{1,6}\s+(?P<md>.+)$                                # markdown heading
      | --\s+(?P<sql>[\w ]+)$                                 # sql comment
      | /\*(?P<block>.+)\*/                                    # sql block comment
    )""",
    re.VERBOSE,
)


def is_plain_text_format(filename: str) -> bool:
    """True for a format that is read as text rather than converted."""
    return Path(str(filename or "")).suffix.lower() in PLAIN_TEXT_EXTENSIONS


def _classify(line: str) -> str:
    """The content type of a line, for the block it belongs to."""
    stripped = line.strip()
    if not stripped:
        return "other"
    if stripped.startswith("#") and stripped.lstrip("#").strip():
        return "heading"
    if _KEY_LINE_RE.match(stripped):
        return "heading"
    return "paragraph"


def parse_plain_text(
    path: Path,
    *,
    document_id: str,
    filename: Optional[str] = None,
    max_chars: int = 4_000_000,
) -> ParsedDocument:
    """Read a text-based config/query file as a document.

    The file is split into blocks: a heading-like line starts a block,
    and the lines under it belong to that block. A key line is a heading
    because it is what a reader navigates by -- "the gateway section" of
    a config file is the unit that holds a fact.
    """
    name = filename or Path(path).name
    started = datetime_now_iso()
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return ParsedDocument(
            document_id=document_id,
            filename=name,
            parser_name=PARSER_NAME,
            parse_started_at=started,
            errors=[f"{type(exc).__name__}: {exc}"],
        )

    truncated = len(raw) > max_chars
    if truncated:
        raw = raw[:max_chars]

    lines = raw.splitlines()
    blocks: list[DocumentBlock] = []
    current_type: Optional[str] = None
    current_lines: list[str] = []
    current_start = 1

    def flush(end_line: int) -> None:
        nonlocal current_type, current_lines, current_start
        if not current_lines or current_type is None:
            current_lines = []
            return
        text = "\n".join(current_lines).strip("\n")
        if text.strip():
            block_id = f"text-{len(blocks)}"
            blocks.append(
                DocumentBlock(
                    block_id=block_id,
                    content_type=current_type,
                    text=text,
                    page_start=1,
                    page_end=1,
                    line_start=current_start,
                    line_end=end_line,
                    source_locator=name,
                )
            )
        current_lines = []

    for number, line in enumerate(lines, start=1):
        kind = _classify(line)
        if kind == "heading" and current_lines:
            flush(number - 1)
            current_type = kind
            current_start = number
            current_lines = [line]
            continue
        if current_type is None:
            current_type = kind if kind != "other" else "paragraph"
            current_start = number
        current_lines.append(line)

    flush(len(lines))

    if not blocks:
        blocks = [
            DocumentBlock(
                block_id="text-0",
                content_type="paragraph",
                text=raw.strip(),
                page_start=1,
                page_end=1,
                line_start=1,
                line_end=max(1, len(lines)),
                source_locator=name,
            )
        ]

    errors: list[str] = []
    if truncated:
        errors.append(f"file truncated at {max_chars} characters")

    return ParsedDocument(
        document_id=document_id,
        filename=name,
        parser_name=PARSER_NAME,
        parser_version="1",
        parse_started_at=started,
        parse_seconds=0.0,
        pages_count=1,
        line_numbering="reading_order_on_page",
        block_order="by_kind_fallback",
        blocks=blocks,
        tables=[],
        errors=errors,
        source_kind=None,
        pipeline_settings={"parser": PARSER_NAME, "source": "plain_text"},
    )


def datetime_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
