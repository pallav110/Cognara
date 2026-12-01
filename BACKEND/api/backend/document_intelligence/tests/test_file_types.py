"""The upload allow-list must cover every format the citation layer knows.

Three copies of this list had drifted apart: the uploader took
.pdf/.docx/.xlsx, the citation formatter knew about .xlsm/.xls, and the
stripper knew about .txt/.csv/.md. So the pipeline could *cite* a format
it refused to *accept*, and a file Docling parses fine was rejected at
the door.
"""
from __future__ import annotations

from document_intelligence.file_types import (
    DOCUMENT_CITATION_EXTENSIONS,
    DOCUMENT_UPLOAD_EXTENSIONS,
    citation_extension_pattern,
)


def test_the_upload_list_covers_every_citable_extension():
    """A format the pipeline can cite must be a format it can accept.

    Otherwise a citation can name a document type the uploader refuses.
    """
    citable = {f".{ext}" for ext in DOCUMENT_CITATION_EXTENSIONS}
    missing = citable - DOCUMENT_UPLOAD_EXTENSIONS
    assert not missing, f"citable but not uploadable: {sorted(missing)}"


def test_the_upload_list_has_no_extra_types():
    """The uploader must not accept a type the pipeline cannot cite."""
    citable = {f".{ext}" for ext in DOCUMENT_CITATION_EXTENSIONS}
    extra = DOCUMENT_UPLOAD_EXTENSIONS - citable
    assert not extra, f"uploadable but not citable: {sorted(extra)}"


def test_the_common_office_and_text_formats_are_accepted():
    for ext in (
        ".pdf",
        ".docx",
        ".xlsx",
        ".pptx",
        ".md",
        ".markdown",
        ".txt",
        ".csv",
        ".json",
        ".html",
    ):
        assert ext in DOCUMENT_UPLOAD_EXTENSIONS, ext


def test_the_citation_pattern_matches_the_longest_extension_first():
    """`.markdown` must be tried before `.md`, or it is truncated."""
    pattern = citation_extension_pattern()
    assert pattern.index("markdown") < pattern.index("md")


def test_a_file_with_an_unknown_extension_is_not_accepted():
    for ext in (".exe", ".zip", ".png", ".mp4", ".py"):
        assert ext not in DOCUMENT_UPLOAD_EXTENSIONS, ext
