"""
Tests for Agent 3 — Relationship Engine.
Covers 3A (FK extraction), 3B (heuristics), 3C (LLM, mocked), 3D (pre-validator), 3F (join clarification emitter).
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

from knowledge_base.agents.agent3_relationships import (
    agent3a_fk_mapper,
    agent3b_heuristic_relation_generator,
    agent3c_relation_inference,
    agent3d_relation_prevalidator,
    agent3f_join_clarification_queue_emitter,
    agent3_relationships,
    _make_pair_id,
)

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

CUSTOMERS_TABLE = {
    "table_name": "customers",
    "schema": "",
    "full_name": "customers",
    "primary_key": ["customer_id"],
    "foreign_keys": [],
    "has_timestamp": True,
    "has_status_column": False,
    "table_type": "dimensional",
    "columns": [
        {"name": "customer_id", "type": "int", "nullable": False, "primary_key": True},
        {"name": "name", "type": "varchar(200)", "nullable": False, "primary_key": False},
        {"name": "id", "type": "int", "nullable": False, "primary_key": False},
    ],
}

ORDERS_TABLE = {
    "table_name": "orders",
    "schema": "",
    "full_name": "orders",
    "primary_key": ["order_id"],
    "foreign_keys": [
        {"column": "customer_id", "ref_table": "customers", "ref_column": "customer_id"}
    ],
    "has_timestamp": True,
    "has_status_column": True,
    "table_type": "transactional",
    "columns": [
        {"name": "order_id", "type": "int", "nullable": False, "primary_key": True},
        {"name": "customer_id", "type": "int", "nullable": False, "primary_key": False},
        {"name": "total_amount", "type": "decimal(10,2)", "nullable": True, "primary_key": False},
        {"name": "order_date", "type": "date", "nullable": False, "primary_key": False},
    ],
}

PRODUCTS_TABLE = {
    "table_name": "products",
    "schema": "",
    "full_name": "products",
    "primary_key": ["product_id"],
    "foreign_keys": [],
    "has_timestamp": False,
    "has_status_column": False,
    "table_type": "dimensional",
    "columns": [
        {"name": "product_id", "type": "int", "nullable": False, "primary_key": True},
        {"name": "id", "type": "int", "nullable": False, "primary_key": False},
        {"name": "name", "type": "varchar(255)", "nullable": False, "primary_key": False},
    ],
}

COLUMNS = [
    {"column_id": "customers.customer_id", "table": "customers", "column": "customer_id", "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "customers.name", "table": "customers", "column": "name", "datatype": "varchar(200)", "nullable": False, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": False},
    {"column_id": "customers.id", "table": "customers", "column": "id", "datatype": "int", "nullable": False, "is_primary": False, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.order_id", "table": "orders", "column": "order_id", "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.customer_id", "table": "orders", "column": "customer_id", "datatype": "int", "nullable": False, "is_primary": False, "is_foreign": True, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.total_amount", "table": "orders", "column": "total_amount", "datatype": "decimal(10,2)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": True, "is_temporal": False},
    {"column_id": "orders.order_date", "table": "orders", "column": "order_date", "datatype": "date", "nullable": False, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": True},
    {"column_id": "products.product_id", "table": "products", "column": "product_id", "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "products.id", "table": "products", "column": "id", "datatype": "int", "nullable": False, "is_primary": False, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "products.name", "table": "products", "column": "name", "datatype": "varchar(255)", "nullable": False, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": False},
]

ALL_TABLES = [CUSTOMERS_TABLE, ORDERS_TABLE, PRODUCTS_TABLE]

BASE_STATE = {
    "tables": ALL_TABLES,
    "columns": COLUMNS,
}


# ---------------------------------------------------------------------------
# Agent 3A tests
# ---------------------------------------------------------------------------

class TestAgent3AFK:

    def test_fk_extracted(self):
        state = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS})
        assert len(state["relationships"]) == 1
        r = state["relationships"][0]
        assert r["left_table"] == "orders"
        assert r["left_column"] == "customer_id"
        assert r["right_table"] == "customers"
        assert r["right_column"] == "customer_id"

    def test_fk_origin_and_edge_type(self):
        state = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS})
        r = state["relationships"][0]
        assert r["origin"] == "ddl"
        assert r["edge_type"] == "FK"
        assert r["confidence"] >= 0.95

    def test_fk_join_sql(self):
        state = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS})
        r = state["relationships"][0]
        assert r["join_sql"] == "orders.customer_id = customers.customer_id"

    def test_fk_column_pair_id(self):
        state = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS})
        r = state["relationships"][0]
        assert r["column_pair_id"] == _make_pair_id("orders", "customer_id", "customers", "customer_id")

    def test_no_fk_tables_produces_empty(self):
        state = agent3a_fk_mapper({"tables": [CUSTOMERS_TABLE, PRODUCTS_TABLE], "columns": COLUMNS})
        assert state["relationships"] == []

    def test_invalid_fk_entry_skipped(self):
        bad_table = {**ORDERS_TABLE, "foreign_keys": [{"bad_key": "x"}]}
        state = agent3a_fk_mapper({"tables": [bad_table], "columns": COLUMNS})
        assert state["relationships"] == []

    def test_flagged_for_review_false_on_fk(self):
        state = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS})
        assert state["relationships"][0]["flagged_for_review"] is False


# ---------------------------------------------------------------------------
# Agent 3B tests
# ---------------------------------------------------------------------------

class TestAgent3BHeuristic:

    def _run(self, tables=None, columns=None, relationships=None):
        return agent3b_heuristic_relation_generator({
            "tables": tables or ALL_TABLES,
            "columns": columns or COLUMNS,
            "relationships": relationships or [],
        })

    def test_heuristic_finds_product_fk_pattern1(self):
        extra_col = {
            "column_id": "orders.product_fk",
            "table": "orders",
            "column": "product_fk",
            "datatype": "int",
            "nullable": True,
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": True,
            "is_metric": False,
            "is_temporal": False,
        }
        state = self._run(columns=COLUMNS + [extra_col])
        pair_ids = {c["column_pair_id"] for c in state["relationship_candidates"]}
        expected = _make_pair_id("orders", "product_fk", "products", "product_id")
        assert expected in pair_ids
        cands = [c for c in state["relationship_candidates"] if c["column_pair_id"] == expected]
        assert cands[0].get("join_pattern") == "direct_key"

    def test_heuristic_skips_existing_fk(self):
        s_fk = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS})
        state = agent3b_heuristic_relation_generator(s_fk)
        pair_ids = {c["column_pair_id"] for c in state["relationship_candidates"]}
        fk_pair = _make_pair_id("orders", "customer_id", "customers", "customer_id")
        assert fk_pair not in pair_ids

    def test_heuristic_candidate_fields(self):
        extra_col = {
            "column_id": "orders.product_fk",
            "table": "orders",
            "column": "product_fk",
            "datatype": "int",
            "nullable": True,
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": True,
            "is_metric": False,
            "is_temporal": False,
        }
        state = self._run(columns=COLUMNS + [extra_col])
        expected = _make_pair_id("orders", "product_fk", "products", "product_id")
        cands = [c for c in state["relationship_candidates"] if c["column_pair_id"] == expected]
        assert len(cands) == 1
        c = cands[0]
        assert c["origin"] == "heuristic"
        assert c["edge_type"] == "INFERRED"
        assert c["confidence"] >= 0.88
        assert c["flagged_for_review"] is False
        assert c["join_pattern"] == "direct_key"

    def test_no_self_join(self):
        state = self._run()
        for c in state["relationship_candidates"]:
            assert c["left_table"] != c["right_table"]

    def test_incompatible_types_skipped(self):
        bad_col = {
            "column_id": "orders.product_fk",
            "table": "orders",
            "column": "product_fk",
            "datatype": "varchar(50)",
            "nullable": True,
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": False,
            "is_metric": False,
            "is_temporal": False,
        }
        state = self._run(columns=COLUMNS + [bad_col])
        pair_ids = {c["column_pair_id"] for c in state["relationship_candidates"]}
        expected = _make_pair_id("orders", "product_fk", "products", "product_id")
        assert expected not in pair_ids


# ---------------------------------------------------------------------------
# Agent 3C tests (mocked LLM)
# ---------------------------------------------------------------------------

class MockLLM:
    def __init__(self, content: str):
        self.content = content

    async def ainvoke(self, *args, **kwargs):
        res = MagicMock()
        res.content = self.content
        return res

    def with_structured_output(self, schema, **kwargs):
        mock_structured = MagicMock()
        try:
            data = json.loads(self.content)
            if hasattr(schema, "model_validate"):
                res_obj = schema.model_validate({"items": data, "relationships": data})
            else:
                res_obj = schema(items=data)
            mock_structured.ainvoke = AsyncMock(return_value=res_obj)
        except Exception as e:
            mock_structured.ainvoke = AsyncMock(side_effect=e)
        return mock_structured

    def __or__(self, other):
        return self

    def __ror__(self, other):
        return self


def _make_mock_llm(content: str):
    return MockLLM(content)


async def _run_3c(state, mock_llm):
    state_copy = dict(state)
    state_copy["llm"] = mock_llm
    return await agent3c_relation_inference(state_copy)


class TestAgent3CLLM:

    def _base_state(self):
        s = agent3a_fk_mapper(dict(BASE_STATE))
        return agent3b_heuristic_relation_generator(s)

    @pytest.mark.asyncio
    async def test_llm_inference_disabled_by_default(self):
        bs = self._base_state()
        state = await _run_3c(bs, _make_mock_llm("[]"))
        assert not [c for c in state["relationship_candidates"] if c.get("origin") == "llmparser"]

    @pytest.mark.asyncio
    async def test_llm_adds_semantic_candidate(self, monkeypatch):
        monkeypatch.setattr(
            "knowledge_base.agents.agent3_relationships.KB_AGENT3_LLM_JOIN_INFERENCE",
            True,
        )
        inferred = json.dumps([{
            "left_table": "orders",
            "left_column": "order_date",
            "right_table": "products",
            "right_column": "id",
            "confidence": 0.7,
            "reason": "test inference",
            "edge_type": "SEMANTIC",
        }])
        bs = self._base_state()
        state = await _run_3c(bs, _make_mock_llm(inferred))
        semantic = [c for c in state["relationship_candidates"] if c["origin"] == "llmparser"]
        assert len(semantic) >= 1

    @pytest.mark.asyncio
    async def test_llm_confidence_capped_at_085(self, monkeypatch):
        monkeypatch.setattr(
            "knowledge_base.agents.agent3_relationships.KB_AGENT3_LLM_JOIN_INFERENCE",
            True,
        )
        inferred = json.dumps([{
            "left_table": "orders",
            "left_column": "order_date",
            "right_table": "products",
            "right_column": "id",
            "confidence": 0.99,
            "reason": "test",
            "edge_type": "SEMANTIC",
        }])
        bs = self._base_state()
        state = await _run_3c(bs, _make_mock_llm(inferred))
        semantic = [c for c in state["relationship_candidates"] if c["origin"] == "llmparser"]
        for s in semantic:
            assert s["confidence"] <= 0.85

    @pytest.mark.asyncio
    async def test_llm_hallucinated_table_rejected(self, monkeypatch):
        monkeypatch.setattr(
            "knowledge_base.agents.agent3_relationships.KB_AGENT3_LLM_JOIN_INFERENCE",
            True,
        )
        inferred = json.dumps([{
            "left_table": "ghost_table",
            "left_column": "id",
            "right_table": "orders",
            "right_column": "order_id",
            "confidence": 0.8,
            "reason": "hallucination",
            "edge_type": "SEMANTIC",
        }])
        bs = self._base_state()
        state = await _run_3c(bs, _make_mock_llm(inferred))
        ghost = [c for c in state["relationship_candidates"] if c.get("left_table") == "ghost_table"]
        assert ghost == []

    @pytest.mark.asyncio
    async def test_llm_duplicate_skipped(self, monkeypatch):
        monkeypatch.setattr(
            "knowledge_base.agents.agent3_relationships.KB_AGENT3_LLM_JOIN_INFERENCE",
            True,
        )
        existing_pair = _make_pair_id("orders", "customer_id", "customers", "customer_id")
        inferred = json.dumps([{
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
            "confidence": 0.8,
            "reason": "duplicate",
            "edge_type": "SEMANTIC",
        }])
        bs = self._base_state()
        state = await _run_3c(bs, _make_mock_llm(inferred))
        dupes = [c for c in state["relationship_candidates"]
                 if c.get("column_pair_id") == existing_pair and c.get("origin") == "llmparser"]
        assert dupes == []

    @pytest.mark.asyncio
    async def test_llm_failure_leaves_state_intact(self, monkeypatch):
        monkeypatch.setattr(
            "knowledge_base.agents.agent3_relationships.KB_AGENT3_LLM_JOIN_INFERENCE",
            True,
        )
        mock_llm = MagicMock()
        mock_llm.with_structured_output.return_value.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        state = self._base_state()
        before_count = len(state.get("relationship_candidates", []))
        result = await _run_3c(state, mock_llm)
        assert len(result.get("relationship_candidates", [])) == before_count

    @pytest.mark.asyncio
    async def test_flagged_for_review_true_on_llm(self, monkeypatch):
        monkeypatch.setattr(
            "knowledge_base.agents.agent3_relationships.KB_AGENT3_LLM_JOIN_INFERENCE",
            True,
        )
        inferred = json.dumps([{
            "left_table": "orders",
            "left_column": "order_date",
            "right_table": "products",
            "right_column": "id",
            "confidence": 0.7,
            "reason": "test",
            "edge_type": "SEMANTIC",
        }])
        bs = self._base_state()
        state = await _run_3c(bs, _make_mock_llm(inferred))
        semantic = [c for c in state["relationship_candidates"] if c["origin"] == "llmparser"]
        for s in semantic:
            assert s["flagged_for_review"] is True


# ---------------------------------------------------------------------------
# Agent 3D tests
# ---------------------------------------------------------------------------

class TestAgent3DPrevalidator:

    def _full_state(self):
        s = agent3a_fk_mapper(dict(BASE_STATE))
        s = agent3b_heuristic_relation_generator(s)
        return s

    @pytest.mark.asyncio
    async def test_fk_gets_weight_1(self):
        fs = self._full_state()
        state = await agent3d_relation_prevalidator(fs)
        fk_rels = [r for r in state["relationships_all"] if r["edge_type"] == "FK"]
        for r in fk_rels:
            assert r["weight"] == 1

    @pytest.mark.asyncio
    async def test_inferred_gets_weight_2(self):
        extra_col = {
            "column_id": "orders.product_fk",
            "table": "orders",
            "column": "product_fk",
            "datatype": "int",
            "nullable": True,
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": True,
            "is_metric": False,
            "is_temporal": False,
        }
        s = agent3a_fk_mapper({"tables": ALL_TABLES, "columns": COLUMNS + [extra_col]})
        s = agent3b_heuristic_relation_generator(s)
        state = await agent3d_relation_prevalidator(s)
        inferred = [r for r in state["relationships_all"] if r["edge_type"] == "INFERRED"]
        for r in inferred:
            assert r["weight"] == 2

    @pytest.mark.asyncio
    async def test_invalid_table_reference_dropped(self):
        bad_rel = {
            "left_table": "nonexistent",
            "left_column": "id",
            "right_table": "orders",
            "right_column": "order_id",
            "join_sql": "nonexistent.id = orders.order_id",
            "join_type": "INNER",
            "origin": "ddl",
            "edge_type": "FK",
            "confidence": 0.95,
            "column_pair_id": _make_pair_id("nonexistent", "id", "orders", "order_id"),
            "flagged_for_review": False,
        }
        s = {"tables": ALL_TABLES, "columns": COLUMNS, "relationships": [bad_rel], "relationship_candidates": []}
        state = await agent3d_relation_prevalidator(s)
        assert all(r["left_table"] != "nonexistent" for r in state["relationships_all"])

    @pytest.mark.asyncio
    async def test_no_duplicates_in_output(self):
        fs = self._full_state()
        state = await agent3d_relation_prevalidator(fs)
        pair_ids = [r["column_pair_id"] for r in state["relationships_all"]]
        assert len(pair_ids) == len(set(pair_ids))

    @pytest.mark.asyncio
    async def test_fk_priority_over_candidate(self):
        fk_pair = _make_pair_id("orders", "customer_id", "customers", "customer_id")
        duplicate_candidate = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
            "join_sql": "orders.customer_id = customers.customer_id",
            "join_type": "INNER",
            "origin": "heuristic",
            "edge_type": "INFERRED",
            "confidence": 0.6,
            "column_pair_id": fk_pair,
            "flagged_for_review": True,
        }
        fk_rel = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
            "join_sql": "orders.customer_id = customers.customer_id",
            "join_type": "INNER",
            "origin": "ddl",
            "edge_type": "FK",
            "confidence": 0.95,
            "column_pair_id": fk_pair,
            "flagged_for_review": False,
        }
        s = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationships": [fk_rel],
            "relationship_candidates": [duplicate_candidate],
        }
        state = await agent3d_relation_prevalidator(s)
        matches = [r for r in state["relationships_all"] if r["column_pair_id"] == fk_pair]
        assert len(matches) == 1
        assert matches[0]["edge_type"] == "FK"

    @pytest.mark.asyncio
    async def test_validated_flag_set(self):
        fs = self._full_state()
        state = await agent3d_relation_prevalidator(fs)
        for r in state["relationships_all"]:
            assert "validated" in r
            assert r["validated"] is True


# ---------------------------------------------------------------------------
# Full orchestrator test
# ---------------------------------------------------------------------------

class TestAgent3Orchestrator:

    @pytest.mark.asyncio
    async def test_full_pipeline_produces_relationships_all(self):
        mock_llm = _make_mock_llm("[]")
        state_in = dict(BASE_STATE)
        state_in["llm"] = mock_llm
        state = await agent3_relationships(state_in)
        assert "relationships_all" in state or "relationships" in state

    @pytest.mark.asyncio
    async def test_fk_in_final_output(self):
        mock_llm = _make_mock_llm("[]")
        state_in = dict(BASE_STATE)
        state_in["llm"] = mock_llm
        state = await agent3_relationships(state_in)
        all_rels = state.get("relationships_all") or state.get("relationships") or []
        fk_rels = [r for r in all_rels if r.get("edge_type") == "FK" or r.get("origin") == "ddl"]
        assert len(fk_rels) >= 1


# ---------------------------------------------------------------------------
# Agent 3F tests (Gate 1 Join Clarification Queue Emitter)
# ---------------------------------------------------------------------------

class TestAgent3FJoinClarificationEmitter:

    @pytest.mark.asyncio
    async def test_empty_candidates_produces_empty_queue(self):
        state = {"tables": ALL_TABLES, "columns": COLUMNS, "relationship_candidates": []}
        result = await agent3f_join_clarification_queue_emitter(state)
        assert result.get("join_clarification_queue") == []

    @pytest.mark.asyncio
    async def test_ddl_fk_joins_skipped(self):
        fk_rel = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
            "origin": "ddl",
            "column_pair_id": _make_pair_id("orders", "customer_id", "customers", "customer_id"),
        }
        cand = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
            "origin": "heuristic",
            "confidence": 0.40,
            "column_pair_id": _make_pair_id("orders", "customer_id", "customers", "customer_id"),
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationships": [fk_rel],
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        assert result.get("join_clarification_queue") == []

    @pytest.mark.asyncio
    async def test_confidence_gray_zone_queues_low_confidence(self):
        cand = {
            "left_table": "orders",
            "left_column": "product_id",
            "right_table": "products",
            "right_column": "product_id",
            "edge_type": "INFERRED",
            "confidence": 0.60,  # MIN_CONFIDENCE['INFERRED'] is 0.70, gray zone [0.50, 0.70)
            "origin": "heuristic",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 1
        assert queue[0].question_kind == "low_confidence"

    @pytest.mark.asyncio
    async def test_type_mismatch_not_queued_for_gate1(self):
        """Type-incompatible joins are structural fails (3D/validator), not Gate 1 choices."""
        mismatched_col = {
            "column_id": "orders.str_product_id",
            "table": "orders",
            "column": "str_product_id",
            "datatype": "varchar(50)",
            "nullable": True,
        }
        cand = {
            "left_table": "orders",
            "left_column": "str_product_id",
            "right_table": "products",
            "right_column": "product_id",
            "edge_type": "INFERRED",
            "confidence": 0.75,
            "origin": "heuristic",
            "join_pattern": "direct_key",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS + [mismatched_col],
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        assert result.get("join_clarification_queue", []) == []

    @pytest.mark.asyncio
    async def test_multiple_targets_queues_multi_target(self):
        cand1 = {
            "left_table": "orders",
            "left_column": "item_id",
            "right_table": "products",
            "right_column": "product_id",
            "confidence": 0.65,
            "origin": "heuristic",
        }
        cand2 = {
            "left_table": "orders",
            "left_column": "item_id",
            "right_table": "customers",
            "right_column": "id",
            "confidence": 0.60,
            "origin": "llmparser",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand1, cand2],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 1
        assert queue[0].question_kind == "multi_target"

    @pytest.mark.asyncio
    async def test_3b_3c_disagreement_queues_disagreement(self):
        cand_3b = {
            "left_table": "orders",
            "left_column": "user_ref",
            "right_table": "customers",
            "right_column": "customer_id",
            "confidence": 0.65,
            "origin": "heuristic",
        }
        cand_3c = {
            "left_table": "orders",
            "left_column": "user_ref",
            "right_table": "customers",
            "right_column": "id",
            "confidence": 0.60,
            "origin": "llmparser",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand_3b, cand_3c],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 1
        assert queue[0].question_kind == "disagreement"

    @pytest.mark.asyncio
    async def test_orphan_involvement_queues_orphan(self):
        cand = {
            "left_table": "orders",
            "left_column": "ghost_id",
            "right_table": "orphan_table",
            "right_column": "id",
            "confidence": 0.60,
            "origin": "heuristic",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "coverage_report": {"orphan_tables": ["orphan_table"]},
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 1
        assert queue[0].question_kind == "orphan"

    @pytest.mark.asyncio
    async def test_user_confirmed_joins_skipped_via_async_db(self):
        cand = {
            "left_table": "orders",
            "left_column": "product_id",
            "right_table": "products",
            "right_column": "product_id",
            "edge_type": "INFERRED",
            "confidence": 0.60,
            "origin": "heuristic",
        }
        mock_rel = MagicMock()
        mock_rel.left_table = "orders"
        mock_rel.left_column = "product_id"
        mock_rel.right_table = "products"
        mock_rel.right_column = "product_id"

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_rel]
        mock_res = MagicMock()
        mock_res.scalars.return_value = mock_scalars

        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_res

        state = {
            "company_code": "TESTCO",
            "connection_id": 1,
            "db": mock_db,
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert queue == []

    @pytest.mark.asyncio
    async def test_confidence_floor_drops_low_confidence_candidates(self):
        cand = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "id",
            "confidence": 0.40,  # Below JOIN_CONFIDENCE_FLOOR (0.50)
            "origin": "heuristic",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 0

    @pytest.mark.asyncio
    async def test_multi_target_score_margin_suppresses_question(self):
        cand1 = {
            "left_table": "orders",
            "left_column": "item_id",
            "right_table": "products",
            "right_column": "product_id",
            "confidence": 0.85,
            "origin": "heuristic",
        }
        cand2 = {
            "left_table": "orders",
            "left_column": "item_id",
            "right_table": "customers",
            "right_column": "id",
            "confidence": 0.55,  # Margin is 0.30 >= 0.20 threshold
            "origin": "llmparser",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand1, cand2],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        # Since cand1 dominates (margin >= 0.20) and cand2 is pruned, multi_target is not triggered
        assert len(queue) == 0

    @pytest.mark.asyncio
    async def test_multi_target_within_margin_emits_question(self):
        cand1 = {
            "left_table": "orders",
            "left_column": "item_id",
            "right_table": "products",
            "right_column": "product_id",
            "confidence": 0.65,
            "origin": "heuristic",
        }
        cand2 = {
            "left_table": "orders",
            "left_column": "item_id",
            "right_table": "customers",
            "right_column": "id",
            "confidence": 0.60,  # Margin is 0.05 < 0.20 threshold
            "origin": "llmparser",
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationship_candidates": [cand1, cand2],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 1
        assert queue[0].question_kind == "multi_target"

    @pytest.mark.asyncio
    async def test_ddl_fk_on_left_column_skips_inferred_candidates(self):
        fk_rel = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "customer_id",
            "origin": "ddl",
            "column_pair_id": _make_pair_id("orders", "customer_id", "customers", "customer_id"),
        }
        cand = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "users",
            "right_column": "user_id",
            "origin": "heuristic",
            "confidence": 0.65,
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS,
            "relationships": [fk_rel],
            "relationship_candidates": [cand],
        }
        result = await agent3f_join_clarification_queue_emitter(state)
        queue = result.get("join_clarification_queue", [])
        assert len(queue) == 0

    @pytest.mark.asyncio
    async def test_agent3d_and_3f_gray_zone_alignment(self):
        cand = {
            "left_table": "orders",
            "left_column": "product_fk",
            "right_table": "products",
            "right_column": "product_id",
            "edge_type": "INFERRED",
            "confidence": 0.60,  # Below Agent 3D min_conf (0.70), inside gray zone [0.50, 0.70)
            "origin": "heuristic",
            "join_pattern": "direct_key",
            "column_pair_id": _make_pair_id("orders", "product_fk", "products", "product_id"),
        }
        extra_col = {
            "column_id": "orders.product_fk",
            "table": "orders",
            "column": "product_fk",
            "datatype": "int",
            "nullable": True,
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": True,
            "is_metric": False,
            "is_temporal": False,
        }
        state = {
            "tables": ALL_TABLES,
            "columns": COLUMNS + [extra_col],
            "relationships": [],
            "relationship_candidates": [cand],
        }
        # Run Agent 3D prevalidator
        state = await agent3d_relation_prevalidator(state)
        # Agent 3D drops candidate from relationships_all due to low confidence (0.60 < 0.70)
        assert len(state.get("relationships_all", [])) == 0
        # Agent 3D preserves candidate in relationship_candidates_raw
        assert len(state.get("relationship_candidates_raw", [])) == 1
        assert state["relationship_candidates_raw"][0]["confidence"] == 0.60

        # Run Agent 3F emitter
        state = await agent3f_join_clarification_queue_emitter(state)
        queue = state.get("join_clarification_queue", [])
        # Agent 3F reads relationship_candidates_raw and queues gray zone candidate for HITL review
        assert len(queue) == 1
        assert queue[0].question_kind == "low_confidence"
        assert queue[0].left_table == "orders"
        assert queue[0].candidate_targets[0].confidence == 0.60



# ---------------------------------------------------------------------------
# Schema-Derived Resolver & Hardened Type Safety tests
# ---------------------------------------------------------------------------

class TestSchemaDerivedResolver:

    def test_group_type_fk_uses_stem_alias_table(self):
        subgroup_types_table = {
            "table_name": "subgroup_types",
            "primary_key": ["group_type_id"],
            "pk_source": "ddl",
            "columns": [
                {"name": "group_type_id", "type": "int", "primary_key": True},
                {"name": "name", "type": "varchar(100)"},
            ],
        }
        contacts_table = {
            "table_name": "contacts",
            "primary_key": ["contact_id"],
            "pk_source": "ddl",
            "columns": [
                {"name": "contact_id", "type": "int", "primary_key": True},
                {"name": "group_type_fk", "type": "int"},
            ],
        }
        test_cols = [
            {"column_id": "subgroup_types.group_type_id", "table": "subgroup_types", "column": "group_type_id", "datatype": "int", "is_primary": True},
            {"column_id": "contacts.contact_id", "table": "contacts", "column": "contact_id", "datatype": "int", "is_primary": True},
            {"column_id": "contacts.group_type_fk", "table": "contacts", "column": "group_type_fk", "datatype": "int"},
        ]
        state = agent3b_heuristic_relation_generator({
            "tables": [subgroup_types_table, contacts_table],
            "columns": test_cols,
            "relationships": [],
        })
        cands = state["relationship_candidates"]
        gt_cands = [c for c in cands if c["left_table"] == "contacts" and c["left_column"] == "group_type_fk"]
        assert len(gt_cands) == 1
        assert gt_cands[0]["right_table"] == "subgroup_types"
        assert gt_cands[0]["right_column"] == "group_type_id"
        assert gt_cands[0]["join_pattern"] == "direct_key"

    def test_signed_unsigned_int_family_compatible_for_fks(self):
        from knowledge_base.agents.agent3_relationships import _types_compatible
        assert _types_compatible("int unsigned", "int") is True
        assert _types_compatible("int unsigned", "int unsigned") is True

    def test_bigint_int_mismatch_skipped(self):
        from knowledge_base.agents.agent3_relationships import _types_compatible
        assert _types_compatible("int", "bigint") is False
        assert _types_compatible("bigint", "bigint") is True

    def test_tinyint1_boolean_flag_excluded_from_heuristics(self):
        groups_table = {
            "table_name": "groups",
            "primary_key": ["group_id"],
            "columns": [{"name": "group_id", "type": "int", "primary_key": True}],
        }
        contacts_table = {
            "table_name": "contacts",
            "primary_key": ["contact_id"],
            "columns": [
                {"name": "contact_id", "type": "int", "primary_key": True},
                {"name": "group_access", "type": "tinyint(1)"},
            ],
        }
        test_cols = [
            {"column_id": "groups.group_id", "table": "groups", "column": "group_id", "datatype": "int", "is_primary": True},
            {"column_id": "contacts.contact_id", "table": "contacts", "column": "contact_id", "datatype": "int", "is_primary": True},
            {"column_id": "contacts.group_access", "table": "contacts", "column": "group_access", "datatype": "tinyint(1)"},
        ]
        state = agent3b_heuristic_relation_generator({
            "tables": [groups_table, contacts_table],
            "columns": test_cols,
            "relationships": [],
        })
        cands = [c for c in state["relationship_candidates"] if c["left_column"] == "group_access"]
        assert cands == []


class TestAgent3dBatchEnrichment:
    def test_should_skip_llm_for_high_confidence_fk(self):
        from knowledge_base.agents.agent3_relationships import (
            _should_skip_llm_enrichment,
            _template_embedding_explanation,
        )

        fk_rel = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "id",
            "edge_type": "FK",
            "confidence": 0.98,
            "origin": "ddl",
        }
        inferred_rel = {
            "left_table": "orders",
            "left_column": "status_id",
            "right_table": "statuses",
            "right_column": "id",
            "edge_type": "INFERRED",
            "confidence": 0.7,
        }

        assert _should_skip_llm_enrichment(fk_rel) is True
        assert _should_skip_llm_enrichment(inferred_rel) is False
        assert "orders-customers link" in _template_embedding_explanation(fk_rel)

    @pytest.mark.asyncio
    async def test_enrich_all_embedding_texts_uses_template_and_parallel_llm(self):
        from knowledge_base.agents.agent3_relationships import _enrich_all_embedding_texts_with_llm

        relationships = []
        for idx in range(3):
            relationships.append({
                "left_table": f"t{idx}",
                "left_column": "id",
                "right_table": f"r{idx}",
                "right_column": "id",
                "edge_type": "INFERRED",
                "confidence": 0.7,
            })
        relationships.append({
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "id",
            "edge_type": "FK",
            "confidence": 0.98,
            "origin": "ddl",
        })

        async def fake_chunk(chunk, rel_descriptions, structured_llm, chunk_index, total_chunks, index_to_pair_id):
            return {index_to_pair_id[1]: f"llm-{chunk_index}"}

        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=MagicMock()), \
             patch(
                 "knowledge_base.agents.agent3_relationships._enrich_chunk_with_llm",
                 side_effect=fake_chunk,
             ), \
             patch(
                 "knowledge_base.agents.agent3_relationships._3D_CHUNK_SIZE",
                 1,
             ), \
             patch(
                 "knowledge_base.agents.agent3_relationships.KB_AGENT3D_CHUNK_CONCURRENCY",
                 3,
                 create=True,
             ):
            with patch("config.settings.KB_AGENT3D_CHUNK_CONCURRENCY", 3):
                explanations = await _enrich_all_embedding_texts_with_llm(relationships, [])

        assert len(explanations) == 4
        fk_pair = "orders.customer_id__customers.id"
        assert "orders-customers link" in explanations[fk_pair]
        assert explanations["t0.id__r0.id"] == "llm-1"


def test_normalise_direction_rewrites_reason_after_swap():
    from knowledge_base.agents.agent3_relationships import _normalise_direction

    rel = {
        "left_table": "order_reviews",
        "left_column": "order_id",
        "right_table": "order_items",
        "right_column": "order_id",
        "reason": "schema_derived_key_match: 'order_id' maps to 'order_items.order_id' (overlap=1, exact=1)",
        "join_sql": "order_reviews.order_id = order_items.order_id",
    }
    out = _normalise_direction(rel)
    assert out["left_table"] == "order_items"
    assert out["right_table"] == "order_reviews"
    assert out["join_sql"] == "order_items.order_id = order_reviews.order_id"
    assert "maps to 'order_reviews.order_id'" in out["reason"]
    assert "maps to 'order_items.order_id'" not in out["reason"]
