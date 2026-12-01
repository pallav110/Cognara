"""Structural (outline) questions: detection, heading selection, formatting."""
from __future__ import annotations

from document_intelligence.structure_query import (
    format_structural_answer,
    is_content_heading,
    is_structural_query,
    requested_topic_count,
    select_structural_headings,
)


def _chunk(
    heading: str,
    page: int,
    *,
    chunk_id: str = "c1",
    citation: str = "doc.pdf p.1",
):
    return {
        "chunk_id": chunk_id,
        "heading_text": heading,
        "page_start": page,
        "page_end": page,
        "citation": citation,
        "block_ids": [],
    }


# ── Detection ────────────────────────────────────────────────────────────

def test_enumeration_questions_are_structural():
    assert is_structural_query("top 50 topics that i should learn by heart to ace my exams")
    assert is_structural_query("what are the main topics of this document")
    assert is_structural_query("list the chapters")
    assert is_structural_query("give me the key concepts")
    assert is_structural_query("what should I know to prepare for the exam")


def test_factual_questions_are_not_structural():
    # A false positive here would turn "what is topic modelling?" into a
    # list of section titles instead of an answer.
    assert not is_structural_query("what is topic modelling")
    assert not is_structural_query("what is batch normalization")
    assert not is_structural_query("explain the contrastive loss")
    assert not is_structural_query("how many layers does the network have")
    assert not is_structural_query("what is the learning rate")
    assert not is_structural_query("summarize the document")


def test_empty_query_is_not_structural():
    assert not is_structural_query("")
    assert not is_structural_query("   ")


# ── Requested count ───────────────────────────────────────────────────────

def test_requested_topic_count():
    assert requested_topic_count("top 50 topics that i should learn") == 50
    assert requested_topic_count("give me the top 10 chapters") == 10
    assert requested_topic_count("list 25 key concepts") == 25
    # No count in the question -> the default.
    assert requested_topic_count("list the chapters") == 50


def test_requested_topic_count_is_bounded():
    assert requested_topic_count("top 0 topics") == 1
    assert requested_topic_count("top 99999 topics") == 200


def test_model_count_wins_over_the_regex():
    # The model reads the request too, and its reading wins.
    assert requested_topic_count("list the chapters", model_count=25) == 25
    assert requested_topic_count("top 50 topics", model_count=10) == 10
    # A model count of 0 means "no count given" -- the regex decides.
    assert requested_topic_count("top 50 topics", model_count=0) == 50


# ── Heading hygiene ───────────────────────────────────────────────────────

def test_furniture_headings_are_not_content():
    assert not is_content_heading("Contents")
    assert not is_content_heading("Index")
    assert not is_content_heading("Preface")
    assert not is_content_heading("c© 2016 Massachusetts Institute of Technology")
    assert not is_content_heading("The MIT Press Cambridge, Massachusetts London, England")
    assert not is_content_heading("42")
    assert not is_content_heading("end while")
    assert not is_content_heading("if x > 0 then")


def test_real_headings_are_content():
    assert is_content_heading("1.1 Who Should Read This Book?")
    assert is_content_heading("15.2 Transfer Learning and Domain Adaptation")
    assert is_content_heading("Introduction")


# ── Selection ────────────────────────────────────────────────────────────

def test_select_structural_headings_orders_by_page():
    chunks = [
        _chunk("1.1 First", 10),
        _chunk("1.2 Second", 20),
        _chunk("1.3 Third", 30),
    ]
    topics = select_structural_headings(chunks, limit=10)
    assert [t["heading"] for t in topics] == ["1.1 First", "1.2 Second", "1.3 Third"]
    assert [t["page_start"] for t in topics] == [10, 20, 30]


def test_running_headers_are_not_topics():
    # The same heading on every page is a running header, not a topic.
    chunks = [_chunk("Deep Learning", page) for page in range(1, 40)]
    chunks.append(_chunk("1.1 Real Section", 41))
    topics = select_structural_headings(chunks, limit=10)
    headings = [t["heading"] for t in topics]
    assert "1.1 Real Section" in headings
    assert "Deep Learning" not in headings


def test_selection_honours_the_limit():
    chunks = [_chunk(f"1.{i} Section {i}", i + 1) for i in range(1, 30)]
    topics = select_structural_headings(chunks, limit=5)
    assert len(topics) == 5


def test_selection_prefers_the_shallowest_level_that_fills_the_list():
    # Two chapters and many sections: asking for 10 wants the sections.
    chunks = [_chunk("1 First Part", 1), _chunk("2 Second Part", 50)]
    chunks += [_chunk(f"1.{i} Section {i}", i + 2) for i in range(1, 20)]
    topics = select_structural_headings(chunks, limit=10)
    assert len(topics) == 10
    # The two parts are shallower, so they are not the ones listed.
    assert all(not t["heading"].endswith("Part") for t in topics)


def test_no_headings_yields_no_topics():
    assert select_structural_headings([], limit=10) == []
    assert select_structural_headings([_chunk("", 1)], limit=10) == []


# ── Formatting ────────────────────────────────────────────────────────────

def test_format_structural_answer_lists_topics_with_pages():
    """The list names the topic and where it is, not the document's numbering.

    "1.1 First" reads as a numbered list item that happens to be about
    "First". A reader who asked what the document covers wants to know
    what the topic IS; the section number is the book's own bookkeeping
    and demotes it to a page reference.
    """
    chunks = [
        _chunk("1.1 First", 10),
        _chunk("1.2 Second", 20),
    ]
    topics = select_structural_headings(chunks, limit=10)
    text = format_structural_answer("list the topics", topics, filename="book.pdf")
    assert "**First** · p. 10" in text
    assert "**Second** · p. 20" in text
    assert "book.pdf" in text
    # The list is numbered.
    assert "1. " in text and "2. " in text
    # The document's own section number is not leading every line.
    assert "1.1 First" not in text


def test_format_structural_answer_keeps_the_explanation_the_model_wrote():
    """The model explains each topic; the list is an answer, not an index."""
    chunks = [_chunk("1.1 First", 10)]
    topics = select_structural_headings(chunks, limit=10)
    topics[0]["explanation"] = "the opening idea the book builds everything else on"
    text = format_structural_answer("list the topics", topics, filename="book.pdf")
    assert "**First** — the opening idea the book builds everything else on · p. 10" in text


def test_format_structural_answer_leads_with_the_model_opener():
    """The reader asked to understand the document, so it opens with what
    the document IS, before the list of what is inside it."""
    chunks = [_chunk("1.1 First", 10)]
    topics = select_structural_headings(chunks, limit=10)
    topics[0]["opener"] = (
        "This is a textbook on deep learning, and it builds up from the "
        "linear algebra foundations to modern architectures."
    )
    text = format_structural_answer("what is this", topics, filename="book.pdf")
    assert text.startswith("This is a textbook on deep learning")
    # The opener comes before the list.
    assert text.index("This is a textbook") < text.index("**First**")


def test_format_structural_answer_with_no_topics_is_empty():
    assert format_structural_answer("list the topics", [], filename="book.pdf") == ""


# ── Model classification ─────────────────────────────────────────────────

def test_model_classification_is_used_when_available(monkeypatch):
    """The decision model decides, not the keyword list."""
    from document_intelligence import structure_query

    monkeypatch.setenv("DOC_INTEL_STRUCTURE_DECISION", "live")
    calls = []

    def fake_model(query):
        calls.append(query)
        # A phrasing the regex does NOT know, that the model recognises.
        return (True, 25, {"mode": "decision_model", "probability": 0.9})

    monkeypatch.setattr(structure_query, "_model_is_structural", fake_model)
    assert structure_query.is_structural_query(
        "which bits of this am I likely to be examined on"
    )
    assert calls == ["which bits of this am I likely to be examined on"]


def test_model_can_veto_a_keyword_match(monkeypatch):
    """The model's NO is honoured for a question the regex liked."""
    from document_intelligence import structure_query

    monkeypatch.setenv("DOC_INTEL_STRUCTURE_DECISION", "live")
    monkeypatch.setattr(
        structure_query,
        "_model_is_structural",
        lambda q: (False, 0, {"mode": "decision_model", "probability": 0.05}),
    )
    # The regex would call this structural, but it asks about a specific
    # concept, so the model says no and the ordinary path is used.
    assert not structure_query.is_structural_query("what is topic modelling")


def test_prefilter_is_used_when_the_model_is_unavailable(monkeypatch):
    from document_intelligence import structure_query

    monkeypatch.setenv("DOC_INTEL_STRUCTURE_DECISION", "off")
    assert structure_query.is_structural_query("list the chapters")
    assert not structure_query.is_structural_query("what is batch normalization")


def test_decision_questions_use_supported_types():
    """The gateway supports boolean / choice / score -- not number."""
    from document_intelligence.structure_query import STRUCTURE_DECISION_QUESTIONS

    for spec in STRUCTURE_DECISION_QUESTIONS.values():
        assert spec["type"] in ("boolean", "choice", "score")


# ── The decision model is asked once per question ────────────────────────

def test_structural_answer_asks_the_model_only_once(monkeypatch):
    """The model is not asked the same question twice per answer.

    The answer path calls `_model_is_structural` to get the verdict, and
    then used to call `is_structural_query` to check the pre-filter.
    `is_structural_query` asks the model *again* -- a second round trip
    to the decision API for an answer already in hand, on every single
    question. It cost ~400ms per question and doubled the decision
    traffic.

    The pre-filter is a pure function of the question text, so it is
    consulted directly instead.
    """
    from document_intelligence import answer as answer_mod
    from document_intelligence import structure_query
    from document_intelligence.index import ChunkIndex
    from document_intelligence.models import ChunkPack, DocumentChunk

    calls: list[str] = []

    def fake_model(query):
        calls.append(query)
        # Not structural: the model says no, so the answer path should
        # fall through to the ordinary retrieval path.
        return (False, 0, {"mode": "decision_model", "probability": 0.05})

    monkeypatch.setenv("DOC_INTEL_STRUCTURE_DECISION", "live")
    monkeypatch.setattr(structure_query, "_model_is_structural", fake_model)
    # The answer module imports the helper inside the function, so the
    # patch above is picked up on each call.
    monkeypatch.setattr(answer_mod, "_maybe_structural_answer", answer_mod._maybe_structural_answer)

    chunk = DocumentChunk(
        chunk_id="c1",
        document_id="d1",
        filename="doc.pdf",
        policy="default",
        text="Some text about dropout.",
        char_count=24,
        max_chars_budget=1000,
        heading_text="Regularization",
        citation="doc.pdf p.1",
    )
    pack = ChunkPack(
        document_id="d1",
        filename="doc.pdf",
        policy="default",
        max_chars_budget=1000,
        chunk_count=1,
        chunks=[chunk],
    )
    index = ChunkIndex(pack)

    result = answer_mod._maybe_structural_answer(
        "what is batch normalization",
        index=index,
        hits=[],
        mode="bm25",
        effective="bm25",
        top_k=5,
        min_score=None,
        top_score=None,
    )

    assert result is None, "a non-structural question must not produce a structural answer"
    assert calls == ["what is batch normalization"], (
        f"the decision model was asked {len(calls)} times for one question"
    )
