"""Stored-geometry resolution for exact passage highlighting (Parts D/F).

These tests pin the contract the PDF viewer relies on:
  - a chunk's block ids resolve to real stored bboxes, grouped by page;
  - page numbers are 1-based for display and 0-based for the PDF array;
  - a block with no bbox is reported with `bbox: None`, never approximated;
  - a document whose artifacts are missing yields no passages at all.

No Docling install and no database are required: the artifact files are
written into a temporary directory and `DOC_INTEL_DATA_DIR` points at it.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from document_intelligence import geometry
from document_intelligence.models import DocumentBlock, ParsedDocument


@pytest.fixture(autouse=True)
def _fresh_cache():
    geometry.clear_geometry_cache()
    yield
    geometry.clear_geometry_cache()


def _parsed() -> ParsedDocument:
    return ParsedDocument(
        document_id="job-1",
        filename="DeepLearning.pdf",
        parser_name="docling",
        pages_count=777,
        pipeline_settings={"do_ocr": False, "table_mode": "fast"},
        blocks=[
            DocumentBlock(
                block_id="text-1",
                content_type="heading",
                text="7.1 Introduction",
                page_start=247,
                line_start=1,
                line_end=1,
                bbox={"l": 10.0, "t": 400.0, "r": 300.0, "b": 380.0, "coord_origin": "BOTTOMLEFT"},
            ),
            DocumentBlock(
                block_id="text-2",
                content_type="paragraph",
                text="Most datasets have some number of mistakes.",
                page_start=247,
                line_start=2,
                line_end=2,
                bbox={"l": 10.0, "t": 379.0, "r": 395.0, "b": 139.0, "coord_origin": "BOTTOMLEFT"},
            ),
            DocumentBlock(
                block_id="text-3",
                content_type="paragraph",
                text="Continued on the next page with no stored box.",
                page_start=248,
                line_start=1,
                line_end=2,
                bbox=None,
            ),
        ],
    )


@pytest.fixture()
def artifacts(tmp_path: Path, monkeypatch):
    """Mirror the on-disk ingest layout: DATA_DIR/<company>/<job>/a1/index/..."""
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    root = tmp_path / "acme" / "job-1" / "a1"
    index = root / "index"
    index.mkdir(parents=True)
    geometry.build_geometry_sidecar(_parsed(), index / "geometry.json")
    return tmp_path


def test_sidecar_records_geometry_and_provenance(artifacts: Path):
    payload = json.loads(
        (artifacts / "acme" / "job-1" / "a1" / "index" / "geometry.json").read_text()
    )
    assert payload["version"] == 1
    assert payload["document_id"] == "job-1"
    assert payload["pages_count"] == 777
    # OCR provenance travels with the geometry so the answer path can report it.
    assert payload["pipeline_settings"] == {"do_ocr": False, "table_mode": "fast"}
    assert payload["blocks"]["text-2"]["bbox"]["coord_origin"] == "BOTTOMLEFT"


def test_passages_group_by_page_with_both_index_conventions(artifacts: Path):
    passages = geometry.resolve_passages("acme", "job-1", 1, block_ids=["text-1", "text-2"])

    assert len(passages) == 1
    page = passages[0]
    assert page["page_number"] == 247          # 1-based, what the reader sees
    assert page["page_index"] == 246           # 0-based, the PDF array position
    assert page["page_label"] == "p.247"
    assert [b["block_id"] for b in page["blocks"]] == ["text-1", "text-2"]
    # Union of the two boxes: leftmost l, topmost t, rightmost r, bottommost b.
    assert page["bbox"]["l"] == 10.0
    assert page["bbox"]["t"] == 400.0
    assert page["bbox"]["r"] == 395.0
    assert page["bbox"]["b"] == 139.0


def test_block_without_bbox_is_reported_without_inventing_one(artifacts: Path):
    passages = geometry.resolve_passages("acme", "job-1", 1, block_ids=["text-3"])

    assert len(passages) == 1
    block = passages[0]["blocks"][0]
    assert block["block_id"] == "text-3"
    assert block["bbox"] is None           # the viewer must fall back to text matching
    assert passages[0]["bbox"] is None     # no boxes to union -> no union box


def test_unknown_block_ids_yield_no_passages(artifacts: Path):
    assert geometry.resolve_passages("acme", "job-1", 1, block_ids=["missing"]) == []


def test_missing_artifacts_yield_no_passages(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    # Nothing was ingested for this job; the answer must not fabricate geometry.
    assert geometry.resolve_passages("acme", "no-such-job", 1, block_ids=["text-1"]) == []


def test_page_zero_blocks_are_not_placed_on_page_one(artifacts: Path):
    """A block with no page belongs in the unplaced group, not at page 1."""
    parsed = _parsed()
    parsed = parsed.model_copy(
        update={
            "blocks": [
                DocumentBlock(
                    block_id="text-x",
                    content_type="paragraph",
                    text="no page recorded",
                    page_start=None,
                    bbox={"l": 1.0, "t": 10.0, "r": 90.0, "b": 2.0, "coord_origin": "BOTTOMLEFT"},
                )
            ]
        }
    )
    import document_intelligence.ingest as ingest

    geometry.build_geometry_sidecar(
        parsed,
        ingest.resolve_contained("acme", "job-1", "a1", "index", "geometry.json"),
    )
    passages = geometry.resolve_passages("acme", "job-1", 1, block_ids=["text-x"])

    assert len(passages) == 1
    assert passages[0]["page_number"] is None
    assert passages[0]["page_index"] is None
    assert passages[0]["page_label"] == ""


def test_attach_geometry_skips_hits_it_cannot_resolve():
    class _Chunk:
        document_id = "job-1"
        block_ids = ["text-1"]

    class _Job:
        id = "job-1"
        company_code = "acme"
        attempt = 1

    hits = [
        {"chunk_id": "job-1:known"},
        {"chunk_id": "job-1:unknown"},
        "not-a-dict",
    ]
    lookup = {"job-1:known": _Chunk()}

    out = geometry.attach_geometry(hits, lookup.__getitem__, {"job-1": _Job()})

    # The resolvable hit gains ids; the unresolvable ones are returned untouched
    # rather than given empty or guessed geometry.
    assert out[0]["block_ids"] == ["text-1"]
    assert "passages" in out[0]
    assert out[1] == {"chunk_id": "job-1:unknown"}
    assert out[2] == "not-a-dict"
