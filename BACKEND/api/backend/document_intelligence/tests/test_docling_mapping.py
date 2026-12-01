"""Docling dict → ParsedDocument mapping from a saved fixture (no Docling install)."""
import json
from pathlib import Path

from document_intelligence.parsers import normalize_docling_dict

FIXTURE = Path(__file__).parent / "fixtures" / "docling_sample.json"


def test_normalize_docling_dict_maps_blocks_tables_pages():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    parsed = normalize_docling_dict(
        raw,
        document_id="fixture_doc",
        filename="fixture.pdf",
        parser_version="test",
    )
    assert parsed.pages_count == 2
    assert parsed.parser_name == "docling"
    assert parsed.line_numbering == "reading_order_on_page"
    assert parsed.block_order == "docling_body"

    # Body order: heading, para, table, revenue para, picture — not texts-then-tables
    kinds = [b.content_type for b in parsed.blocks]
    assert kinds == ["heading", "paragraph", "table", "paragraph", "figure"]

    headings = [b for b in parsed.blocks if b.content_type == "heading"]
    assert headings[0].text == "Risk Factors"
    assert headings[0].page_start == 1
    assert headings[0].line_start == 1
    assert headings[0].charspan_start == 0
    assert headings[0].bbox is not None
    assert headings[0].bbox.l == 72
    assert headings[0].citation(filename=parsed.filename) == "fixture.pdf p.1 l.1"

    para = next(b for b in parsed.blocks if "First line" in b.text)
    assert para.line_start == 2
    assert para.line_end == 3

    assert len(parsed.tables) == 1
    table = parsed.tables[0]
    assert table.rows == 2
    assert table.columns == 2
    assert table.page_start == 2
    assert table.line_start == 1  # first block on page 2 in body order
    assert table.cells[0].text == "Year"
    assert table.cells[-1].text == "10"
    assert "table:table-0" in table.citation(filename=parsed.filename, row=1, col=1)

    cite = parsed.cite_block(headings[0].block_id)
    assert cite is not None
    assert cite.format() == "fixture.pdf p.1 l.1"



def test_charspan_is_kept_only_when_it_indexes_the_stored_text():
    """An offset that cannot index its own text is dropped, never clamped.

    Real Docling output contains list items whose charspan runs two characters
    past the stored text. Keeping such an offset lets a later consumer slice the
    wrong characters; None is the honest value.
    """
    raw = {
        "pages": {"1": {"page_no": 1}},
        "body": {"children": [{"$ref": "#/texts/0"}, {"$ref": "#/texts/1"}]},
        "texts": [
            {
                "self_ref": "#/texts/0",
                "label": "list_item",
                "text": "a short list item.",
                "prov": [{"page_no": 1, "charspan": [0, 22]}],  # text is 18 chars
            },
            {
                "self_ref": "#/texts/1",
                "label": "text",
                "text": "fits exactly.",
                "prov": [{"page_no": 1, "charspan": [0, 13]}],
            },
        ],
        "tables": [],
        "pictures": [],
    }
    parsed = normalize_docling_dict(raw, document_id="d", filename="a.pdf", parser_version="t")

    out_of_range = next(b for b in parsed.blocks if "short list item" in b.text)
    assert out_of_range.charspan_start is None
    assert out_of_range.charspan_end is None

    exact = next(b for b in parsed.blocks if "fits exactly" in b.text)
    assert (exact.charspan_start, exact.charspan_end) == (0, 13)
