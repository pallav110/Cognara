from unittest.mock import AsyncMock, patch

import pytest

from models import Feedback
from services.feedback_conflict import deactivate_live_conflicts


class _FeedbackDB:
    def __init__(self, rows):
        self.rows = rows

    async def get(self, _model, row_id):
        return self.rows.get(row_id)


def _feedback(*, row_id: int, company_id: str, connection_id: int) -> Feedback:
    return Feedback(
        id=row_id,
        company_id=company_id,
        connection_id=connection_id,
        feedback_type="not_satisfied",
        is_active=1,
        qdrant_point_id=f"feedback-{row_id}",
    )


@pytest.mark.asyncio
async def test_deactivate_live_conflicts_ignores_cross_company_rows():
    winner = _feedback(row_id=1, company_id="COMP_A", connection_id=7)
    other_company = _feedback(row_id=2, company_id="COMP_B", connection_id=7)
    db = _FeedbackDB({2: other_company})

    with patch(
        "services.vector_db.delete_feedback_instruction",
        new=AsyncMock(),
    ) as delete_instruction, patch(
        "services.vector_db.delete_feedback_sql_example",
        new=AsyncMock(),
    ) as delete_example:
        deactivated = await deactivate_live_conflicts(
            db,
            winner=winner,
            company_code="COMP_A",
            conflicts=[{"feedback_id": 2}],
        )

    assert deactivated == []
    assert other_company.is_active == 1
    delete_instruction.assert_not_awaited()
    delete_example.assert_not_awaited()


@pytest.mark.asyncio
async def test_deactivate_live_conflicts_requires_scoped_winner():
    winner = _feedback(row_id=1, company_id="COMP_B", connection_id=7)

    with pytest.raises(ValueError, match="requested company"):
        await deactivate_live_conflicts(
            _FeedbackDB({}),
            winner=winner,
            company_code="COMP_A",
            conflicts=[],
        )
