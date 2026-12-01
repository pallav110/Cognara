"""Tests for the company_info Qdrant store (Phase 1).

Fully offline: in-memory Qdrant client + mocked Gemini embeddings.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest

from onboard_company.constants import DocType
from onboard_company.storage import company_info_store as store

COMPANY = "test_co_phase1"


def _fake_embeddings(texts, task_type="RETRIEVAL_DOCUMENT"):
    return [[0.1] * 768 for _ in texts]


@dataclass
class _FakeRecord:
    id: str
    payload: Dict[str, Any]


class _FakeQueryResponse:
    def __init__(self, points: List[_FakeRecord]):
        self.points = points


class FakeQdrantClient:
    """Minimal in-memory Qdrant stand-in for company_info_store tests."""

    def __init__(self):
        self._collections: Dict[str, List[_FakeRecord]] = {}

    def collection_exists(self, name: str) -> bool:
        return name in self._collections

    def create_collection(self, collection_name: str, **kwargs) -> None:
        self._collections.setdefault(collection_name, [])

    def upsert(self, collection_name: str, points) -> None:
        coll = self._collections.setdefault(collection_name, [])
        by_id = {r.id: r for r in coll}
        for point in points:
            pid = point.id
            by_id[str(pid)] = _FakeRecord(id=str(pid), payload=dict(point.payload or {}))
        self._collections[collection_name] = list(by_id.values())

    def _match_filter(self, records: List[_FakeRecord], flt) -> List[_FakeRecord]:
        if not flt or not getattr(flt, "must", None):
            return list(records)
        out = list(records)
        for cond in flt.must:
            key = cond.key
            val = cond.match.value
            out = [r for r in out if (r.payload or {}).get(key) == val]
        return out

    def scroll(
        self,
        collection_name: str,
        scroll_filter=None,
        limit: int = 256,
        offset=None,
        **kwargs,
    ) -> Tuple[List[_FakeRecord], Optional[Any]]:
        records = self._collections.get(collection_name, [])
        filtered = self._match_filter(records, scroll_filter)
        start = int(offset) if offset is not None else 0
        batch = filtered[start : start + limit]
        next_offset = start + limit if start + limit < len(filtered) else None
        return batch, next_offset

    def query_points(
        self,
        collection_name: str,
        query=None,
        query_filter=None,
        limit: int = 5,
        **kwargs,
    ) -> _FakeQueryResponse:
        records = self._collections.get(collection_name, [])
        filtered = self._match_filter(records, query_filter)
        return _FakeQueryResponse(filtered[:limit])

    def delete(self, collection_name: str, points_selector=None, **kwargs) -> None:
        if collection_name not in self._collections:
            return
        if points_selector is None:
            return
        to_remove = self._match_filter(self._collections[collection_name], points_selector)
        remove_ids = {r.id for r in to_remove}
        self._collections[collection_name] = [
            r for r in self._collections[collection_name] if r.id not in remove_ids
        ]

    def delete_collection(self, collection_name: str) -> None:
        self._collections.pop(collection_name, None)


@pytest.fixture()
def fake_qdrant():
    client = FakeQdrantClient()
    with patch.object(store, "get_qdrant_client", return_value=client):
        yield client


@pytest.fixture(autouse=True)
def _mock_embeddings():
    with patch.object(store, "get_gemini_embeddings", side_effect=_fake_embeddings):
        yield


@pytest.fixture(autouse=True)
def _cleanup(fake_qdrant):
    yield
    store.delete_company_info(COMPANY)


def test_upsert_and_retrieve_each_doc_type(fake_qdrant):
    records = [
        {
            "doc_type": DocType.COMPANY_PROFILE.value,
            "source": "https://example.com",
            "text": "Example Corp sells cloud inventory software to mid-size retailers.",
        },
        {
            "doc_type": DocType.COMPANY_FACT.value,
            "source": "SOP_Overview.pdf",
            "text": "The maximum approval limit for Tier 1 Support agents is $5,000.",
        },
        {
            "doc_type": DocType.GLOSSARY_TERM.value,
            "source": "data_dictionary.xlsx",
            "term": "MRR",
            "definition": "Monthly Recurring Revenue.",
            "mentioned_table_hint": "subscriptions",
            "mentioned_column_hints": ["subscription_amount", "status"],
            "aliases": ["monthly recurring revenue"],
            "schema_linked": False,
            "related_table": None,
            "related_columns": None,
        },
    ]

    store.upsert_records(COMPANY, records)

    profile = store.get_single_by_doc_type(COMPANY, DocType.COMPANY_PROFILE.value)
    assert profile is not None
    assert "Example Corp" in profile["text"]

    facts = store.search_by_doc_type(COMPANY, "approval limit", DocType.COMPANY_FACT.value, limit=5)
    assert len(facts) == 1
    assert "5,000" in facts[0]["text"]

    glossary = store.search_by_doc_type(COMPANY, "MRR", DocType.GLOSSARY_TERM.value, limit=5)
    assert len(glossary) == 1
    assert glossary[0]["term"] == "MRR"

    profile_hits = store.search_by_doc_type(COMPANY, "approval limit", DocType.COMPANY_PROFILE.value, limit=5)
    assert len(profile_hits) == 1
    assert profile_hits[0]["text"] == profile["text"]


def test_profile_upsert_replaces_not_duplicates(fake_qdrant):
    store.upsert_records(
        COMPANY,
        [{"doc_type": DocType.COMPANY_PROFILE.value, "source": "a", "text": "First profile."}],
    )
    store.upsert_records(
        COMPANY,
        [{"doc_type": DocType.COMPANY_PROFILE.value, "source": "b", "text": "Second profile."}],
    )

    sources = store.list_sources(COMPANY)
    profile_count = sum(s["doc_count"] for s in sources if s["source"] == "b")
    assert profile_count == 1
    profile = store.get_single_by_doc_type(COMPANY, DocType.COMPANY_PROFILE.value)
    assert profile["text"] == "Second profile."


def test_glossary_upsert_merges_by_term(fake_qdrant):
    store.upsert_records(
        COMPANY,
        [
            {
                "doc_type": DocType.GLOSSARY_TERM.value,
                "source": "doc1",
                "term": "ARR",
                "definition": "Annual Recurring Revenue (draft).",
            }
        ],
    )
    store.upsert_records(
        COMPANY,
        [
            {
                "doc_type": DocType.GLOSSARY_TERM.value,
                "source": "doc2",
                "term": "ARR",
                "definition": "Annual Recurring Revenue — precise definition.",
            }
        ],
    )

    hits = store.search_by_doc_type(COMPANY, "ARR", DocType.GLOSSARY_TERM.value, limit=10)
    assert len(hits) == 1
    assert "precise" in hits[0]["definition"]


def test_facts_accumulate_across_runs(fake_qdrant):
    store.upsert_records(
        COMPANY,
        [{"doc_type": DocType.COMPANY_FACT.value, "source": "doc1", "text": "Fact one."}],
    )
    store.upsert_records(
        COMPANY,
        [{"doc_type": DocType.COMPANY_FACT.value, "source": "doc2", "text": "Fact two."}],
    )

    hits = store.search_by_doc_type(COMPANY, "fact", DocType.COMPANY_FACT.value, limit=10)
    assert len(hits) == 2


def test_delete_by_source_removes_only_that_source(fake_qdrant):
    store.upsert_records(
        COMPANY,
        [
            {"doc_type": DocType.COMPANY_FACT.value, "source": "keep.pdf", "text": "Keep this fact."},
            {"doc_type": DocType.COMPANY_FACT.value, "source": "drop.pdf", "text": "Drop this fact."},
        ],
    )

    store.delete_by_source(COMPANY, "drop.pdf")

    hits = store.search_by_doc_type(COMPANY, "fact", DocType.COMPANY_FACT.value, limit=10)
    assert len(hits) == 1
    assert hits[0]["source"] == "keep.pdf"


def test_delete_company_info_purges_collection(fake_qdrant):
    store.upsert_records(
        COMPANY,
        [{"doc_type": DocType.COMPANY_FACT.value, "source": "x", "text": "Some fact."}],
    )
    store.delete_company_info(COMPANY)

    assert store.search_by_doc_type(COMPANY, "fact", DocType.COMPANY_FACT.value, limit=10) == []
    assert store.list_sources(COMPANY) == []


def test_get_all_facts(fake_qdrant):
    store.upsert_records(
        COMPANY,
        [
            {"doc_type": DocType.COMPANY_FACT.value, "source": "x", "text": "Fact one."},
            {"doc_type": DocType.COMPANY_FACT.value, "source": "y", "text": "Fact two."},
            {"doc_type": DocType.COMPANY_PROFILE.value, "source": "z", "text": "Profile text."},
        ],
    )
    facts = store.get_all_facts(COMPANY)
    assert len(facts) == 2
    assert "Fact one." in facts
    assert "Fact two." in facts
    assert "Profile text." not in facts
