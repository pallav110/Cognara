"""Tests for background final review snapshot (Issues 3 & 4)."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.governance.final_review_snapshot_job import (
    SNAPSHOT_STATUS_READY,
    compute_review_items_fingerprint,
    get_final_review_snapshot_status,
    mark_final_review_snapshot_pending,
    snapshot_is_servable,
)
from knowledge_base.governance.review_service import load_final_review_snapshot
from routers.kb_creator import get_final_review_items, get_final_review_meta


def test_compute_review_items_fingerprint_stable():
    items = [
        {"item_id": "item_entity_1", "record_key": "entity:table:a", "status_label": "pending"},
        {"item_id": "item_entity_2", "record_key": "entity:table:b", "status_label": "pending"},
    ]
    assert compute_review_items_fingerprint(items) == compute_review_items_fingerprint(list(reversed(items)))


def test_snapshot_is_servable_empty_ready():
    snap = {"status": "ready", "items": [], "summary": {"total": 0}}
    assert snapshot_is_servable(snap) is True


def test_mark_pending_sets_plan_json():
    run = MagicMock()
    run.plan_json = None
    mark_final_review_snapshot_pending(run)
    snap = load_final_review_snapshot(run)
    assert snap is not None
    assert snap.get("status") == "pending"
    status = get_final_review_snapshot_status(run)
    assert status.get("status") == "pending"


@pytest.mark.asyncio
async def test_get_review_returns_cached_without_build():
    run = MagicMock()
    run.workflow_state = "final_review"
    run.created_by = 1
    run.connection_id = 1
    run.plan_json = (
        '{"final_review_snapshot":{"status":"ready","built_at":"2026-01-01T00:00:00+00:00",'
        '"items":[{"item_id":"item_entity_1","record_key":"entity:table:orders","display":{"summary":"Ok"},'
        '"allowed_actions":["approve"],"review_reasons":["new_or_changed"]}],'
        '"summary":{"total":1,"actionable":1,"read_only":0,"by_reason":{}},'
        '"count":1,"fingerprint":"abc"}}'
    )
    user = MagicMock(id=1, company_id="COMP1")

    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.review_service.has_unresolved_blockers",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            "knowledge_base.governance.review_service.build_review_items",
            new_callable=AsyncMock,
        ) as build_mock,
        patch(
            "knowledge_base.governance.review_service.final_review_snapshot_is_stale",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            "knowledge_base.governance.final_review_snapshot_job.enqueue_final_review_snapshot",
            new_callable=AsyncMock,
        ) as enqueue_mock,
    ):
        response = await get_final_review_items(
            "run-1",
            refresh=False,
            current_user=user,
            db=AsyncMock(),
        )

    build_mock.assert_not_called()
    enqueue_mock.assert_not_called()
    assert response["snapshot"]["status"] == SNAPSHOT_STATUS_READY
    assert response["items"][0]["display"]["summary"] == "Ok"


@pytest.mark.asyncio
async def test_get_review_refresh_keeps_cached_items():
    """refresh=true must not wipe the list (stale-while-revalidate)."""
    run = MagicMock()
    run.workflow_state = "final_review"
    run.created_by = 1
    run.connection_id = 1
    run.plan_json = (
        '{"final_review_snapshot":{"status":"ready","built_at":"2026-01-01T00:00:00+00:00",'
        '"items":[{"item_id":"item_entity_1","record_key":"entity:table:orders","display":{"summary":"Ok"},'
        '"allowed_actions":["approve"],"review_reasons":["new_or_changed"]}],'
        '"summary":{"total":1,"actionable":1,"read_only":0,"by_reason":{}},'
        '"count":1,"fingerprint":"abc"}}'
    )
    user = MagicMock(id=1, company_id="COMP1")

    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.review_service.has_unresolved_blockers",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            "knowledge_base.governance.final_review_snapshot_job.request_final_review_snapshot_refresh",
            new_callable=AsyncMock,
        ) as refresh_mock,
        patch(
            "knowledge_base.governance.review_service.final_review_snapshot_is_stale",
            new_callable=AsyncMock,
            return_value=False,
        ),
    ):
        response = await get_final_review_items(
            "run-1",
            refresh=True,
            current_user=user,
            db=AsyncMock(),
        )

    refresh_mock.assert_awaited_once()
    assert len(response["items"]) == 1
    assert response["snapshot"]["rebuilding"] is True


@pytest.mark.asyncio
async def test_get_review_meta_returns_summary_without_items():
    run = MagicMock()
    run.workflow_state = "final_review"
    run.created_by = 1
    run.connection_id = 1
    run.plan_json = (
        '{"final_review_snapshot":{"status":"ready","built_at":"2026-01-01T00:00:00+00:00",'
        '"items":[{"item_id":"item_entity_1","record_key":"entity:table:orders"}],'
        '"summary":{"total":1,"actionable":1,"read_only":0,"by_reason":{}},'
        '"count":1,"fingerprint":"abc"}}'
    )
    user = MagicMock(id=1, company_id="COMP1")

    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.review_service.has_unresolved_blockers",
            new_callable=AsyncMock,
            return_value=False,
        ),
    ):
        response = await get_final_review_meta(
            "run-1",
            current_user=user,
            db=AsyncMock(),
        )

    assert "items" not in response
    assert response["summary"]["total"] == 1
    assert response["snapshot"]["status"] == "ready"
