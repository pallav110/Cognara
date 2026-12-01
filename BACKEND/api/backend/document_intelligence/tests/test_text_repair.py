"""Tests for the line-break text repair.

Docling's OCR drops the hyphen and the line break where a PDF word
continues on the next line, so "works best-" + "the mean" arrives as
"works bestthe". The PDF's own text layer has the correct text, so the
damage is repaired from there -- and only from there.
"""
from __future__ import annotations

from document_intelligence.text_repair import (
    _page_joins,
    _repair_block_text,
    repair_blocks_against_pdf,
)


def test_page_joins_finds_the_pdf_line_break():
    page = "works best—\r\nthe mean and variance of the test error"
    joins = _page_joins(page)
    assert "bestthe" in joins
    assert joins["bestthe"] == "best—\nthe"


def test_page_joins_uses_the_pdf_hyphen_not_a_guess():
    """A hyphen inside a word ("cross-entropy") is not a line-break join.

    The join is only a break *inside* one word, so the hyphen has to sit
    between two letter runs with nothing between them. "cross-entropy" has
    a whole word on each side of the hyphen and must be left alone.
    """
    assert _page_joins("cross-entropy\r\nloss is used") == {}


def test_page_joins_handles_a_real_line_break_with_a_plain_hyphen():
    page = "the algo-\r\nrithm converges"
    joins = _page_joins(page)
    assert "algorithm" in joins
    assert joins["algorithm"] == "algo-\nrithm"


def test_page_joins_ignores_a_normal_line_break():
    page = "a full line of text\r\nand then the next line"
    assert _page_joins(page) == {}


def test_repair_undoes_the_glued_word():
    joins = _page_joins("works best—\r\nthe mean and variance")
    repaired = _repair_block_text(
        "Erhan et al. also provide some answers to when pretraining works bestthe mean and variance",
        joins,
    )
    assert repaired is not None
    assert "works best—\nthe mean" in repaired
    assert "bestthe" not in repaired


def test_repair_leaves_an_undamaged_block_alone():
    joins = _page_joins("works best—\r\nthe mean and variance")
    text = "A perfectly ordinary sentence about neural networks."
    assert _repair_block_text(text, joins) is None


def test_repair_does_not_touch_a_glued_word_inside_a_longer_word():
    """`bestthe` inside `besttheories` is a different word, not a join."""
    joins = _page_joins("works best—\r\nthe mean and variance")
    text = "They invented besttheories of their own."
    assert _repair_block_text(text, joins) is None


def test_repair_without_joins_does_nothing():
    assert _repair_block_text("some text", {}) is None
    assert _repair_block_text("", {"bestthe": "best—\nthe"}) is None


def test_repair_blocks_against_pdf_uses_the_supplied_page_texts():
    """The page text can be supplied, so no PDF file is needed."""
    blocks = [
        {"text": "when pretraining works bestthe mean", "page_start": 3},
        {"text": "an untouched sentence", "page_start": 3},
        {"text": "on another page entirely", "page_start": 9},
    ]
    page_texts = ["", "", "works best—\r\nthe mean", "", "", "", "", "", "no joins here"]
    repairs = repair_blocks_against_pdf(blocks, pdf_path=None, page_texts=page_texts)
    assert repairs == {0: "when pretraining works best—\nthe mean"}


def test_repair_blocks_against_pdf_without_page_texts_is_a_no_op():
    blocks = [{"text": "works bestthe mean", "page_start": 1}]
    assert repair_blocks_against_pdf(blocks, pdf_path=None, page_texts=[]) == {}


def test_repair_blocks_against_pdf_ignores_a_page_out_of_range():
    blocks = [{"text": "works bestthe mean", "page_start": 99}]
    page_texts = ["works best—\r\nthe mean"]
    assert repair_blocks_against_pdf(blocks, pdf_path=None, page_texts=page_texts) == {}
