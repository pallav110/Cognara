"""Typo-tolerant retrieval.

A reader types "show me the diagras" and the document says "diagram".
BM25 is an exact-token matcher, so the typo scores zero against every
chunk and the answer path abstains on a document that plainly contains the
thing that was asked for.

These tests pin the two properties that make the correction safe: the
document is the dictionary, and ambiguity is never resolved by guessing.
"""
from document_intelligence.typo_tolerance import (
    correct_token,
    corrected_terms,
    document_vocabulary,
    expand_query_with_corrections,
)

VOCAB = [
    "diagram",
    "architecture",
    "network",
    "gateway",
    "retention",
    "pipeline",
]


def test_a_single_typo_is_corrected():
    assert correct_token("diagras", VOCAB) == "diagram"


def test_a_transposition_is_corrected():
    """Transposed letters are the most common typo there is."""
    assert correct_token("architetcure", VOCAB) == "architecture"


def test_a_word_already_in_the_document_is_left_alone():
    assert correct_token("gateway", VOCAB) is None


def test_an_unrelated_word_is_not_corrected():
    """A word that is simply absent is not a typo to be second-guessed."""
    assert correct_token("kubernetes", VOCAB) is None


def test_a_short_word_is_not_corrected():
    """Correcting three-letter words ruins queries more often than it helps."""
    assert correct_token("cat", VOCAB) is None


def test_an_ambiguous_correction_is_refused():
    """Two equally close words mean the reader meant something else."""
    vocab = ["part", "cast", "diagram"]
    assert correct_token("past", vocab) is None


def test_the_distance_limit_is_respected():
    """Three edits is a different word, not a typo."""
    assert correct_token("diag", ["diagram"]) is None


def test_two_edits_are_allowed_on_a_long_word():
    assert correct_token("recieve", ["receive"]) == "receive"


def test_only_the_distinctive_words_are_corrected():
    """Correcting a common word changes the question's shape, not its topic."""
    terms = corrected_terms("show me the diagras of this architecture", VOCAB)
    assert "diagram" in terms
    assert "architecture" not in terms


def test_the_query_keeps_its_original_words():
    """The correction is additive: a wrong one costs noise, not the answer."""
    expanded = expand_query_with_corrections("show me the diagras", VOCAB)
    assert expanded.startswith("show me the diagras")
    assert "diagram" in expanded


def test_a_correct_query_is_not_widened():
    assert expand_query_with_corrections("show me the diagram", VOCAB) == "show me the diagram"


def test_the_vocabulary_comes_from_the_document():
    """The document is the dictionary, so a correction is always in it."""
    chunks = [{"text": "The architecture diagram shows the gateway pipeline."}]
    vocabulary = document_vocabulary(chunks)
    assert "architecture" in vocabulary.values()
    assert "diagram" in vocabulary.values()
    assert "kubernetes" not in vocabulary.values()


def test_the_vocabulary_keeps_the_readable_surface_form():
    """The stem is the key; the word a reader would recognise is the value."""
    vocabulary = document_vocabulary([{"text": "The architectures differ."}])
    assert vocabulary["architectur"] == "architectures"


def test_the_heading_is_part_of_the_vocabulary():
    """A section called "Architecture Diagram" uses that word."""
    chunks = [{"text": "It shows the flow.", "heading_text": "Architecture Diagram"}]
    vocabulary = document_vocabulary(chunks)
    assert "diagram" in vocabulary.values()
    assert "architecture" in vocabulary.values()


def test_a_chunk_object_is_accepted():
    class _Chunk:
        text = "The retention policy is 30 days."
        heading_text = ""

    assert "retention" in document_vocabulary([_Chunk()]).values()


def test_a_typo_in_a_query_is_corrected_to_the_documents_word():
    """The end-to-end property: the correction is a word the document has."""
    vocabulary = document_vocabulary([{"text": "The architecture diagram shows the flow."}])
    assert correct_token("diagras", vocabulary) == "diagram"


def _index_over_sections():
    """An index with several sections, so the ranking is actually exercised.

    A one-chunk index would pass the test below whatever the ranking did --
    there is nowhere else for a hit to land. Separate sections make the
    question meaningful: the typo'd query has to reach *this* section.
    """
    from document_intelligence.chunking import chunk_document
    from document_intelligence.index import ChunkIndex
    from document_intelligence.models import DocumentBlock, ParsedDocument

    sections = [
        (
            "System Architecture",
            "The architecture diagram shows the ingestion path from the "
            "gateway through the pipeline into the event store.",
        ),
        (
            "Retention Policy",
            "The retention policy keeps event data for thirty days before "
            "the compaction job removes it.",
        ),
        (
            "Gardening Notes",
            "Compost should be turned weekly and the soil kept damp.",
        ),
    ]

    blocks = []
    line = 1
    for heading, body in sections:
        blocks.append(
            DocumentBlock(
                block_id=f"h{line}",
                content_type="heading",
                text=heading,
                page_start=1,
                line_start=line,
                line_end=line,
            )
        )
        line += 1
        blocks.append(
            DocumentBlock(
                block_id=f"p{line}",
                content_type="paragraph",
                text=body,
                page_start=1,
                line_start=line,
                line_end=line,
            )
        )
        line += 1

    doc = ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=blocks,
    )
    return ChunkIndex.build(chunk_document(doc, max_chars=4000), with_dense=False)


def test_a_mistyped_query_still_finds_the_right_passage():
    """The property that matters: the reader gets an answer, not an abstention."""
    index = _index_over_sections()
    hits = index.search("show me the architetcure diagras", top_k=3, mode="bm25")
    assert hits
    assert hits[0]["heading_text"] == "System Architecture"


def test_a_mistyped_query_would_otherwise_have_scored_nothing():
    """Without the correction the typo scores zero against every chunk.

    This is the failure the correction exists to prevent: BM25 matches on
    whole tokens, so a word the document does not contain contributes
    nothing, and a query made only of such words is invisible to the
    index -- the answer path then abstains on a document that plainly
    contains the thing that was asked for.
    """
    index = _index_over_sections()
    uncorrected = index._bm25.search("architetcure", top_k=3)
    assert all(score == 0.0 for _, score in uncorrected)

    corrected = index.search("architetcure", top_k=3, mode="bm25")
    assert corrected[0]["heading_text"] == "System Architecture"
    assert corrected[0]["score"] > 0


def test_a_typo_does_not_send_the_reader_to_the_wrong_section():
    """The correction must not pull in an unrelated section."""
    index = _index_over_sections()
    hits = index.search("retension policy", top_k=3, mode="bm25")
    assert hits[0]["heading_text"] == "Retention Policy"
    assert all(h["score"] == 0.0 for h in hits[1:])


def test_a_correctly_spelled_query_is_unaffected():
    """The correction must not disturb a query that was already right."""
    index = _index_over_sections()
    hits = index.search("architecture diagram", top_k=3, mode="bm25")
    assert hits
    assert hits[0]["heading_text"] == "System Architecture"
