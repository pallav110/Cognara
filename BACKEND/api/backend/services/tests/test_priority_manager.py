import pytest
from unittest.mock import AsyncMock, MagicMock

from knowledge_base.governance.constants import WorkflowState
from services.priority_manager import (
    DEFAULT_KB_RUN_PRIORITY,
    PriorityManager,
    normalize_kb_run_priority,
)


def test_normalize_kb_run_priority_defaults():
    assert normalize_kb_run_priority(None) == DEFAULT_KB_RUN_PRIORITY
    assert normalize_kb_run_priority(8) == 8


def test_normalize_kb_run_priority_rejects_out_of_range():
    with pytest.raises(ValueError):
        normalize_kb_run_priority(11)


@pytest.mark.asyncio
async def test_set_priority_allowed_state():
    run = MagicMock()
    run.workflow_state = WorkflowState.PUBLISH_QUEUED.value
    run.priority = 5

    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run))
    )
    session.flush = AsyncMock()

    ok = await PriorityManager.set_priority(session, "run_test", 9)
    assert ok is True
    assert run.priority == 9
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_priority_rejects_running_state():
    run = MagicMock()
    run.workflow_state = WorkflowState.PUBLISHING.value

    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run))
    )

    ok = await PriorityManager.set_priority(session, "run_test", 10)
    assert ok is False
