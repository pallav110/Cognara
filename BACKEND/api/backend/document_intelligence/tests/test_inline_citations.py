"""Inline citation rendering: the model may not invent a citation (Part F).

The answer body is the only place a model-authored `[N]` marker can appear.
`render_inline_citations` reconciles those evidence-block numbers with the
Sources list and deletes anything it cannot ground, so a claim either carries a
real, resolvable `[PDF + N]` chip or carries no citation at all.

These tests pin that behaviour against the exact shapes the answer path passes.
"""
from __future__ import annotations

from document_intelligence.answer import render_inline_citations


def _hit(citation: str, chunk_id: str = "c1") -> dict:
    return {"citation": citation, "chunk_id": chunk_id}


def test_marker_resolves_to_its_sources_position():
    hits = [_hit("a.pdf p.1 l.1"), _hit("a.pdf p.9 l.2")]
    body, diag = render_inline_citations("Claim one [1]. Claim two [2].", hits, [h["citation"] for h in hits])

    assert body == "Claim one [PDF + 1]. Claim two [PDF + 2]."
    assert diag == {"inline_markers": 2, "inline_dropped": 0}


def test_evidence_number_maps_through_the_sources_order():
    """Block #2 is Sources #1 when block #1 had no citation; the chip must follow Sources."""
    hits = [_hit(""), _hit("b.pdf p.4 l.7")]
    cites = [h["citation"] for h in hits if h["citation"]]
    body, diag = render_inline_citations("Only the second block is citable [2].", hits, cites)

    assert body == "Only the second block is citable [PDF + 1]."
    assert diag["inline_dropped"] == 0


def test_a_marker_with_no_evidence_block_is_deleted():
    """A model-written [3] with only two evidence blocks is not a citation."""
    hits = [_hit("a.pdf p.1 l.1"), _hit("a.pdf p.2 l.1")]
    body, diag = render_inline_citations("Unsupported claim [3].", hits, [h["citation"] for h in hits])

    assert "[PDF" not in body
    assert "Unsupported claim." in body
    assert diag["inline_dropped"] == 1


def test_a_marker_for_an_uncitable_block_is_deleted():
    """The block exists but produced no citation string: nothing to point at."""
    hits = [_hit(""), _hit("a.pdf p.2 l.1")]
    body, diag = render_inline_citations("Claim [1].", hits, ["a.pdf p.2 l.1"])

    assert "[PDF" not in body
    assert diag["inline_dropped"] == 1


def test_a_run_of_markers_collapses_to_distinct_chips():
    """A run of markers becomes ONE marker carrying the whole chip list.

    The model cites the same evidence block after every sentence it draws
    from it, so a two-sentence answer produced eight pills where two
    sentences were. The answer read as duplicated and the pills broke the
    prose into fragments.

    So a run of more than one chip collapses into a single marker whose link
    target carries the full list. The client renders it as one small
    superscript; hovering it lists the sources; clicking it opens the first.
    A single chip still renders as its own pill, because one pill is not
    noise.
    """
    hits = [_hit("a.pdf p.1 l.1"), _hit("a.pdf p.2 l.1")]
    body, _ = render_inline_citations("See [1, 2, 1].", hits, [h["citation"] for h in hits])

    assert body == "See [PDF + 1-2](cite://group/1,2)."
    # The repeated marker contributes no second chip.
    assert body.count("cite://group") == 1


def test_a_single_chip_stays_a_plain_pill():
    """One chip is not noise, so it is not collapsed."""
    hits = [_hit("a.pdf p.1 l.1")]
    body, _ = render_inline_citations("See [1].", hits, [h["citation"] for h in hits])

    assert body == "See [PDF + 1]."
    assert "cite://group" not in body


def test_a_partly_grounded_run_keeps_only_the_grounded_chips():
    hits = [_hit("a.pdf p.1 l.1")]
    body, diag = render_inline_citations("Mixed [1, 7].", hits, [h["citation"] for h in hits])

    assert body == "Mixed [PDF + 1]."
    assert diag["inline_dropped"] == 1


def test_dropping_a_marker_does_not_leave_double_spaces():
    hits = [_hit("a.pdf p.1 l.1")]
    body, _ = render_inline_citations("Grounded [1] and dropped [9] here.", hits, [h["citation"] for h in hits])

    assert body == "Grounded [PDF + 1] and dropped here."


def test_typed_citation_syntax_is_removed_entirely():
    """The model's own `(source: ...)`-style citation must not survive either."""
    hits = [_hit("a.pdf p.1 l.1")]
    body, _ = render_inline_citations("Fact (source: a.pdf p.1) [1].", hits, [h["citation"] for h in hits])

    assert "source:" not in body
    assert "[PDF + 1]" in body


def test_an_empty_body_stays_empty():
    body, diag = render_inline_citations("", [], [])
    assert body == ""
    assert diag == {"inline_markers": 0, "inline_dropped": 0}


def test_no_citations_means_no_chips_and_no_crash():
    body, diag = render_inline_citations("Plain answer with [1] in it.", [_hit("")], [])

    assert "[PDF" not in body
    assert diag["inline_markers"] == 0
