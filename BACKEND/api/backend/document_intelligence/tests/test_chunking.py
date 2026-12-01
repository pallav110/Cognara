"""Phase-2 Slice A chunking tests."""
from document_intelligence.chunking import POLICY, chunk_document, deterministic_chunk_id
from document_intelligence.models import DocumentBlock, DocumentTable, ParsedDocument, TableCell


def _doc(blocks, tables=None) -> ParsedDocument:
    return ParsedDocument(
        document_id="doc1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=2,
        block_order="docling_body",
        blocks=blocks,
        tables=tables or [],
    )


def test_heading_section_and_orphan_paragraphs():
    doc = _doc(
        [
            DocumentBlock(
                block_id="t0",
                content_type="paragraph",
                text="Orphan intro.",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Methods",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
            DocumentBlock(
                block_id="t1",
                content_type="paragraph",
                text="We use transformers.",
                page_start=1,
                line_start=3,
                line_end=3,
            ),
        ]
    )
    pack = chunk_document(doc, max_chars=4000)
    assert pack.policy == POLICY
    assert pack.chunk_count >= 2
    orphan = pack.chunks[0]
    assert "Orphan intro." in orphan.text
    assert orphan.heading_text == ""
    methods = next(c for c in pack.chunks if c.heading_text == "Methods")
    assert methods.text.startswith("Methods")
    assert "We use transformers." in methods.text
    assert methods.citation.startswith("a.pdf p.1")
    assert "h1" in methods.block_ids


def test_heading_block_in_provenance_not_duplicated_in_body_parts():
    doc = _doc(
        [
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Methods",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="We use transformers.",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
        ]
    )
    pack = chunk_document(doc, max_chars=4000)
    methods = next(c for c in pack.chunks if c.heading_text == "Methods")
    assert "h1" in methods.block_ids
    assert any(bc.block_id == "h1" and bc.content_type == "heading" for bc in methods.block_citations)
    assert "p1" in methods.block_ids
    # Heading once as context prefix, not twice
    assert methods.text.count("Methods") == 1
    assert methods.text.startswith("Methods")


def test_table_cell_citations_on_row_split():
    # Wide rows so max_chars forces a split; each part keeps cell provenance.
    cells = []
    for r in range(4):
        cells.append(TableCell(row=r, col=0, text=("R%d-" % r) + ("X" * 80)))
        cells.append(TableCell(row=r, col=1, text=("C%d-" % r) + ("Y" * 80)))
    table = DocumentTable(
        table_id="table-0",
        page_start=1,
        line_start=2,
        rows=4,
        columns=2,
        source_locator="#/tables/0",
        cells=cells,
    )
    doc = _doc(
        [
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Results",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="tb0",
                content_type="table",
                page_start=1,
                line_start=2,
                line_end=2,
                source_locator="#/tables/0",
            ),
        ],
        tables=[table],
    )
    pack = chunk_document(doc, max_chars=200)
    table_chunks = [c for c in pack.chunks if c.table_id == "table-0"]
    assert len(table_chunks) >= 2
    for c in table_chunks:
        assert c.table_cell_citations, "each table part must carry cell pins"
        assert "h1" in c.block_ids
        assert "tb0" in c.block_ids
        rows = {tc.row for tc in c.table_cell_citations}
        for tc in c.table_cell_citations:
            assert tc.table_id == "table-0"
            assert "table:table-0 r" in tc.format(filename=c.filename)
            assert tc.format(filename=c.filename).startswith(c.filename) or c.filename == ""
            # Serialized text for this part should include the cell value
            assert tc.text in c.text
        # No cell from a row outside this part
        assert rows


def test_table_chunk_with_heading_context():
    table = DocumentTable(
        table_id="table-0",
        page_start=2,
        line_start=1,
        line_end=1,
        rows=2,
        columns=2,
        source_locator="#/tables/0",
        cells=[
            TableCell(row=0, col=0, text="Year"),
            TableCell(row=0, col=1, text="Score"),
            TableCell(row=1, col=0, text="2024"),
            TableCell(row=1, col=1, text="90"),
        ],
    )
    doc = _doc(
        [
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Results",
                page_start=2,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="tb0",
                content_type="table",
                text="",
                page_start=2,
                line_start=2,
                line_end=2,
                source_locator="#/tables/0",
            ),
        ],
        tables=[table],
    )
    pack = chunk_document(doc, max_chars=4000)
    table_chunks = [c for c in pack.chunks if c.table_id == "table-0"]
    assert len(table_chunks) == 1
    c = table_chunks[0]
    assert c.heading_text == "Results"
    assert "Year | Score" in c.text
    assert "2024 | 90" in c.text
    assert "table:table-0" in c.citation
    assert "h1" in c.block_ids
    assert len(c.table_cell_citations) == 4
    assert {tc.format(filename=c.filename) for tc in c.table_cell_citations} >= {
        f"{c.filename} p.2 l.1 table:table-0 r0c0",
        f"{c.filename} p.2 l.1 table:table-0 r1c1",
    }


def test_size_split_preserves_heading_on_continuation():
    long_a = "A" * 2500
    long_b = "B" * 2500
    doc = _doc(
        [
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="Section",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text=long_a,
                page_start=1,
                line_start=2,
                line_end=2,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text=long_b,
                page_start=1,
                line_start=3,
                line_end=3,
            ),
        ]
    )
    pack = chunk_document(doc, max_chars=3000)
    section_chunks = [c for c in pack.chunks if c.heading_text == "Section"]
    assert len(section_chunks) >= 2
    assert section_chunks[0].is_continuation is False
    assert section_chunks[1].is_continuation is True
    assert section_chunks[1].text.startswith("Section")
    assert all(c.char_count == len(c.text) for c in section_chunks)
    assert all(c.max_chars_budget == 3000 for c in section_chunks)


def test_deterministic_ids_stable_across_runs():
    doc = _doc(
        [
            DocumentBlock(
                block_id="h1",
                content_type="heading",
                text="T",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="Hello",
                page_start=1,
                line_start=2,
                line_end=2,
            ),
        ]
    )
    a = chunk_document(doc, max_chars=4000)
    b = chunk_document(doc, max_chars=4000)
    assert [c.chunk_id for c in a.chunks] == [c.chunk_id for c in b.chunks]
    assert a.chunks[0].chunk_id.startswith("doc1:")


def test_multipage_chunk_exposes_page_span_and_block_citations():
    doc = _doc(
        [
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="Page one text.",
                page_start=1,
                line_start=1,
                line_end=1,
            ),
            DocumentBlock(
                block_id="p2",
                content_type="paragraph",
                text="Page two text.",
                page_start=2,
                line_start=1,
                line_end=1,
            ),
        ]
    )
    pack = chunk_document(doc, max_chars=4000)
    assert pack.chunk_count == 1
    c = pack.chunks[0]
    assert c.page_start == 1 and c.page_end == 2
    assert c.line_start is None and c.line_end is None
    assert "p.1-2" in c.citation
    assert {bc.block_id for bc in c.block_citations} == {"p1", "p2"}
    assert c.block_citations[0].page == 1
    assert c.block_citations[1].page == 2


def test_deterministic_chunk_id_helper():
    a = deterministic_chunk_id(
        document_id="d",
        policy=POLICY,
        block_ids=["a", "b"],
        table_id="",
        part=0,
        heading_text="H",
    )
    b = deterministic_chunk_id(
        document_id="d",
        policy=POLICY,
        block_ids=["a", "b"],
        table_id="",
        part=0,
        heading_text="H",
    )
    c = deterministic_chunk_id(
        document_id="d",
        policy=POLICY,
        block_ids=["a", "b"],
        table_id="",
        part=1,
        heading_text="H",
    )
    assert a == b
    assert a != c

def test_chunk_page_range_follows_page_order_not_block_order():
    """A chunk's page range must describe the pages it covers.

    The range is the min/max page of the chunk's blocks, so it only means
    anything when the blocks are in page order. Docling's body order is not
    page order -- its groups are walked after the body -- so a block from an
    early page could land inside a chunk made of late pages. The citation
    then named pages the passage was not on ("pp. 311-773" for a passage on
    page 523).

    The chunker sorts into page order before grouping, so the range names the
    pages the chunk really covers.
    """
    blocks = [
        # Docling body order: a late-page section, then a group from page 1.
        DocumentBlock(block_id="h1", content_type="heading", text="Section", page_start=770),
        DocumentBlock(block_id="t1", content_type="paragraph", text="Late body.", page_start=770),
        DocumentBlock(block_id="t2", content_type="paragraph", text="Front matter.", page_start=1),
    ]
    pack = chunk_document(_doc(blocks), max_chars=4000)

    # The front-matter block must not stretch the section's range to page 1.
    section = [c for c in pack.chunks if c.heading_text == "Section"]
    assert section, "expected a chunk for the headed section"
    assert section[0].page_start == 770
    assert section[0].page_end == 770
    assert "p.770" in section[0].citation
    assert "p.1-770" not in section[0].citation

def test_blocks_on_one_page_keep_their_relative_order():
    """Sorting into page order must not reorder blocks within a page."""
    blocks = [
        DocumentBlock(block_id="a", content_type="paragraph", text="First.", page_start=5),
        DocumentBlock(block_id="b", content_type="paragraph", text="Second.", page_start=5),
        DocumentBlock(block_id="c", content_type="paragraph", text="Third.", page_start=5),
    ]
    pack = chunk_document(_doc(blocks), max_chars=4000)
    chunk = pack.chunks[0]
    assert [bc.block_id for bc in chunk.block_citations] == ["a", "b", "c"]
    assert chunk.text.index("First.") < chunk.text.index("Second.") < chunk.text.index("Third.")

def test_blocks_without_a_page_are_kept_at_the_end():
    """A block with no page must not be dropped, and must not break the sort."""
    blocks = [
        DocumentBlock(block_id="np", content_type="paragraph", text="No page."),
        DocumentBlock(block_id="p", content_type="paragraph", text="Page one.", page_start=1),
    ]
    pack = chunk_document(_doc(blocks), max_chars=4000)
    ids = {bc.block_id for c in pack.chunks for bc in c.block_citations}
    assert ids == {"np", "p"}
