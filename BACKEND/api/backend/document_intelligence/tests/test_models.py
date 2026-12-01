"""Schema + gold-check unit tests (no Docling install required)."""
from document_intelligence.models import DocumentBlock, GoldSpec, ParsedDocument, format_citation
from document_intelligence.run_benchmark import auto_metrics, gold_checks


def test_parsed_document_defaults():
    doc = ParsedDocument(document_id="d1", filename="a.pdf", parser_name="docling")
    assert doc.pages_count == 0
    assert doc.blocks == []
    assert doc.tables == []
    assert doc.errors == []
    assert doc.line_numbering == "reading_order_on_page"
    # Provenance is absent until a parser reports it; an empty dict must never
    # be read as "OCR ran" or "OCR did not run".
    assert doc.pipeline_settings == {}


def test_pipeline_settings_survive_model_copy():
    """The parser attaches provenance with model_copy, so it must round-trip."""
    doc = ParsedDocument(document_id="d1", filename="a.pdf", parser_name="docling")
    carried = doc.model_copy(update={"pipeline_settings": {"do_ocr": False}})
    assert carried.pipeline_settings == {"do_ocr": False}
    assert doc.pipeline_settings == {}


def test_page_fields_optional_and_one_based_semantics():
    block = DocumentBlock(block_id="b1", content_type="heading", text="Hi", page_start=1)
    assert block.page_start == 1
    assert block.page_end is None
    assert block.bbox is None
    assert block.line_start is None


def test_format_citation():
    assert format_citation(filename="a.pdf", page=2, line_start=5) == "a.pdf p.2 l.5"
    assert format_citation(filename="a.pdf", page=2, line_start=5, line_end=7) == "a.pdf p.2 l.5-7"


def test_gold_phrase_on_page_stronger_than_anywhere():
    parsed = ParsedDocument(
        document_id="d1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=2,
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="heading",
                text="Risk Factors",
                page_start=1,
                line_start=1,
                line_end=1,
            )
        ],
    )
    gold = GoldSpec(
        must_find_text=["Risk Factors"],
        must_find_text_on_page=[{"text": "Risk Factors", "page": 2}],
    )
    checks = gold_checks(parsed, gold)
    assert checks["must_find_text_anywhere"][0]["found_anywhere"] is True
    assert checks["must_find_text_on_page"][0]["found_anywhere"] is True
    assert checks["must_find_text_on_page"][0]["found_on_expected_page"] is False
    assert checks["must_find_text_on_page"][0]["pass"] is False


def test_gold_phrase_on_page_line_and_citation():
    parsed = ParsedDocument(
        document_id="d1",
        filename="a.pdf",
        parser_name="docling",
        blocks=[
            DocumentBlock(
                block_id="b1",
                content_type="paragraph",
                text="Revenue grew",
                page_start=2,
                line_start=4,
                line_end=4,
            )
        ],
    )
    gold = GoldSpec(
        must_find_text_on_page_line=[
            {"text": "Revenue grew", "page": 2, "line": 4},
            {"text": "Revenue grew", "page": 2, "line": 9},
        ]
    )
    checks = gold_checks(parsed, gold)
    assert checks["must_find_text_on_page_line"][0]["pass"] is True
    assert checks["must_find_text_on_page_line"][0]["citation"] == "a.pdf p.2 l.4"
    assert checks["must_find_text_on_page_line"][1]["pass"] is False


def test_table_count_check_notes_cell_caveat():
    parsed = ParsedDocument(
        document_id="d1",
        filename="a.pdf",
        parser_name="docling",
        tables=[],
    )
    checks = gold_checks(parsed, GoldSpec(must_find_tables=1))
    assert checks["must_find_tables_count"]["pass"] is False
    assert "cell" in checks["must_find_tables_count"]["note"].lower()
    assert any("cell" in c.lower() for c in checks["caveats"])


def test_auto_metrics_counts():
    parsed = ParsedDocument(
        document_id="d1",
        filename="a.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(block_id="1", content_type="heading", text="A", page_start=1),
            DocumentBlock(block_id="2", content_type="paragraph", text="", page_start=None),
        ],
    )
    m = auto_metrics(parsed)
    assert m["blocks_count"] == 2
    assert m["headings_count"] == 1
    assert m["blocks_with_page_pct"] == 50.0
    assert m["empty_text_blocks"] == 1
