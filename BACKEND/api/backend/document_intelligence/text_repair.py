"""Repair the words Docling's OCR glued together at a line break.

A PDF line that ends in a hyphen continues on the next line:

    "when pretraining works best-"
    "the mean and variance of the test error ..."

Docling's OCR drops both the hyphen and the line break, so the text becomes
"works bestthe". The reader sees a word that is not a word, and a search
for "works best" finds the wrong thing.

The PDF's own text layer has the correct text -- it keeps the hyphen and the
line break -- so it is the ground truth. This module finds the blocks whose
OCR text disagrees with the PDF on a line-break join and repairs them from
the PDF text.

Nothing here invents text. A repair is only applied where the PDF text
layer contains the same hyphenated join, and only at a word boundary in the
OCR text, so a block that was never damaged is left exactly as it was.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

# A line break inside a word in the PDF text layer: "word-<newline>word",
# including the typographic variants a PDF may use for the hyphen.
_BREAK_JOIN_RE = re.compile(
    r"([A-Za-z]{2,})([-‐‑–—])[ \t]*\r?\n[ \t]*([A-Za-z]{2,})"
)

# A word in the OCR text.
_WORD_RE = re.compile(r"[A-Za-z]+")


def _page_text_layers(pdf_path: Optional[str]) -> list[str]:
    """The PDF's own text, one string per page.

    Returns an empty list when the file cannot be read -- the caller then
    repairs nothing, which is the correct outcome for a document whose text
    layer we cannot see.
    """
    if not pdf_path:
        return []
    try:
        import pypdfium2
    except ImportError:
        logger.info("text_repair: pypdfium2 is not available; skipping the repair")
        return []
    try:
        pdf = pypdfium2.PdfDocument(pdf_path)
    except Exception as exc:  # noqa: BLE001 - a damaged PDF is not an error here
        logger.info("text_repair: could not open %s: %s", pdf_path, exc)
        return []
    try:
        return [pdf[i].get_textpage().get_text_range() for i in range(len(pdf))]
    except Exception as exc:  # noqa: BLE001
        logger.info("text_repair: could not read the text layer: %s", exc)
        return []


def _page_joins(page_text: str) -> dict[str, str]:
    """The PDF's line-break joins on one page.

    Maps the OCR's glued form of the join -- the head and the continuation
    with nothing between them -- to the PDF's own hyphenated form. Only
    joins the PDF really has are included, so a split is only accepted when
    the source confirms it.
    """
    joins: dict[str, str] = {}
    for m in _BREAK_JOIN_RE.finditer(page_text or ""):
        head, hyphen, tail = m.group(1), m.group(2), m.group(3)
        glued = (head + tail).lower()
        joins.setdefault(glued, f"{head}{hyphen}\n{tail}")
    return joins


def _repair_block_text(text: str, joins: dict[str, str]) -> Optional[str]:
    """The repaired text for one block, or None when it is not damaged.

    A join is only repaired where it stands as a whole word. "bestthe" in
    "...works bestthe mean..." is the damage; "bestthe" inside a longer
    word is not, and must be left alone.
    """
    if not text or not joins:
        return None

    out = text
    changed = False
    for glued, replacement in joins.items():
        pattern = re.compile(r"(?<![A-Za-z])" + re.escape(glued) + r"(?![A-Za-z])")
        new_text, n = pattern.subn(lambda _m: replacement, out)
        if n:
            out = new_text
            changed = True
    return out if changed else None


def repair_blocks_against_pdf(
    blocks: list[dict[str, Any]],
    *,
    pdf_path: Optional[str],
    page_texts: Optional[list[str]] = None,
) -> dict[int, str]:
    """Repair the blocks whose OCR text was glued at a line break.

    `blocks` are dicts with `text` and `page_start`. Returns a mapping of
    block index to the repaired text; blocks that were not damaged are not
    in it. The caller applies the repairs to its own objects.
    """
    if not blocks:
        return {}

    if page_texts is None:
        page_texts = _page_text_layers(pdf_path)
    if not page_texts:
        return {}

    repairs: dict[int, str] = {}
    for index, block in enumerate(blocks):
        page_no = block.get("page_start")
        if not isinstance(page_no, int) or page_no < 1 or page_no > len(page_texts):
            continue
        joins = _page_joins(page_texts[page_no - 1])
        if not joins:
            continue
        new_text = _repair_block_text(block.get("text") or "", joins)
        if new_text is None:
            continue
        repairs[index] = new_text

    if repairs:
        logger.info(
            "text_repair: repaired %d block(s) against the PDF text layer",
            len(repairs),
        )
    return repairs
