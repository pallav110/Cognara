"""Tests for two_phase final review display rewrite job."""

from unittest.mock import MagicMock

import pytest

from knowledge_base.governance.final_review_snapshot_job import (
    SNAPSHOT_STATUS_READY,
    snapshot_is_servable,
)


def test_snapshot_is_servable_ready_empty_items():
    assert snapshot_is_servable({"status": "ready", "items": []}) is True


@pytest.mark.asyncio
async def test_display_rewrite_preserves_ready_status_on_progress():
    from knowledge_base.governance.final_review_snapshot_job import _write_snapshot_build_progress

    run = MagicMock()
    run.plan_json = (
        '{"final_review_snapshot":{"status":"ready","items":[{"item_id":"x"}],'
        '"summary":{"total":1},"count":1}}'
    )

    _write_snapshot_build_progress(
        run,
        percent=50,
        phase="rewriting",
        completed_units=5,
        total_units=10,
    )

    import json

    snap = json.loads(run.plan_json)["final_review_snapshot"]
    assert snap["status"] == SNAPSHOT_STATUS_READY
    assert snap["build_progress"]["phase"] == "rewriting"
