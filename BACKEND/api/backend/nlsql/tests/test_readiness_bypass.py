"""Tests for KB-not-ready → direct simple-nlsql bypass."""

from __future__ import annotations

from knowledge_base.governance.readiness_service import ConnectionReadiness

from nlsql.fallback.readiness_bypass import (
    should_direct_simple_nlsql_fallback,
    should_direct_simple_nlsql_for_metakb,
)


def test_direct_fallback_when_schema_not_ready(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    readiness = ConnectionReadiness(
        schema_ready=False,
        vector_ready=False,
        join_ready=True,
        blocking_reasons=["NOT_PUBLISHED", "NO_SCHEMA"],
    )
    assert should_direct_simple_nlsql_fallback(
        readiness,
        block_reasons=["NOT_PUBLISHED", "NO_SCHEMA"],
    ) is True


def test_direct_fallback_when_schema_ready_but_vector_blocked(monkeypatch):
    """Unpublished / vector-not-ready should still hit simple-nlsql in fallback mode."""
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    readiness = ConnectionReadiness(
        schema_ready=True,
        vector_ready=False,
        join_ready=False,
        blocking_reasons=["VECTOR_NOT_READY", "NOT_PUBLISHED"],
    )
    assert should_direct_simple_nlsql_fallback(
        readiness,
        block_reasons=["VECTOR_NOT_READY", "NOT_PUBLISHED"],
    ) is True


def test_no_direct_fallback_when_explorer_mode_off(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
    readiness = ConnectionReadiness(
        schema_ready=False,
        blocking_reasons=["NOT_PUBLISHED"],
    )
    assert should_direct_simple_nlsql_fallback(
        readiness,
        block_reasons=["NOT_PUBLISHED"],
    ) is False


def test_no_direct_fallback_when_only_legacy_metakb_pins_ready(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    readiness = ConnectionReadiness(
        schema_ready=True,
        vector_ready=True,
        join_ready=True,
        blocking_reasons=[],
    )
    assert should_direct_simple_nlsql_for_metakb(
        {"catalog_source": "metakb", "metakb_catalog_id": 9},
        company_code="acme",
        connection_id=42,
    ) is False
    assert should_direct_simple_nlsql_fallback(
        readiness,
        block_reasons=[],
        catalog_pins={"catalog_source": "metakb", "metakb_catalog_id": 9},
        company_code="acme",
        connection_id=42,
    ) is False


def test_no_direct_fallback_when_metakb_not_on_rollout(monkeypatch):
    monkeypatch.setenv("SIMPLE_NLSQL_CONNECTION_ALLOWLIST", "")
    monkeypatch.setenv("SIMPLE_NLSQL_TENANT_ALLOWLIST", "")
    monkeypatch.setenv("SIMPLE_NLSQL_METAKB_DEFAULT_ON", "false")
    from importlib import reload
    import simple_nlsql.settings as settings
    import simple_nlsql.rollout as rollout
    import nlsql.fallback.readiness_bypass as bypass

    reload(settings)
    reload(rollout)
    reload(bypass)

    assert should_direct_simple_nlsql_for_metakb(
        {"catalog_source": "metakb", "metakb_catalog_id": 9},
        company_code="acme",
        connection_id=42,
    ) is False


def test_no_direct_fallback_when_spice_group_federation(monkeypatch):
    """Spice groups must not enter MySQL-only simple-nlsql explorer."""
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    readiness = ConnectionReadiness(
        schema_ready=False,
        vector_ready=False,
        join_ready=False,
        blocking_reasons=["NOT_PUBLISHED", "NO_SCHEMA"],
    )
    assert should_direct_simple_nlsql_fallback(
        readiness,
        block_reasons=["NOT_PUBLISHED", "NO_SCHEMA"],
        spice_group_federation=True,
    ) is False


def test_route_from_start_direct_fallback_runs_phase1_first(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "fallback")
    from nlsql.graph import _route_after_mini_explainer, _route_after_phase1, _route_from_start

    assert _route_from_start({
        "direct_simple_nlsql_fallback": True,
        "query": "total revenue by year",
    }) == "phase1_breakdown"
    assert _route_from_start({
        "direct_simple_nlsql_fallback": False,
        "query": "total revenue by year",
    }) == "phase1_breakdown"
    assert _route_after_mini_explainer({
        "direct_simple_nlsql_fallback": True,
        "direct_fallback_reason": "kb_unpublished",
        "intent_classification": {"is_data_query": True},
        "follow_up_type": "new",
        "structured_intent": {"query_shape": "new_data"},
    }) == "fallback_prepare"
    assert _route_after_mini_explainer({
        "direct_simple_nlsql_fallback": True,
        "final_response": "Hello!",
    }) == "end"
    assert _route_after_phase1({
        "intent_refresh_complete": True,
        "direct_simple_nlsql_fallback": True,
        "direct_fallback_reason": "kb_unpublished",
    }) == "fallback_prepare"
