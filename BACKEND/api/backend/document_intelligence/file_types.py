"""Shared document file-type constants.

The upload allow-list, the citation formatter and the anti-hallucination
stripper each had their own list of extensions, and they had drifted:

- the uploader accepted `.pdf`, `.docx`, `.xlsx`
- the citation formatter recognised `.xlsx`, `.xlsm`, `.xls`
- the stripper only removed `pdf|docx|xlsx|txt|csv|md`

So a model-typed citation such as "deck.pptx p.12" or "sheet.xlsm p.4"
survived the stripper and reached the reader as if it were provenance.

One list, used everywhere.
"""
from __future__ import annotations

# Extensions the document pipeline can hold and cite.
DOCUMENT_CITATION_EXTENSIONS: tuple[str, ...] = (
    "pdf",
    "docx",
    "doc",
    "xlsx",
    "xlsm",
    "xls",
    "pptx",
    "ppt",
    "txt",
    "csv",
    "md",
    "markdown",
    "json",
    "jsonl",
    "html",
    "htm",
)

# Extensions the upload endpoint accepts.
#
# This used to be three extensions, and three separate copies of the list
# had drifted apart: the uploader took .pdf/.docx/.xlsx, the citation
# formatter knew about .xlsm/.xls, and the stripper knew about .txt/.csv/.md.
# So the pipeline could *cite* formats it could not *accept*, and a file the
# parser handled fine was refused at the door.
#
# The parser is Docling, which handles all of these; the allow-list is the
# only thing that was narrow. The list now covers every format the citation
# layer already knew about, plus the text formats Docling reads directly.
DOCUMENT_UPLOAD_EXTENSIONS: frozenset[str] = frozenset(
    f".{ext}" for ext in DOCUMENT_CITATION_EXTENSIONS
)


def citation_extension_pattern() -> str:
    """A regex alternation over every citable extension.

    Ordered longest-first so ".markdown" is matched before ".md" and a
    filename ending in ".mdx" is not truncated to ".md".
    """
    ordered = sorted(DOCUMENT_CITATION_EXTENSIONS, key=len, reverse=True)
    return "|".join(ordered)
