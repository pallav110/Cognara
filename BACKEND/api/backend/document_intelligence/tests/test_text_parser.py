"""Tests for reading config files as text.

Docling has no backend for plain JSON, YAML or SQL. Those formats are
text, so they are read as text -- which means a user's config file can
be cited and answered from, like any other document.
"""
from __future__ import annotations

import json
from pathlib import Path

from document_intelligence.text_parser import (
    PLAIN_TEXT_EXTENSIONS,
    is_plain_text_format,
    parse_plain_text,
)


def test_the_config_formats_are_recognised():
    for ext in (".json", ".jsonl", ".yaml", ".yml", ".sql", ".xml", ".toml"):
        assert is_plain_text_format(f"config{ext}"), ext
    # The document formats go to Docling.
    for ext in (".pdf", ".docx", ".xlsx", ".pptx", ".md", ".csv", ".html"):
        assert not is_plain_text_format(f"doc{ext}"), ext


def test_a_json_config_becomes_citable_blocks(tmp_path: Path):
    path = tmp_path / "aurora.json"
    path.write_text(
        json.dumps(
            {
                "platform": "Aurora",
                "gateway": {"name": "Zephyr", "rate_limit_per_minute": 750},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    doc = parse_plain_text(path, document_id="t")
    assert doc.parser_name == "plain_text"
    assert doc.blocks
    assert not doc.errors
    # Every block carries a line range, so a citation can point at one.
    for block in doc.blocks:
        assert block.page_start == 1
        assert block.line_start is not None
        assert block.line_end is not None
        assert block.line_start <= block.line_end


def test_the_key_line_is_a_heading(tmp_path: Path):
    """The key is what a reader navigates by, so it starts a block."""
    path = tmp_path / "config.json"
    path.write_text('{\n  "rate_limit": 750,\n  "owner": "Priya"\n}\n', encoding="utf-8")
    doc = parse_plain_text(path, document_id="t")
    headings = [b for b in doc.blocks if b.content_type == "heading"]
    assert headings
    assert any("rate_limit" in h.text for h in headings)


def test_the_fact_in_the_config_is_present_in_the_text(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text('{"rate_limit_per_minute": 750}', encoding="utf-8")
    doc = parse_plain_text(path, document_id="t")
    joined = "\n".join(b.text for b in doc.blocks)
    assert "750" in joined


def test_a_yaml_file_is_read(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text("gateway:\n  rate_limit: 750\n  owner: Priya\n", encoding="utf-8")
    doc = parse_plain_text(path, document_id="t")
    joined = "\n".join(b.text for b in doc.blocks)
    assert "750" in joined
    assert "Priya" in joined


def test_a_sql_file_is_read(tmp_path: Path):
    path = tmp_path / "query.sql"
    path.write_text(
        "-- daily revenue\nSELECT sum(amount)\nFROM orders\nWHERE day = '2026-06-01';\n",
        encoding="utf-8",
    )
    doc = parse_plain_text(path, document_id="t")
    joined = "\n".join(b.text for b in doc.blocks)
    assert "sum(amount)" in joined


def test_an_empty_file_produces_no_crash(tmp_path: Path):
    path = tmp_path / "empty.json"
    path.write_text("", encoding="utf-8")
    doc = parse_plain_text(path, document_id="t")
    assert doc.errors == []


def test_a_missing_file_is_reported_not_raised(tmp_path: Path):
    doc = parse_plain_text(tmp_path / "nope.json", document_id="t")
    assert doc.errors
    assert doc.blocks == []


def test_the_extension_list_is_not_empty():
    assert PLAIN_TEXT_EXTENSIONS
