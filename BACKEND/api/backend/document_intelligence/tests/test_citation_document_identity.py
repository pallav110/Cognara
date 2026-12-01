"""Regression tests: a citation must identify the document it came from.

A connection can hold several documents. The chat's own `connection_id`
does not identify which document a passage came from, so every citation in
a multi-document answer used to resolve to the chat's connection -- and
clicking one opened the wrong document (or nothing).

The identity was lost in two places:

1. `DocumentConnectionAnswerHit` (schemas.py) declared no `job_id` or
   `connection_id`, and pydantic v2 silently drops undeclared keys.

2. `_public_hit` (query_service.py) copied neither field onto the hit.

Both are now carried through, so the client can resolve the passage to the
right document.
"""
from __future__ import annotations

from schemas import DocumentConnectionAnswerHit, DocumentConnectionAnswerResponse


def test_hit_model_keeps_job_id():
    hit = DocumentConnectionAnswerHit.model_validate(
        {"job_id": "job-1", "filename": "spec.pdf", "chunk_id": "job-1::c1"}
    )
    assert hit.job_id == "job-1"
    assert hit.filename == "spec.pdf"


def test_hit_model_keeps_connection_id():
    hit = DocumentConnectionAnswerHit.model_validate(
        {"job_id": "job-1", "connection_id": 42, "citation": "spec.pdf p.1"}
    )
    assert hit.connection_id == 42


def test_response_model_preserves_document_identity():
    payload = {
        "connection_id": 7,
        "query": "q",
        "answer": "a",
        "hits": [
            {"job_id": "job-a", "connection_id": 11, "citation": "a.pdf p.1"},
            {"job_id": "job-b", "connection_id": 12, "citation": "b.pdf p.1"},
        ],
    }
    response = DocumentConnectionAnswerResponse(**payload)
    assert [h.job_id for h in response.hits] == ["job-a", "job-b"]
    assert [h.connection_id for h in response.hits] == [11, 12]


def test_public_hit_carries_document_identity():
    from document_intelligence.query_service import _public_hit

    out = _public_hit(
        {
            "chunk_id": "job-1::c1",
            "citation": "spec.pdf p.1",
            "job_id": "job-1",
            "filename": "spec.pdf",
            "connection_id": 42,
        }
    )
    assert out["job_id"] == "job-1"
    assert out["filename"] == "spec.pdf"
    assert out["connection_id"] == 42


def test_enrich_public_hits_adds_the_job_connection():
    from document_intelligence.multi_query import enrich_public_hits

    class _Job:
        id = "job-9"
        filename = "policy.pdf"
        connection_id = 33

    out = enrich_public_hits(
        [{"chunk_id": "job-9::chunk-0", "citation": "policy.pdf p.2"}],
        jobs_by_id={"job-9": _Job()},
    )
    assert out[0]["job_id"] == "job-9"
    assert out[0]["filename"] == "policy.pdf"
    assert out[0]["connection_id"] == 33


def test_stamp_document_identity_sets_fields():
    from document_intelligence.query_service import _stamp_document_identity

    class _Job:
        id = "job-3"
        filename = "manual.pdf"
        connection_id = 5

    hits = [{"citation": "manual.pdf p.1"}]
    _stamp_document_identity(hits, _Job())
    assert hits[0]["job_id"] == "job-3"
    assert hits[0]["filename"] == "manual.pdf"
    assert hits[0]["connection_id"] == 5


def test_stamp_document_identity_does_not_overwrite_an_existing_connection():
    from document_intelligence.query_service import _stamp_document_identity

    class _Job:
        id = "job-3"
        filename = "manual.pdf"
        connection_id = 5

    hits = [{"citation": "manual.pdf p.1", "connection_id": 99}]
    _stamp_document_identity(hits, _Job())
    assert hits[0]["connection_id"] == 99
