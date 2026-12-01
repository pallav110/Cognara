"""Tests for MetaKB catalog wiring (Phase 2C)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from metakb.query.snapshot import compute_scope_fingerprint
from metakb.query.types import CatalogHead, CatalogReadiness, PublishedCatalogSnapshot
from simple_nlsql.catalog_pins import should_restore_metakb_catalog_source
from simple_nlsql.catalog_resolve import (
    SCHEMA_UNAVAILABLE_MESSAGE,
    build_catalog_state_fields,
    resolve_catalog_context,
    resolve_pinned_catalog_for_explorer,
    validate_pinned_catalog,
)
from simple_nlsql.nodes.explorer import explorer_node
from simple_nlsql.nodes.snapshot_pin import snapshot_pin_node
from simple_nlsql.schema_explorer.contracts import ExplorerRequest
from simple_nlsql.schema_explorer.graph import run_explorer
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files


@pytest.fixture
def pin_config():
    connection = MagicMock()
    connection.id = 242
    connection.company_code = "AUG12MAVEN"
    return {
        "configurable": {
            "connection": connection,
            "db": MagicMock(),
            "user": MagicMock(company_code="AUG12MAVEN"),
        }
    }


def _readiness(**overrides) -> CatalogReadiness:
    base = {
        "company_code": "ACME",
        "connection_id": 1,
        "catalog_id": 9,
        "catalog_active": True,
        "initial_sync_status": "complete",
        "current_generation": 2,
        "completed_generation": 1,
        "metadata_ready": False,
        "analysis_ready": False,
        "sensitivity_ready": False,
        "field_values_ready": False,
        "blocking_reasons": ("no_published_generation",),
    }
    base.update(overrides)
    return CatalogReadiness(**base)


def _catalog_snapshot(scope: list[str]) -> PublishedCatalogSnapshot:
    readiness = _readiness(metadata_ready=True, blocking_reasons=())
    head = CatalogHead(
        catalog_id=9,
        company_code="ACME",
        connection_id=1,
        connection_name="warehouse",
        warehouse_database="db",
        engine="mysql",
        completed_generation=1,
        visibility_fingerprint="vis-fp",
        database_timezone=None,
    )
    scope_fp = compute_scope_fingerprint(scope)
    return PublishedCatalogSnapshot(
        readiness=readiness,
        head=head,
        effective_tables=tuple(scope),
        tables=(),
        relationships=(),
        snapshot_fingerprint="abc123def4567890",
        scope_fingerprint=scope_fp,
        omissions=(),
    )


def test_build_catalog_state_fields_metakb():
    catalog = _catalog_snapshot(["orders"])
    pins = build_catalog_state_fields(
        readiness=catalog.readiness,
        catalog=catalog,
        scope_fingerprint=catalog.scope_fingerprint,
        live_fallback_enabled=False,
    )
    assert pins["catalog_source"] == "metakb"
    assert pins["snapshot_id"] == "abc123def456"
    assert pins["metakb_catalog_id"] == 9


def test_build_catalog_state_fields_live_fallback_when_enabled():
    readiness = _readiness()
    scope_fp = compute_scope_fingerprint(["orders"])
    pins = build_catalog_state_fields(
        readiness=readiness,
        catalog=None,
        scope_fingerprint=scope_fp,
        live_fallback_enabled=True,
    )
    assert pins["catalog_source"] == "live_fallback"
    assert pins["metakb_scope_fingerprint"] == scope_fp


def test_build_catalog_state_fields_unavailable_when_fallback_disabled():
    readiness = _readiness()
    scope_fp = compute_scope_fingerprint(["orders"])
    pins = build_catalog_state_fields(
        readiness=readiness,
        catalog=None,
        scope_fingerprint=scope_fp,
        live_fallback_enabled=False,
    )
    assert pins["catalog_source"] == "unavailable"
    assert pins["schema_explorer_blocked"] is True
    assert SCHEMA_UNAVAILABLE_MESSAGE in pins["final_response"]


@pytest.mark.asyncio
async def test_resolve_catalog_context_uses_jev_when_ready():
    jev = MagicMock()
    jev.catalog_fingerprint = "abc123def4567890"
    jev.compiler_version = "v1"
    jev.table_count = 3
    with patch(
        "simple_nlsql.catalog_resolve._load_jev_structure_snapshot",
        new=AsyncMock(return_value=jev),
    ), patch(
        "simple_nlsql.catalog_resolve._governed_kb_ready",
        new=AsyncMock(return_value=False),
    ):
        _readiness, resolved_catalog, pins = await resolve_catalog_context(
            MagicMock(),
            company_code="ACME",
            connection_id=1,
            effective_tables=["orders"],
        )
    assert resolved_catalog is None
    assert pins["catalog_source"] == "jev_luna"
    assert pins["snapshot_id"] == "abc123def456"
    assert not pins.get("schema_explorer_blocked")


@pytest.mark.asyncio
async def test_resolve_catalog_context_kb_chat_when_governed_kb_ready():
    with patch(
        "simple_nlsql.catalog_resolve._load_jev_structure_snapshot",
        new=AsyncMock(return_value=None),
    ), patch(
        "simple_nlsql.catalog_resolve._governed_kb_ready",
        new=AsyncMock(return_value=True),
    ):
        _readiness, resolved_catalog, pins = await resolve_catalog_context(
            MagicMock(),
            company_code="ACME",
            connection_id=1,
            effective_tables=["orders"],
        )
    assert resolved_catalog is None
    assert pins["catalog_source"] == "kb_chat"
    assert not pins.get("final_response")


@pytest.mark.asyncio
async def test_snapshot_pin_restores_metakb_when_main_path_poisoned_catalog(pin_config):
    scope_fp = compute_scope_fingerprint(["orders", "products"])
    state = {
        "company_code": "AUG12MAVEN",
        "connection_id": 242,
        "effective_tables": ["orders", "products"],
        "available_tables": ["orders", "products"],
        "catalog_source": "unavailable",
        "direct_simple_nlsql_fallback": True,
        "direct_fallback_reason": "metakb_catalog",
        "snapshot_id": "abc123def456",
        "metakb_catalog_id": 9,
        "metakb_generation": 1,
        "metakb_snapshot_fingerprint": "abc123def4567890",
        "metakb_scope_fingerprint": scope_fp,
    }
    export_mock = AsyncMock()
    with patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        new=AsyncMock(),
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_not_called()
    assert result["catalog_source"] == "metakb"
    assert not result.get("schema_explorer_blocked")


@pytest.mark.asyncio
async def test_snapshot_pin_restores_metakb_after_reactive_grounding_failure(pin_config):
    """Reactive fallback (no direct flags) must restore router MetaKB pins.

    Reproduces the embeddings/LLM-unavailable path: supervised grounding fails and
    overwrites catalog_source with "unavailable", but the router's MetaKB pins are
    still in state. The fallback must run on the published catalog, not bail out.
    """
    scope_fp = compute_scope_fingerprint(["orders", "products"])
    state = {
        "company_code": "AUG12MAVEN",
        "connection_id": 242,
        "effective_tables": ["orders", "products"],
        "available_tables": ["orders", "products"],
        "catalog_source": "unavailable",
        "snapshot_id": "",
        "metakb_catalog_id": 9,
        "metakb_generation": 1,
        "metakb_snapshot_fingerprint": "abc123def4567890",
        "metakb_scope_fingerprint": scope_fp,
    }
    export_mock = AsyncMock()
    with patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        new=AsyncMock(),
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_not_called()
    assert result["catalog_source"] == "metakb"
    assert result["snapshot_id"] == "abc123def456"
    assert not result.get("schema_explorer_blocked")


def test_should_restore_metakb_catalog_source_after_reactive_failure():
    scope_fp = compute_scope_fingerprint(["orders"])
    state = {
        "catalog_source": "unavailable",
        "metakb_catalog_id": 9,
        "metakb_generation": 1,
        "metakb_snapshot_fingerprint": "abc123def4567890",
        "metakb_scope_fingerprint": scope_fp,
    }
    assert should_restore_metakb_catalog_source(state) is True


def test_should_not_restore_metakb_catalog_source_without_pins():
    state = {"catalog_source": "unavailable", "metakb_scope_fingerprint": "x"}
    assert should_restore_metakb_catalog_source(state) is False


@pytest.mark.asyncio
async def test_snapshot_pin_unavailable_without_live_fallback(pin_config):
    scope_fp = compute_scope_fingerprint(["foo"])
    state = {
        "company_code": "AUG12MAVEN",
        "connection_id": 242,
        "effective_tables": ["foo"],
        "catalog_source": "unavailable",
        "metakb_scope_fingerprint": scope_fp,
    }
    with patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        new=AsyncMock(),
    ):
        result = await snapshot_pin_node(state, pin_config)

    assert result["catalog_source"] == "unavailable"
    assert result["schema_explorer_blocked"] is True


@pytest.mark.asyncio
async def test_snapshot_pin_rejects_stale_live_cache_by_scope_fingerprint(
    tmp_path: Path,
    pin_config,
):
    snapshot_dir = tmp_path / "AUG12MAVEN" / "242"
    scope_fp = compute_scope_fingerprint(["foo"])
    write_snapshot_files(
        snapshot_dir,
        "CREATE TABLE `foo` (`id` int NOT NULL, PRIMARY KEY (`id`));",
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
        catalog_source="live_fallback",
        pin_scope_fingerprint="stale-scope-fingerprint",
    )

    rebuilt = write_snapshot_files(
        tmp_path / "rebuilt",
        "CREATE TABLE `foo` (`id` int NOT NULL, PRIMARY KEY (`id`));",
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
        catalog_source="live_fallback",
        pin_scope_fingerprint=scope_fp,
    )
    export_mock = AsyncMock(return_value=rebuilt)

    state = {
        "company_code": "AUG12MAVEN",
        "connection_id": 242,
        "effective_tables": ["foo"],
        "catalog_source": "live_fallback",
        "metakb_scope_fingerprint": scope_fp,
    }

    with patch(
        "simple_nlsql.nodes.snapshot_pin.snapshot_dir_for",
        return_value=snapshot_dir,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        new=AsyncMock(),
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_awaited_once()
    assert result["catalog_source"] == "live_fallback"
    assert result["snapshot_id"] == rebuilt.meta.snapshot_id


@pytest.mark.asyncio
async def test_snapshot_pin_metakb_without_live_export(pin_config):
    scope_fp = compute_scope_fingerprint(["orders"])
    state = {
        "company_code": "AUG12MAVEN",
        "connection_id": 242,
        "effective_tables": ["orders"],
        "catalog_source": "metakb",
        "snapshot_id": "abc123def456",
        "metakb_catalog_id": 9,
        "metakb_generation": 1,
        "metakb_snapshot_fingerprint": "abc123def4567890",
        "metakb_scope_fingerprint": scope_fp,
    }
    events: list[tuple[str, dict]] = []
    export_mock = AsyncMock()

    async def _capture_event(name, payload):
        events.append((name, payload))

    with patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        side_effect=_capture_event,
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_not_called()
    assert result["catalog_source"] == "metakb"
    assert result["snapshot_id"] == "abc123def456"
    assert result["metakb_catalog_id"] == 9
    assert result["metakb_generation"] == 1
    loading_events = [payload for name, payload in events if name == "schema_snapshot_loading"]
    assert loading_events
    assert loading_events[0]["cache"] == "metakb"
    assert loading_events[0]["catalog_source"] == "metakb"
    started_events = [payload for name, payload in events if name == "schema_explorer_started"]
    assert started_events
    assert started_events[0]["catalog_source"] == "metakb"


def test_validate_pinned_catalog_rejects_generation_mismatch():
    catalog = _catalog_snapshot(["orders"])
    request = ExplorerRequest(
        question="count orders",
        snapshot_id="abc123def456",
        effective_tables=["orders"],
        company_code="ACME",
        connection_id=1,
        catalog_source="metakb",
        metakb_catalog_id=9,
        metakb_generation=99,
    )
    with pytest.raises(ValueError, match="generation mismatch"):
        validate_pinned_catalog(catalog, request)


@pytest.mark.asyncio
async def test_resolve_pinned_catalog_accepts_stale_anchor_pins_for_member():
    """Group re-pin: request still has anchor snapshot_id; catalog is for member."""
    catalog = _catalog_snapshot(["orders"])  # fingerprint abc123def456…
    request = ExplorerRequest(
        question="count orders",
        snapshot_id="e7136a9c3e7b",  # stale group-anchor pin
        effective_tables=["orders"],
        company_code="ACME",
        connection_id=339,
        catalog_source="metakb",
        metakb_catalog_id=99,
        metakb_generation=1,
    )
    stale_config_catalog = _catalog_snapshot(["sales"])
    # Force config snapshot to also mismatch so we fall through to DB load
    session = AsyncMock()

    with patch(
        "simple_nlsql.catalog_resolve.resolve_snapshot",
        new=AsyncMock(return_value=(MagicMock(), catalog)),
    ):
        resolved = await resolve_pinned_catalog_for_explorer(
            request,
            config={"configurable": {"db": session, "catalog_snapshot": stale_config_catalog}},
        )

    assert resolved is catalog


@pytest.mark.asyncio
async def test_resolve_pinned_catalog_for_explorer_falls_back_without_config():
    catalog = _catalog_snapshot(["orders"])
    request = ExplorerRequest(
        question="count orders",
        snapshot_id="abc123def456",
        effective_tables=["orders"],
        company_code="ACME",
        connection_id=1,
        catalog_source="metakb",
        metakb_catalog_id=9,
        metakb_generation=1,
    )
    session = AsyncMock()
    manager = MagicMock()
    manager.SessionLocal.return_value.__aenter__ = AsyncMock(return_value=session)
    manager.SessionLocal.return_value.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "simple_nlsql.catalog_resolve.resolve_snapshot",
        new=AsyncMock(return_value=(MagicMock(), catalog)),
    ), patch("config.database.db_manager", manager):
        resolved = await resolve_pinned_catalog_for_explorer(request, config={})

    assert resolved is catalog


@pytest.mark.asyncio
async def test_explorer_node_resolves_metakb_catalog_without_router_config():
    catalog = _catalog_snapshot(["orders"])
    state = {
        "query": "count orders",
        "company_code": "ACME",
        "connection_id": 1,
        "effective_tables": ["orders"],
        "catalog_source": "metakb",
        "snapshot_id": "abc123def456",
        "metakb_catalog_id": 9,
        "metakb_generation": 1,
        "fallback_attempted": True,
        "structured_intent": {},
    }
    explorer_result = MagicMock()
    explorer_result.stats.search_calls = 1
    explorer_result.stats.read_calls = 1
    explorer_result.stats.model_calls = 1
    explorer_result.stats.duration_ms = 10
    explorer_result.observed_catalog = {}
    explorer_result.relationships = []
    explorer_result.rejected_paths = []
    explorer_result.outcome = "ready_for_sql"
    explorer_result.model_dump.return_value = {"outcome": "ready_for_sql"}

    with patch(
        "simple_nlsql.nodes.explorer.resolve_pinned_catalog_for_explorer",
        new=AsyncMock(return_value=catalog),
    ), patch(
        "simple_nlsql.nodes.explorer.run_explorer",
        new=AsyncMock(return_value=explorer_result),
    ) as run_mock, patch(
        "simple_nlsql.nodes.explorer.adispatch_custom_event",
        new=AsyncMock(),
    ):
        await explorer_node(state, config={})

    run_mock.assert_awaited_once()
    assert run_mock.await_args.kwargs["catalog"] is catalog


@pytest.mark.asyncio
async def test_run_explorer_uses_pinned_catalog_without_refetch():
    catalog = _catalog_snapshot(["orders"])
    request = ExplorerRequest(
        question="count orders",
        snapshot_id="abc123def456",
        effective_tables=["orders"],
        company_code="ACME",
        connection_id=1,
        catalog_source="metakb",
        metakb_catalog_id=9,
        metakb_generation=1,
    )
    resolve_mock = AsyncMock()

    with patch(
        "simple_nlsql.schema_explorer.graph.resolve_snapshot",
        resolve_mock,
    ), patch(
        "simple_nlsql.schema_explorer.graph.expand_search_terms",
        new=AsyncMock(return_value=["orders"]),
    ), patch(
        "simple_nlsql.schema_explorer.graph.build_explorer_agent",
    ) as agent_builder:
        agent = MagicMock()
        agent.ainvoke = AsyncMock(
            return_value={
                "model_call_count": 0,
                "zero_gain_streak": 0,
                "phase_switches": 0,
                "action_fingerprints": [],
            }
        )
        agent_builder.return_value = agent
        await run_explorer(request, db=MagicMock(), catalog=catalog)

    resolve_mock.assert_not_called()
