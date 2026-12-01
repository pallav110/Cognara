"""Tests for background HITL display rewrite (Issue 1)."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.governance.constants import Gate
from knowledge_base.governance.hitl_display_rewrite import (
    execute_hitl_display_rewrite,
    get_hitl_display_status,
    mark_hitl_display_pending,
)
from knowledge_base.hitl.schemas import ClarificationQuestion, ClarificationOption, InputContract
from routers.kb_creator import get_pending_hitl_questions
from knowledge_base.governance.constants import WorkflowState


def _sample_question_json() -> str:
    q = ClarificationQuestion(
        question_id="q-test-1",
        run_id="run-1",
        gate=Gate.JOIN_CLARIFICATION.value,
        round=1,
        domain="relationship",
        subject_key="rel:test",
        finding_code="multiple_valid_targets",
        question_text="Which customer identity should orders use?",
        why_this_matters="This affects revenue attribution.",
        options=[
            ClarificationOption(
                option_id="opt_a",
                label="Use registered customers",
                value={"action": "select"},
                rank=1,
            )
        ],
        input_contract=InputContract(allow_option_ids=["opt_a"]),
    )
    return q.model_dump_json()


@pytest.mark.asyncio
async def test_get_pending_does_not_invoke_rewrite():
    from knowledge_base.hitl.schemas import ClarificationQuestion as CQ

    question = CQ.model_validate_json(_sample_question_json())
    run = MagicMock(connection_id=187, workflow_state=WorkflowState.JOIN_CLARIFICATION.value)
    run.plan_json = None
    row = MagicMock()
    row.id = 1
    row.company_code = "COMP1"
    row.connection_id = 187
    row.run_id = "run-1"
    row.gate = Gate.JOIN_CLARIFICATION.value
    row.question_id = "q-test-1"
    row.payload_json = question.model_dump_json()
    row.status = "pending"
    row.created_at = None

    rewrite_mock = AsyncMock(side_effect=AssertionError("rewrite must not run on GET"))

    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "routers.kb_creator.get_pending_questions",
            new_callable=AsyncMock,
            return_value=[row],
        ),
        patch(
            "knowledge_base.governance.business_language_service.rewrite_question_payloads",
            rewrite_mock,
        ),
    ):
        response = await get_pending_hitl_questions(
            run_id="run-1",
            gate=Gate.JOIN_CLARIFICATION.value,
            refresh_display=False,
            current_user=MagicMock(company_id="COMP1"),
            db=AsyncMock(),
        )

    assert response["count"] == 1
    assert "display_rewrite" in response
    rewrite_mock.assert_not_called()


@pytest.mark.asyncio
async def test_mark_hitl_display_pending_writes_plan_json():
    run = MagicMock()
    run.plan_json = None
    db = AsyncMock()
    await mark_hitl_display_pending(
        db,
        run=run,
        gate=Gate.JOIN_CLARIFICATION.value,
        question_count=3,
    )
    status = get_hitl_display_status(run, Gate.JOIN_CLARIFICATION.value)
    assert status.get("status") == "pending"
    assert status.get("question_count") == 3
