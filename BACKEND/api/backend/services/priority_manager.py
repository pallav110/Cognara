"""Queue priority for governed KB pipeline runs (POST /kb/runs)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import WorkflowState
from models import KBPipelineRun

DEFAULT_KB_RUN_PRIORITY = 5
MIN_KB_RUN_PRIORITY = 0
MAX_KB_RUN_PRIORITY = 10

# States where priority may be changed (waiting — not actively executing).
_PRIORITY_MUTABLE_STATES = frozenset({
    WorkflowState.CREATED.value,
    WorkflowState.JOIN_CLARIFICATION.value,
    WorkflowState.SEMANTIC_CLARIFICATION.value,
    WorkflowState.SEGMENT_B1_QUEUED.value,
    WorkflowState.SEGMENT_B2_QUEUED.value,
    WorkflowState.FINAL_REVIEW.value,
    WorkflowState.PUBLISH_QUEUED.value,
    WorkflowState.FAILED.value,
    WorkflowState.CANCELLED.value,
})


def normalize_kb_run_priority(priority: int | None) -> int:
    if priority is None:
        return DEFAULT_KB_RUN_PRIORITY
    if not MIN_KB_RUN_PRIORITY <= priority <= MAX_KB_RUN_PRIORITY:
        raise ValueError(
            f"Priority must be {MIN_KB_RUN_PRIORITY}-{MAX_KB_RUN_PRIORITY}, got {priority}"
        )
    return priority


class PriorityManager:
    """Read/update priority on kb_pipeline_runs rows."""

    @staticmethod
    async def get_priority(session: AsyncSession, run_id: str) -> int:
        stmt = select(KBPipelineRun.priority).where(KBPipelineRun.run_id == run_id)
        result = await session.execute(stmt)
        priority = result.scalar_one_or_none()
        if priority is None:
            return DEFAULT_KB_RUN_PRIORITY
        return int(priority)

    @staticmethod
    async def set_priority(
        session: AsyncSession,
        run_id: str,
        priority: int,
    ) -> bool:
        """
        Update run priority when the workflow is waiting (not executing).

        Returns False if run not found or state does not allow changes.
        Does not commit — caller commits.
        """
        priority = normalize_kb_run_priority(priority)

        stmt = select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
        result = await session.execute(stmt)
        run = result.scalar_one_or_none()
        if run is None:
            return False

        if str(run.workflow_state or "") not in _PRIORITY_MUTABLE_STATES:
            return False

        run.priority = priority
        await session.flush()
        return True
