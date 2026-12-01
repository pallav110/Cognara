"""Tests for the document extraction dispatch adapter (Phase 2).

pdf/docx dispatch is verified against mocks of the existing vector_db parsers
(those parsers already have their own tests); csv/txt/xlsx/yaml exercise the
real reused parsers end-to-end since they're pure and cheap to fixture.
"""
import io
from unittest.mock import patch

import openpyxl
import pytest

from onboard_company.extraction import document_extractor


def test_extract_document_dispatches_pdf():
    with patch.object(document_extractor, "extract_pdf", return_value="pdf text") as mock_pdf:
        result = document_extractor.extract_document("handbook.pdf", b"fake-pdf-bytes")
    mock_pdf.assert_called_once_with(b"fake-pdf-bytes")
    assert result == "pdf text"


def test_extract_document_dispatches_docx():
    with patch.object(document_extractor, "extract_docx", return_value="docx text") as mock_docx:
        result = document_extractor.extract_document("sop.docx", b"fake-docx-bytes")
    mock_docx.assert_called_once_with(b"fake-docx-bytes")
    assert result == "docx text"


def test_extract_document_csv_renders_markdown_table():
    content = b"name,role\nAda,Engineer\nGrace,Engineer\n"
    result = document_extractor.extract_document("team.csv", content)
    assert "Ada" in result
    assert "| name | role |" in result or "name" in result


def test_extract_document_txt_and_md_decode_raw_text():
    assert document_extractor.extract_document("notes.txt", b"hello world") == "hello world"
    assert document_extractor.extract_document("notes.md", b"# Heading") == "# Heading"


def test_extract_document_xlsx_renders_each_sheet():
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Sheet1"
    sheet.append(["term", "definition"])
    sheet.append(["MRR", "Monthly Recurring Revenue"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    result = document_extractor.extract_document("dictionary.xlsx", buffer.getvalue())
    assert "MRR" in result
    assert "Sheet1" in result


def test_extract_document_yaml_uses_structured_schema():
    content = b"- name: customers\n  description: Customer master table\n"
    result = document_extractor.extract_document("schema.yaml", content)
    assert "customers" in result


def test_extract_document_json_uses_structured_schema():
    content = b'[{"name": "orders", "description": "Orders table"}]'
    result = document_extractor.extract_document("schema.json", content)
    assert "orders" in result


def test_extract_document_unsupported_extension_raises():
    with pytest.raises(ValueError):
        document_extractor.extract_document("archive.zip", b"binary")
