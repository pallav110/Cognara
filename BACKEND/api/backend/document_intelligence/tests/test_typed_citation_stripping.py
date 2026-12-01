"""Regression tests: a model-typed filename+page must never reach the reader.

The answer body is supposed to carry no filename or page of its own -- the
UI renders those from the retrieved evidence as `[PDF + N]` pills. When a
model typed one anyway, the anti-hallucination filter removed it.

The filter's extension list was narrower than the formats the app actually
holds, so "deck.pptx p.12" and "sheet.xlsm p.4" survived and reached the
reader as if they were real provenance. The separator was also
whitespace-only, so "report.pdf, p.12" survived.
"""
from __future__ import annotations

import pytest

from document_intelligence.answer import _TYPED_PROSE_CITATION_RE


@pytest.mark.parametrize(
    "body",
    [
        "The figure appears in deck.pptx p.12.",
        "The figure appears in sheet.xlsm p.12.",
        "The figure appears in report.pdf, p.12.",
        "The figure appears in report.pdf page 12.",
        "The figure appears in book.docx p.3.",
        "The figure appears in data.csv p.3.",
        "The figure appears in notes.md p.3.",
        "See report.pdf p.12 for details.",
        "From sheet.xlsx p.4.",
        "Source: slides.pptx p.7.",
    ],
)
def test_model_typed_citations_are_removed(body):
    cleaned = _TYPED_PROSE_CITATION_RE.sub("", body)
    assert "p.12" not in cleaned
    assert "p.3" not in cleaned
    assert "p.4" not in cleaned
    assert "p.7" not in cleaned
    assert "page 12" not in cleaned
    # The filename must be gone too.
    for ext in (".pdf", ".docx", ".xlsx", ".xlsm", ".pptx", ".csv", ".md"):
        assert ext not in cleaned


def test_the_sentence_around_the_citation_survives():
    body = "The figure appears in deck.pptx p.12."
    cleaned = _TYPED_PROSE_CITATION_RE.sub("", body)
    assert "The figure appears in" in cleaned


def test_ordinary_prose_is_not_mangled():
    body = "The report covers page 12 of the appendix and the pdf is attached."
    cleaned = _TYPED_PROSE_CITATION_RE.sub("", body)
    # A bare "page 12" with no filename is not a citation and is left alone.
    assert "page 12" in cleaned


def test_every_supported_extension_is_covered():
    from document_intelligence.file_types import DOCUMENT_CITATION_EXTENSIONS

    for ext in DOCUMENT_CITATION_EXTENSIONS:
        body = f"See report.{ext} p.5."
        cleaned = _TYPED_PROSE_CITATION_RE.sub("", body)
        assert f".{ext}" not in cleaned, f".{ext} survived the stripper"


def test_upload_and_citation_extension_lists_are_consistent():
    """The three lists must not drift apart again."""
    from document_intelligence.file_types import (
        DOCUMENT_CITATION_EXTENSIONS,
        DOCUMENT_UPLOAD_EXTENSIONS,
    )
    from routers.connections import DOCUMENT_UPLOAD_EXTENSIONS as UPLOAD

    assert set(UPLOAD) == set(DOCUMENT_UPLOAD_EXTENSIONS)
    for ext in DOCUMENT_UPLOAD_EXTENSIONS:
        assert ext.lstrip(".") in DOCUMENT_CITATION_EXTENSIONS
