"""Tests for the figure pipeline.

The feature this guards: "show me the diagram" has to produce a diagram.

Three things have to hold for that:
  1. the document's figures are detected and described,
  2. the right figures are chosen for a given question,
  3. a document that has NO figures says so, instead of the generic
     "not enough evidence in the document" refusal.
"""
from __future__ import annotations

import pytest


# --------------------------------------------------------------------------
# Asking for a figure
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "query,expected",
    [
        ("show me some diagras here", True),          # typo
        ("can you show me the diagrams", True),
        ("display the architecture diagram", True),
        ("what does the flowchart show", True),
        ("show me an image of the network", True),
        ("give me a picture of the model", True),
        ("what is the biasness of the model", False),
        ("summarise the document", False),
        ("", False),
    ],
)
def test_asks_for_a_figure(query, expected):
    from document_intelligence.figure_serving import asks_for_a_figure

    assert asks_for_a_figure(query) is expected


# --------------------------------------------------------------------------
# Choosing the figures
# --------------------------------------------------------------------------

def _figure(**kwargs):
    base = {
        "figure_id": "fig_1",
        "page_number": 3,
        "page_start": 3,
        "page_end": 3,
        "kind": "vector",
        "caption": "VGG-16 architecture",
        "heading": "Model architecture",
        "description": "A stack of convolutional layers ending in a classifier.",
        "retrieval_text": "",
    }
    base.update(kwargs)
    return base


def test_figure_matches_query_on_its_own_words():
    from document_intelligence.figure_serving import figure_matches_query

    figure = _figure()
    assert figure_matches_query(figure, "explain the VGG-16 architecture") is True
    assert figure_matches_query(figure, "what is the biasness") is False


def test_figure_matching_ignores_plural_and_case():
    from document_intelligence.figure_serving import figure_matches_query

    figure = _figure(caption="Pipeline flow", description="Ingest then parse.")
    assert figure_matches_query(figure, "show the PIPELINES") is True


# --------------------------------------------------------------------------
# The "no figures" answer
# --------------------------------------------------------------------------

def test_no_figures_reply_says_there_are_no_pictures():
    from document_intelligence.figure_serving import no_figures_reply

    text = no_figures_reply("show me the diagram", filename="report.pdf")
    assert "no diagrams, figures or images" in text
    assert "report.pdf" in text
    # The generic refusal is the wrong sentence for this case.
    assert "Not enough evidence" not in text
    assert "isn't available in any of the attached knowledge" not in text


def test_no_figures_reply_without_a_filename():
    from document_intelligence.figure_serving import no_figures_reply

    text = no_figures_reply("show me the diagram")
    assert "no diagrams, figures or images" in text
    assert " in " not in text.split("contains")[1][:40]


# --------------------------------------------------------------------------
# The engine's "not available" wording
# --------------------------------------------------------------------------

def test_not_available_text_is_figure_aware():
    from proactive_engine.composer import not_available_text
    from proactive_engine.executors import ANSWERED, BranchResult

    class _Source:
        name = "ARCHITECTURE_DOCUMENTATION.pdf"
        key = "doc"
        kind = "document"
        engine = "document"
        profile = {}

    result = BranchResult(
        source=_Source(),
        question="show me some diagrams here",
        status=ANSWERED,
        text="",
    )
    text = not_available_text([result], question="show me some diagrams here")
    assert "for diagrams, figures and images, and there are none" in text
    assert "isn't available in any of the attached knowledge" not in text


def test_not_available_text_is_unchanged_for_an_ordinary_question():
    from proactive_engine.composer import not_available_text
    from proactive_engine.executors import ANSWERED, BranchResult

    class _Source:
        name = "report.pdf"
        key = "doc"
        kind = "document"
        engine = "document"
        profile = {}

    result = BranchResult(source=_Source(), question="what is X", status=ANSWERED, text="")
    text = not_available_text([result], question="what is the revenue")
    assert "isn't available in any of the attached knowledge" in text


# --------------------------------------------------------------------------
# The engine carries the figures into the answer blocks
# --------------------------------------------------------------------------

def test_figure_block_is_emitted_and_the_payload_carries_the_figures():
    from proactive_engine import engine as engine_mod
    from proactive_engine.executors import ANSWERED, BranchResult

    class _Source:
        name = "report.pdf"
        key = "doc"
        kind = "document"
        engine = "document"
        profile = {}

    figure = {
        "figure_id": "fig_1",
        "page_start": 4,
        "page_end": 4,
        "url": "/connections/7/documents/j1/figures/fig_1",
        "description": "A flowchart.",
    }
    result = BranchResult(
        source=_Source(),
        question="show the diagram",
        status=ANSWERED,
        text="Here it is.",
        meta={"figures": [figure]},
    )

    blocks = engine_mod._blocks_for([result], "Here it is.")
    figure_blocks = [b for b in blocks if b["block_type"] == "figure"]
    assert len(figure_blocks) == 1
    assert figure_blocks[0]["figures"] == [figure]

    payload = engine_mod._compat_payload(blocks, "Here it is.")
    assert payload["figures"] == [figure]


def test_a_figure_does_not_change_the_answer_kind():
    from proactive_engine import engine as engine_mod
    from proactive_engine import sse
    from proactive_engine.executors import ANSWERED, BranchResult

    class _Source:
        name = "report.pdf"
        key = "doc"
        kind = "document"
        engine = "document"
        profile = {}

    result = BranchResult(
        source=_Source(),
        question="show the diagram",
        status=ANSWERED,
        text="Here it is.",
        meta={"figures": [{"figure_id": "f1", "url": "/x"}]},
    )
    blocks = engine_mod._blocks_for([result], "Here it is.")
    # A figure is an attachment, not a kind of answer.
    assert engine_mod._answer_kind(blocks) == sse.KIND_TEXT
