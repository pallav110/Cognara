"""
Tests for the hybrid RRF (Reciprocal Rank Fusion) search path in KBAdapter.

KBAdapter has two search methods that use hybrid dense+sparse+RRF search:
  - get_tables
  - get_query_patterns

Both try the hybrid path first; if _get_sparse_vector raises (e.g. fastembed
not installed), they fall back to dense-only. These tests:

  1. Verify _hybrid_search works correctly in isolation (unit tests)
  2. Verify the hybrid RRF code path is taken when sparse is available
  3. Verify RRF score ordering: records matching BOTH dense and sparse rank higher
     than records matching dense only
  4. Verify the fallback path is taken when sparse fails
  5. Verify RRF results are a superset of sparse-only results

mock_sparse (from conftest) patches _get_sparse_vector to bypass fastembed,
enabling the hybrid path without a real BM25 model.

Run:
    cd backend && python -m pytest nlsql/agent_core/tests/test_rrf_hybrid_search.py -v
"""
from __future__ import annotations

import math
from unittest.mock import patch

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FusionQuery,
    MatchValue,
    PointStruct,
    Prefetch,
    SparseIndexParams,
    SparseVector,
    SparseVectorParams,
    VectorParams,
    Fusion,
    Range,
)

from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name
from nlsql.agent_core.kb_adapter import KBAdapter, _hybrid_search
from nlsql.agent_core.tests.synthetic_kb import COMPANY_CODE, CONNECTION_ID, UNIT_VEC

WRONG_COMPANY = "WRONG_CO"
DENSE_DIM = 768
KB_COLLECTION = get_kb_collection_name(COMPANY_CODE, CONNECTION_ID)


# ===========================================================================
# Helper: build a tiny in-memory Qdrant with 2 records for RRF ordering tests
# ===========================================================================

ID_A = 1001  # integer IDs — required by qdrant_client in-memory mode
ID_B = 1002


def _build_two_record_kb(
    *,
    company_code: str = COMPANY_CODE,
    record_a_sparse: tuple[list[int], list[float]] = ([100], [1.0]),
    record_b_sparse: tuple[list[int], list[float]] = ([200], [1.0]),
) -> QdrantClient:
    """Two-record KB for precise RRF ordering assertions.

    record A (id=ID_A) — sparse token 100  (matches a query with sparse=[100])
    record B (id=ID_B) — sparse token 200  (does NOT match that query)
    Both share the same dense unit vector, so they tie in dense-only search.

    qdrant_client in-memory mode requires integer or UUID point IDs.
    """
    client = QdrantClient(":memory:")
    client.create_collection(
        collection_name=KB_COLLECTION,
        vectors_config={"dense": VectorParams(size=DENSE_DIM, distance=Distance.COSINE)},
        sparse_vectors_config={"sparse": SparseVectorParams(index=SparseIndexParams())},
    )
    client.upsert(
        collection_name=KB_COLLECTION,
        points=[
            PointStruct(
                id=ID_A,
                vector={
                    "dense": UNIT_VEC,
                    "sparse": SparseVector(
                        indices=record_a_sparse[0], values=record_a_sparse[1]
                    ),
                },
                payload={
                    "company_code": company_code,
                    "connection_id": CONNECTION_ID,
                    "type": "table",
                    "status": "accepted",
                    "confidence": 0.9,
                    "tables": ["orders"],
                    "columns": [],
                    "table": "orders",
                    "table_type": "fact",
                    "business_purpose": "Stores all customer orders",
                },
            ),
            PointStruct(
                id=ID_B,
                vector={
                    "dense": UNIT_VEC,
                    "sparse": SparseVector(
                        indices=record_b_sparse[0], values=record_b_sparse[1]
                    ),
                },
                payload={
                    "company_code": company_code,
                    "connection_id": CONNECTION_ID,
                    "type": "table",
                    "status": "accepted",
                    "confidence": 0.9,
                    "tables": ["customers"],
                    "columns": [],
                    "table": "customers",
                    "table_type": "dimension",
                    "business_purpose": "Customer profiles",
                },
            ),
        ],
    )
    return client


def _table_filter(company_code: str = COMPANY_CODE) -> Filter:
    return Filter(
        must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            FieldCondition(key="type", match=MatchValue(value="table")),
            FieldCondition(key="status", match=MatchValue(value="accepted")),
            FieldCondition(key="confidence", range=Range(gte=0.7)),
        ]
    )


# ===========================================================================
# 1. _hybrid_search unit tests (function called directly, no KBAdapter)
# ===========================================================================

def test_hybrid_search_returns_results_from_both_prefetches():
    """_hybrid_search with matching sparse and dense vectors returns all filter-matching records."""
    client = _build_two_record_kb()
    query_sparse = ([100], [1.0])  # matches record-a

    points = _hybrid_search(
        client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=query_sparse[0],
        sparse_values=query_sparse[1],
        qdrant_filter=_table_filter(),
        top_k=10,
    )

    assert len(points) == 2, "RRF should return both records (dense finds both)"
    ids = {p.id for p in points}
    assert ID_A in ids
    assert ID_B in ids


def test_hybrid_search_rrf_score_boosts_sparse_matching_record():
    """RRF ranks the record matching the sparse query higher than the dense-only record.

    Both records share the same dense vector (tied in dense-only search).
    record-a matches the sparse query token [100]; record-b does not.
    After RRF fusion, record-a must have a strictly higher score.
    """
    client = _build_two_record_kb()
    query_sparse_indices = [100]
    query_sparse_values = [1.0]

    points = _hybrid_search(
        client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=query_sparse_indices,
        sparse_values=query_sparse_values,
        qdrant_filter=_table_filter(),
        top_k=10,
    )

    by_id = {p.id: p.score for p in points}
    assert ID_A in by_id, f"record A (id={ID_A}, sparse match) must be in results"
    assert ID_B in by_id, f"record B (id={ID_B}, dense-only match) must be in results"

    score_a = by_id[ID_A]
    score_b = by_id[ID_B]
    assert score_a > score_b, (
        f"RRF should boost sparse-matching record A ({score_a:.6f}) "
        f"above dense-only record B ({score_b:.6f})"
    )


def test_hybrid_search_top1_is_sparse_match():
    """With RRF, the first result is the record matching the sparse query."""
    client = _build_two_record_kb()

    points = _hybrid_search(
        client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=[100],
        sparse_values=[1.0],
        qdrant_filter=_table_filter(),
        top_k=10,
    )

    assert len(points) > 0
    assert points[0].id == ID_A, (
        f"Top-1 should be record A (id={ID_A}, sparse match), got id={points[0].id}"
    )


def test_hybrid_search_top_k_limits_results():
    """_hybrid_search respects top_k even when more records exist."""
    client = _build_two_record_kb()

    points = _hybrid_search(
        client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=[100],
        sparse_values=[1.0],
        qdrant_filter=_table_filter(),
        top_k=1,
    )

    assert len(points) == 1, f"top_k=1 should return exactly 1 result, got {len(points)}"


def test_hybrid_search_company_filter_respected():
    """_hybrid_search filter is applied — wrong company returns nothing."""
    client = _build_two_record_kb(company_code=COMPANY_CODE)

    points = _hybrid_search(
        client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=[100],
        sparse_values=[1.0],
        qdrant_filter=_table_filter(company_code=WRONG_COMPANY),
        top_k=10,
    )

    assert points == [], "Filter by wrong company_code should return no results"


def test_hybrid_search_each_point_has_payload():
    """Every ScoredPoint returned by _hybrid_search has a non-None payload."""
    client = _build_two_record_kb()

    points = _hybrid_search(
        client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=[100],
        sparse_values=[1.0],
        qdrant_filter=_table_filter(),
        top_k=10,
    )

    for p in points:
        assert p.payload is not None, f"Point id={p.id} has no payload"
        assert p.payload.get("table"), f"Point id={p.id} missing 'table' in payload"


# ===========================================================================
# 2. KBAdapter hybrid path tests (get_tables / get_business_rules)
# ===========================================================================

@pytest.mark.asyncio
async def test_get_tables_calls_hybrid_search_when_sparse_available(
    mock_qdrant, mock_gemini, mock_sparse
):
    """When _get_sparse_vector succeeds, get_tables must call _hybrid_search (not fallback)."""
    with patch(
        "nlsql.agent_core.kb_adapter._hybrid_search", wraps=_hybrid_search
    ) as spy:
        results = await KBAdapter().get_tables("show orders", COMPANY_CODE, CONNECTION_ID)

    spy.assert_called_once()
    assert len(results) > 0, "Hybrid RRF path should return table records"


@pytest.mark.asyncio
async def test_get_tables_rrf_returns_table_typed_results(
    mock_qdrant, mock_gemini, mock_sparse
):
    """Results from the RRF path are correctly mapped to KBTableResult TypedDicts."""
    results = await KBAdapter().get_tables("orders customers", COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0
    for r in results:
        assert r["table"]
        assert r["table_type"] in {"fact", "dimension", "unknown"}
        assert isinstance(r["confidence"], float)
        assert isinstance(r["business_purpose"], str)


@pytest.mark.asyncio
async def test_get_tables_rrf_returns_all_four_tables(
    mock_qdrant, mock_gemini, mock_sparse
):
    """Hybrid RRF search (same dense + sparse vectors for all records) returns all 4 tables."""
    results = await KBAdapter().get_tables("orders", COMPANY_CODE, CONNECTION_ID, top_k=10)

    table_names = {r["table"] for r in results}
    assert "orders" in table_names
    assert "customers" in table_names
    assert "products" in table_names
    assert "order_items" in table_names


@pytest.mark.asyncio
async def test_get_business_rules_calls_hybrid_search_when_sparse_available(
    mock_qdrant, mock_gemini, mock_sparse
):
    """When _get_sparse_vector succeeds, get_business_rules must call _hybrid_search."""
    with patch(
        "nlsql.agent_core.kb_adapter._hybrid_search", wraps=_hybrid_search
    ) as spy:
        results = await KBAdapter().get_business_rules(
            "exclude cancelled orders", COMPANY_CODE, CONNECTION_ID
        )

    spy.assert_called_once()
    assert len(results) > 0


@pytest.mark.asyncio
async def test_get_business_rules_rrf_returns_descriptions(
    mock_qdrant, mock_gemini, mock_sparse
):
    """Business rules returned via the RRF path include verbatim descriptions."""
    results = await KBAdapter().get_business_rules("customer order", COMPANY_CODE, CONNECTION_ID)

    for r in results:
        assert r["description"].strip()


# ===========================================================================
# 3. RRF ordering via KBAdapter on the two-record KB
# ===========================================================================

@pytest.mark.asyncio
async def test_get_tables_rrf_ranks_sparse_match_first():
    """End-to-end: get_tables with RRF ranks the sparse-matching table first.

    Uses a 2-record KB where both records have identical dense vectors (tied
    in dense-only) but different sparse tokens. The query sparse matches only
    'orders'. After RRF, 'orders' must appear first.
    """
    two_record_client = _build_two_record_kb()

    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=two_record_client), \
         patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings", return_value=[UNIT_VEC]), \
         patch("nlsql.agent_core.kb_adapter._get_sparse_vector", return_value=([100], [1.0])):

        results = await KBAdapter().get_tables("orders", COMPANY_CODE, CONNECTION_ID, top_k=10)

    assert len(results) == 2, "Both records should be returned"
    assert results[0]["table"] == "orders", (
        f"orders (sparse match) should rank first, got: {results[0]['table']}"
    )
    assert results[1]["table"] == "customers"


@pytest.mark.asyncio
async def test_rrf_score_difference_is_significant():
    """The RRF score gap between the sparse-matching and dense-only records
    is large enough to guarantee stable ranking (not a float rounding artefact)."""
    two_record_client = _build_two_record_kb()

    # Call _hybrid_search directly for score inspection
    points = _hybrid_search(
        two_record_client,
        KB_COLLECTION,
        dense_vector=UNIT_VEC,
        sparse_indices=[100],
        sparse_values=[1.0],
        qdrant_filter=_table_filter(),
        top_k=10,
    )

    by_id = {p.id: p.score for p in points}
    gap = by_id[ID_A] - by_id[ID_B]

    # RRF gap for a 2-record list: record A appears in both prefetches → gap ≥ 1/(k+1)
    # Qdrant typically uses k ~ 1-20, so gap > 0.04 is a safe lower bound.
    assert gap > 0.04, (
        f"RRF score gap too small: A={by_id[ID_A]:.6f}, B={by_id[ID_B]:.6f}, gap={gap:.6f}"
    )


# ===========================================================================
# 4. Fallback path tests (no mock_sparse — sparse fails → dense-only)
# ===========================================================================

@pytest.mark.asyncio
async def test_get_tables_falls_back_to_dense_when_sparse_fails(
    mock_qdrant, mock_gemini
):
    """When _get_sparse_vector raises (no fastembed), get_tables falls back to
    dense-only and still returns results (not an empty list or exception)."""
    # No mock_sparse fixture → _get_sparse_vector raises ImportError for fastembed
    results = await KBAdapter().get_tables("show orders", COMPANY_CODE, CONNECTION_ID)

    # Dense-only fallback must still retrieve records
    assert len(results) > 0, (
        "Dense-only fallback should return table records even without fastembed"
    )
    for r in results:
        assert r["table"]


@pytest.mark.asyncio
async def test_get_business_rules_falls_back_to_dense_when_sparse_fails(
    mock_qdrant, mock_gemini
):
    """When _get_sparse_vector raises, get_business_rules uses dense-only fallback."""
    results = await KBAdapter().get_business_rules("revenue tax", COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0
    for r in results:
        assert r["description"]


@pytest.mark.asyncio
async def test_fallback_does_not_call_hybrid_search(mock_qdrant, mock_gemini):
    """When _get_sparse_vector raises, _hybrid_search must NOT be called."""
    with patch(
        "nlsql.agent_core.kb_adapter._get_sparse_vector",
        side_effect=ImportError("fastembed unavailable"),
    ), patch(
        "nlsql.agent_core.kb_adapter._hybrid_search", wraps=_hybrid_search
    ) as spy:
        await KBAdapter().get_tables("orders", COMPANY_CODE, CONNECTION_ID)

    spy.assert_not_called()


# ===========================================================================
# 5. RRF vs dense-only consistency check
# ===========================================================================

@pytest.mark.asyncio
async def test_rrf_returns_superset_of_sparse_only_results(mock_qdrant, mock_gemini):
    """Dense-only and RRF paths on the same KB both return the same set of table names.

    Since all records share the same dense vector and the sparse query tokens
    are present in all stored records (indices 1, 5, 10), both paths should
    return identical record sets (just potentially different ordering).
    """
    # Collect table names from dense-only (no mock_sparse → fallback path)
    dense_only_results = await KBAdapter().get_tables("orders", COMPANY_CODE, CONNECTION_ID, top_k=10)
    dense_only_names = {r["table"] for r in dense_only_results}

    # Collect table names from RRF path (with mock_sparse)
    with patch(
        "nlsql.agent_core.kb_adapter._get_sparse_vector",
        return_value=([1, 5, 10], [0.8, 0.5, 0.3]),
    ):
        rrf_results = await KBAdapter().get_tables("orders", COMPANY_CODE, CONNECTION_ID, top_k=10)
    rrf_names = {r["table"] for r in rrf_results}

    # RRF result set must be a superset of (or equal to) dense-only
    assert dense_only_names.issubset(rrf_names), (
        f"Dense-only tables {dense_only_names - rrf_names} are missing from RRF results"
    )
