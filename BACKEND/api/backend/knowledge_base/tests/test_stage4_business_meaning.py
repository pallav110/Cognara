import json
from unittest.mock import AsyncMock

import pytest

from models import KBKnowledgeEntity
from knowledge_base.governance.business_meaning_service import (
    BusinessMeaningProposal,
    BusinessMeaningProposalBatch,
    apply_business_meaning,
    build_technical_description,
    generate_ai_proposals,
    _deterministic_prefill_proposal,
    _proposal_context,
)
from knowledge_base.governance.description_authority import resolve_description


def _entity(*, source_description=None):
    source_evidence = None
    if source_description:
        source_evidence = {
            "evidence_id": "src_comment_orders",
            "text": source_description,
            "verified_at": "2026-08-28T00:00:00+00:00",
        }
    return KBKnowledgeEntity(
        company_code="ACME",
        connection_id=7,
        run_id="run_stage4",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        source_description=source_description,
        approval_status="pending_review",
        version=1,
        evidence_json=json.dumps({
            "technical_understanding": {
                "catalog_table": {"name": "orders"},
                "source_comment_evidence": source_evidence,
                "entity_identity_proposal": {"key_columns": ["order_id"]},
            }
        }),
    )


def test_technical_description_reads_stage2_canonical_candidate_grain():
    entity = _entity()
    entity.evidence_json = json.dumps({
        "technical_understanding": {
            "catalog_table": {"name": "orders"},
            "entity_identity_proposal": {"candidate_grain": ["order_id"]},
        }
    })

    assert build_technical_description(entity) == (
        "Technical table orders; candidate grain key: order_id."
    )


def test_authority_order_is_exact_and_publication_can_disable_proposals():
    resolved = resolve_description(
        approved_semantic_definition="Approved semantic",
        approved_glossary="Approved glossary",
        approved_business_rule="Approved rule",
        approved_business_description="Approved business",
        verified_source_description="Verified source",
        ai_proposed_description="AI proposal",
        physical_name="orders",
        llm_hypothesis="Hypothesis",
    )
    assert resolved.text == "Approved semantic"
    assert resolved.source == "approved_semantic_definition"

    publish_safe = resolve_description(
        ai_proposed_description="AI proposal",
        physical_name="orders",
        allow_proposals=False,
    )
    assert publish_safe.text == "orders"
    assert publish_safe.source == "physical_name"


def test_verified_source_beats_post_gate_ai_and_never_auto_approves():
    entity = _entity(source_description="One row per issued order")
    proposal = BusinessMeaningProposal(
        record_key=entity.record_key,
        proposed_description="A customer purchase transaction",
        confidence=0.82,
        evidence_ids=["src_comment_orders"],
    )
    apply_business_meaning(entity, proposal)

    assert entity.technical_description == "Technical table orders; candidate grain key: order_id."
    assert entity.source_description == "One row per issued order"
    assert entity.ai_proposed_description == "A customer purchase transaction"
    assert entity.business_description == "One row per issued order"
    assert entity.description_source == "verified_source"
    assert entity.approved_description is None
    assert json.loads(entity.evidence_ids_json) == ["src_comment_orders"]


class _StructuredLLM:
    async def ainvoke(self, _prompt):
        return BusinessMeaningProposalBatch(proposals=[
            BusinessMeaningProposal(
                record_key="entity:table:orders",
                proposed_description="A customer purchase transaction",
                confidence=0.75,
                evidence_ids=["src_comment_orders", "invented"],
            )
        ])


class _FakeLLM:
    def with_structured_output(self, *_args, **_kwargs):
        return _StructuredLLM()


@pytest.mark.asyncio
async def test_ai_proposer_accepts_only_known_evidence_ids():
    entity = _entity()
    claim = type("Claim", (), {
        "claim_id": "src_comment_orders",
        "claim_type": "glossary_definition",
        "claim_text": "One row per issued order",
    })()
    result = await generate_ai_proposals(
        [entity], relationships=[], claims=[claim], llm=_FakeLLM()
    )
    assert result[entity.record_key].evidence_ids == ["src_comment_orders"]


def test_business_meaning_context_includes_only_bounded_non_sensitive_profile_facts():
    entity = _entity()
    entity.profile_json = json.dumps({
        "column": "orders.status",
        "distinct_count": 4,
        "categorical_values": ["draft", "paid", "cancelled"],
        "sample_values": ["customer@example.com"],
    })

    context = _proposal_context(entity)

    assert context["safe_profile"]["distinct_count"] == 4
    assert context["safe_profile"]["categorical_values"] == ["draft", "paid", "cancelled"]
    assert "sample_values" not in context["safe_profile"]


def test_deterministic_prefill_uses_phase1_semantic_label():
    entity = _entity()
    entity.record_key = "entity:column:orders.status"
    entity.entity_type = "column"
    entity.column_name = "status"
    entity.evidence_json = json.dumps({
        "semantic_attributes": {"semanticlabel": "Order status"},
        "technical_understanding": {
            "catalog_column": {
                "name": "status",
                "data_type": "varchar(32)",
                "nullable": True,
            }
        },
    })

    proposal = _deterministic_prefill_proposal(entity)

    assert proposal is not None
    assert proposal.is_hypothesis is True
    assert "Order status" in proposal.proposed_description
    assert "orders.status" in proposal.proposed_description


@pytest.mark.asyncio
async def test_generate_ai_proposals_skips_llm_for_semantic_label_prefill():
    entity = _entity()
    entity.record_key = "entity:column:orders.status"
    entity.entity_type = "column"
    entity.column_name = "status"
    entity.evidence_json = json.dumps({
        "semantic_attributes": {"semanticlabel": "Order status"},
        "technical_understanding": {
            "catalog_column": {
                "name": "status",
                "data_type": "varchar(32)",
            }
        },
    })
    llm = AsyncMock()

    result = await generate_ai_proposals([entity], relationships=[], claims=[], llm=llm)

    assert entity.record_key in result
    llm.with_structured_output.assert_not_called()


@pytest.mark.asyncio
async def test_generate_ai_proposals_runs_batches_in_parallel():
    calls = {"count": 0}

    class _StructuredLLM:
        async def ainvoke(self, _prompt):
            calls["count"] += 1
            return BusinessMeaningProposalBatch(proposals=[])

    class _FakeLLM:
        def with_structured_output(self, *_args, **_kwargs):
            return _StructuredLLM()

    entities = []
    for idx in range(3):
        entity = _entity()
        entity.record_key = f"entity:table:orders_{idx}"
        entity.table_name = f"orders_{idx}"
        entities.append(entity)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "knowledge_base.governance.business_meaning_service._BATCH_SIZE",
            1,
        )
        monkeypatch.setattr(
            "knowledge_base.governance.business_meaning_service.KB_STAGE4_BATCH_CONCURRENCY",
            3,
        )
        await generate_ai_proposals(entities, relationships=[], claims=[], llm=_FakeLLM())

    assert calls["count"] == 3
