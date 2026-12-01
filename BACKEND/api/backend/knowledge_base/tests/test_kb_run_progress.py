from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.governance import progress_tracker
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.status_service import build_run_status_payload

_SEGMENT_A = WorkflowState.SEGMENT_A_EXECUTING.value
_SEGMENT_B1 = WorkflowState.SEGMENT_B1_EXECUTING.value


class _FakeRedis:
    """Minimal hash-only stand-in for the async redis client."""

    def __init__(self):
        self.store: dict[str, dict[bytes, bytes]] = {}
        self.expired: list[tuple[str, int]] = []

    async def delete(self, key):
        self.store.pop(key, None)

    async def hset(self, key, mapping=None):
        bucket = self.store.setdefault(key, {})
        for field, value in (mapping or {}).items():
            bucket[field.encode()] = str(value).encode()

    async def hgetall(self, key):
        return dict(self.store.get(key, {}))

    async def expire(self, key, ttl):
        self.expired.append((key, ttl))


@pytest.fixture
def fake_redis():
    client = _FakeRedis()
    with patch.object(
        progress_tracker,
        "_client",
        new_callable=AsyncMock,
        return_value=client,
    ):
        yield client


def _run(state: str) -> MagicMock:
    run = MagicMock()
    run.run_id = "run_progress_test"
    run.company_code = "COMP1"
    run.connection_id = 176
    run.created_by = 42
    run.workflow_state = state
    run.current_gate = None
    run.current_round = 0
    run.schema_fingerprint = "schema-fp"
    run.graph_version = None
    run.failure_json = None
    run.created_at = datetime(2026, 8, 19, 9, 45, 56)
    run.updated_at = datetime(2026, 8, 19, 11, 4, 53)
    run.started_at = datetime(2026, 8, 19, 10, 45, 49)
    run.completed_at = None
    return run


async def _payload_for(run) -> dict:
    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        return await build_run_status_payload(
            AsyncMock(),
            company_code=run.company_code,
            run_id=run.run_id,
        )


@pytest.mark.asyncio
async def test_only_agent_events_for_known_nodes_are_counted(fake_redis):
    await progress_tracker.reset_segment_progress("run_x", _SEGMENT_A)

    for event in (
        {"event": "agent_complete", "agent": "agent0", "elapsed": 1.2},
        {"event": "agent_complete", "agent": "agent1", "elapsed": 3.4},
        {"event": "agent_complete", "agent": "not_a_node"},
        {"event": "hitl_required", "agent": "agent2_structural"},
        {"event": "agent_start", "agent": "agent2_structural"},
        "not a dict",
    ):
        await progress_tracker.record_node_event("run_x", _SEGMENT_A, event)

    progress = await progress_tracker.read_segment_progress("run_x", _SEGMENT_A)

    assert progress["completed_nodes"] == 2
    assert progress["total_nodes"] == len(progress_tracker.SEGMENT_A_NODES)
    assert progress["current_node"] == "agent2_structural"
    assert progress["current_label"] == "Profiling columns"


@pytest.mark.asyncio
async def test_progress_from_another_segment_is_ignored(fake_redis):
    await progress_tracker.reset_segment_progress("run_x", _SEGMENT_A)
    await progress_tracker.record_node_event(
        "run_x", _SEGMENT_A, {"event": "agent_complete", "agent": "agent0"}
    )

    assert await progress_tracker.read_segment_progress("run_x", _SEGMENT_B1) is None


@pytest.mark.asyncio
async def test_reset_clears_counts_from_a_recovered_attempt(fake_redis):
    await progress_tracker.reset_segment_progress("run_x", _SEGMENT_A)
    for node in ("agent0", "agent1", "agent2_structural"):
        await progress_tracker.record_node_event(
            "run_x", _SEGMENT_A, {"event": "agent_complete", "agent": node}
        )

    await progress_tracker.reset_segment_progress("run_x", _SEGMENT_A)
    progress = await progress_tracker.read_segment_progress("run_x", _SEGMENT_A)

    assert progress["completed_nodes"] == 0


@pytest.mark.asyncio
async def test_segment_a_percent_advances_within_its_band(fake_redis):
    run = _run(_SEGMENT_A)
    await progress_tracker.reset_segment_progress(run.run_id, _SEGMENT_A)

    percents = []
    for node, _label in progress_tracker.SEGMENT_A_NODES:
        await progress_tracker.record_node_event(
            run.run_id, _SEGMENT_A, {"event": "agent_complete", "agent": node}
        )
        percents.append((await _payload_for(run))["progress_percent"])

    assert percents == sorted(percents)
    assert percents[0] > 15
    # Never reaches the join_clarification milestone while still executing.
    assert max(percents) < 25


@pytest.mark.asyncio
async def test_status_message_names_the_running_agent(fake_redis):
    run = _run(_SEGMENT_A)
    await progress_tracker.reset_segment_progress(run.run_id, _SEGMENT_A)
    await progress_tracker.record_node_event(
        run.run_id, _SEGMENT_A, {"event": "agent_complete", "agent": "agent0"}
    )
    await progress_tracker.record_node_event(
        run.run_id, _SEGMENT_A, {"event": "agent_start", "agent": "agent1"}
    )

    payload = await _payload_for(run)

    assert payload["status_message"] == (
        f"Profiling tables (1/{len(progress_tracker.SEGMENT_A_NODES)} steps done)."
    )
    assert "current_node" not in payload["progress_detail"]
    assert payload["progress_detail"]["current_label"]


@pytest.mark.asyncio
async def test_payload_falls_back_to_band_floor_without_redis():
    run = _run(_SEGMENT_A)
    with patch.object(
        progress_tracker, "_client", new_callable=AsyncMock, return_value=None
    ):
        payload = await _payload_for(run)

    assert payload["progress_percent"] == 15
    assert payload["progress_detail"] is None
    assert payload["status_message"] == "Profiling schema and constructing join candidates."


@pytest.mark.asyncio
async def test_unit_progress_advances_inside_technical_understanding(fake_redis):
    run = _run(_SEGMENT_A)
    await progress_tracker.reset_segment_progress(run.run_id, _SEGMENT_A)
    for node, _label in progress_tracker.SEGMENT_A_NODES[:-1]:
        await progress_tracker.record_node_event(
            run.run_id, _SEGMENT_A, {"event": "agent_complete", "agent": node}
        )

    await progress_tracker.record_unit_progress(
        run.run_id,
        _SEGMENT_A,
        node="technical_understanding",
        label="Validating relationship evidence",
        completed=120,
        total=496,
    )
    payload = await _payload_for(run)

    assert payload["progress_detail"]["unit_completed"] == 120
    assert payload["progress_detail"]["unit_total"] == 496
    assert payload["status_message"] == "Validating relationship evidence (120/496)."
    assert 15 < payload["progress_percent"] < 25
