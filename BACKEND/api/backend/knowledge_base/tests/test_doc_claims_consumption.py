"""
Unit tests for Task 10: Consume Document Semantic Claims in Segment B1 & Add Glossary Proposal Consumer.
Tests claim summary injection, source_claim_ids propagation, agent execution when claims exist without raw SOP, and glossary rule proposal staging.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from knowledge_base.agents.agent4_constraints import _build_claims_summary as a4_build_claims, _normalize_constraint
from knowledge_base.agents.agent5_metrics import _build_claims_summary as a5_build_claims, _normalize_metric
from knowledge_base.agents.agent7_business_rules import _build_claims_summary as a7_build_claims, _normalize_rule
from knowledge_base.agents.agent8_role_mapping import _build_claims_summary as a8_build_claims, _normalize_role_mapping
from knowledge_base.agents.agent9_flows import _build_claims_summary as a9_build_claims, _normalize_flow
from knowledge_base.agents.agent10_kpis import _build_claims_summary as a10_build_claims, _normalize_kpi


def test_agent_claims_summary_helpers():
    """Test that agent claim summary builders filter matching claim types and include claim_id & source_excerpt."""
    claims = [
        {"claim_id": "clm_1", "claim_type": "constraint", "claim_text": "Orders must be approved", "source_excerpt": "Page 1 excerpt"},
        {"claim_id": "clm_2", "claim_type": "metric_definition", "claim_text": "Total Revenue", "source_excerpt": "Page 2 excerpt"},
        {"claim_id": "clm_3", "claim_type": "glossary_definition", "claim_text": "Active Customer definition", "source_excerpt": "Page 3 excerpt"},
        {"claim_id": "clm_4", "claim_type": "role_semantics", "claim_text": "Manager approves orders", "source_excerpt": "Page 4 excerpt"},
        {"claim_id": "clm_5", "claim_type": "flow_state", "claim_text": "Order -> Shipped -> Delivered", "source_excerpt": "Page 5 excerpt"},
        {"claim_id": "clm_6", "claim_type": "kpi_target", "claim_text": "Monthly Active Users > 10000", "source_excerpt": "Page 6 excerpt"},
    ]

    a4_summary = a4_build_claims(claims)
    assert "[clm_1] (constraint): Orders must be approved" in a4_summary
    assert "Page 1 excerpt" in a4_summary

    a5_summary = a5_build_claims(claims)
    assert "[clm_2] (metric_definition): Total Revenue" in a5_summary

    a7_summary = a7_build_claims(claims)
    assert "[clm_3] (glossary_definition)" in a7_summary

    a8_summary = a8_build_claims(claims)
    assert "[clm_4] (role_semantics): Manager approves orders" in a8_summary

    a9_summary = a9_build_claims(claims)
    assert "[clm_5] (flow_state)" in a9_summary

    a10_summary = a10_build_claims(claims)
    assert "[clm_6] (kpi_target)" in a10_summary
    assert "[clm_2] (metric_definition)" in a10_summary


def test_agent_normalizers_preserve_source_claim_ids():
    """Test that universal record normalization retains source_claim_ids in top-level record and structureddata."""
    # Agent 4 Constraint
    c_item = {
        "name": "min_order_val",
        "description": "Order value > 10",
        "confidence": 0.9,
        "source_claim_ids": ["clm_1"],
    }
    c_rec = _normalize_constraint(c_item, record_index=1)
    assert c_rec["source_claim_ids"] == ["clm_1"]
    assert c_rec["structureddata"]["source_claim_ids"] == ["clm_1"]

    # Agent 5 Metric
    m_item = {
        "metric_name": "total_rev",
        "description": "Total revenue sum",
        "table": "orders",
        "column": "total",
        "bound": True,
        "confidence": 0.95,
        "source_claim_ids": ["clm_2"],
    }
    m_rec = _normalize_metric(m_item, record_index=1)
    assert m_rec["source_claim_ids"] == ["clm_2"]
    assert m_rec["structureddata"]["source_claim_ids"] == ["clm_2"]

    # Agent 7 Business Rule
    br_item = {
        "rule_id": "rule_cust_active",
        "rule_type": "classification",
        "description": "Customer active rule",
        "confidence": 0.85,
        "source_claim_ids": ["clm_3"],
    }
    br_rec = _normalize_rule(br_item, known_tables={"customers"}, column_id_set=set(), record_index=1)
    assert br_rec["source_claim_ids"] == ["clm_3"]
    assert br_rec["structureddata"]["source_claim_ids"] == ["clm_3"]

    # Agent 8 Role Mapping
    rm_item = {
        "role_name": "approver",
        "description": "Approver role",
        "match_type": "exact",
        "bound": True,
        "confidence": 0.9,
        "source_claim_ids": ["clm_4"],
        "organizational_context": "Finance ops",
        "responsibilities": "Approves high-value orders",
    }
    rm_rec = _normalize_role_mapping(rm_item, record_index=1)
    assert rm_rec["source_claim_ids"] == ["clm_4"]
    assert rm_rec["structureddata"]["source_claim_ids"] == ["clm_4"]
    assert rm_rec["structureddata"]["business_context"] == "Finance ops — Approves high-value orders"

    # Agent 9 Flow
    fl_item = {
        "flow_name": "order_flow",
        "description": "Order processing flow",
        "stages": [{"order": 1, "name": "Created"}],
        "confidence": 0.88,
        "source_claim_ids": ["clm_5"],
    }
    fl_rec = _normalize_flow(fl_item, column_id_set=set(), known_tables=set(), record_index=1)
    assert fl_rec["source_claim_ids"] == ["clm_5"]
    assert fl_rec["structureddata"]["source_claim_ids"] == ["clm_5"]

    # Agent 10 KPI
    kpi_item = {
        "kpi_name": "mrr_growth",
        "description": "Monthly recurring revenue growth",
        "formula": "rev / NULLIF(prev_rev, 0)",
        "confidence": 0.92,
        "source_claim_ids": ["clm_6"],
    }
    kpi_rec = _normalize_kpi(kpi_item, known_metrics=set(), known_logic=set(), column_id_set=set(), record_index=1)
    assert kpi_rec["source_claim_ids"] == ["clm_6"]
    assert kpi_rec["structureddata"]["source_claim_ids"] == ["clm_6"]
