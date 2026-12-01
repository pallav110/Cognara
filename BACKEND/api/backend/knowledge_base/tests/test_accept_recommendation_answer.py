from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.governance.answer_service import (
    BatchValidationError,
    _is_legacy_synthetic_needs_review_option,
    submit_gate1_answers,
)
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.hitl.schemas import (
    ClarificationAnswer,
    ClarificationAnswerBatch,
    ClarificationOption,
    ClarificationQuestion,
    InputContract,
)


def _question() -> ClarificationQuestion:
    options = [
        ClarificationOption(
            option_id="users.id",
            label="Use users.id",
            value={"right_table": "users", "right_column": "id"},
            is_recommended=True,
        ),
        ClarificationOption(
            option_id="customers.id",
            label="Use customers.id",
            value={"right_table": "customers", "right_column": "id"},
        ),
    ]
    return ClarificationQuestion(
        question_id="q-1",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:orders:user_id",
        linked_kind="relationship",
        linked_id=10,
        finding_code="multiple_valid_targets",
        question_text="Which user table should orders use?",
        options=options,
        input_contract=InputContract(
            allow_option_ids=[option.option_id for option in options]
        ),
        recommended_option_id="users.id",
    )


def _run_and_row():
    run = MagicMock()
    run.workflow_state = WorkflowState.JOIN_CLARIFICATION.value
    run.current_round = 1
    run.schema_snapshot_json = {
        "tables": {
            "orders": {"columns": [{"name": "user_id", "type": "INT"}]},
            "users": {"columns": [{"name": "id", "type": "INT"}]},
            "customers": {"columns": [{"name": "id", "type": "INT"}]},
        }
    }

    row = MagicMock()
    row.question_id = "q-1"
    row.payload_json = _question().model_dump_json()
    row.linked_kind = "relationship"
    row.linked_id = 10
    row.subject_key = "relationship:orders:user_id"
    return run, row


def test_legacy_empty_join_question_accepts_only_safe_review_exit():
    question = ClarificationQuestion(
        question_id="q-legacy",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:legacy",
        finding_code="multiple_valid_targets",
        question_text="How should these records be linked?",
        options=[],
        input_contract=InputContract(allow_option_ids=[]),
    )

    assert _is_legacy_synthetic_needs_review_option(
        question,
        "__needs_review__",
    )
    assert not _is_legacy_synthetic_needs_review_option(question, "approve")


@pytest.mark.asyncio
async def test_accept_recommendation_uses_server_recommended_option():
    run, row = _run_and_row()
    relationship = MagicMock()
    relationship.left_table = "orders"
    relationship.left_column = "user_id"
    relationship.right_table = "customers"
    relationship.right_column = "id"
    relationship.source_claim_ids_json = "[]"

    result = MagicMock()
    result.scalar_one_or_none.return_value = relationship
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)

    submission = ClarificationAnswerBatch(
        answers=[ClarificationAnswer(question_id="q-1", action="accept_recommendation")]
    )

    with (
        patch(
            "knowledge_base.governance.answer_service.lock_scoped_run",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.answer_service.lock_pending_batch",
            new_callable=AsyncMock,
            return_value=[row],
        ),
        patch(
            "knowledge_base.governance.answer_service.upsert_claim",
            new_callable=AsyncMock,
        ),
        patch(
            "knowledge_base.governance.answer_service.transition_locked",
            new_callable=AsyncMock,
        ),
    ):
        answer_result = await submit_gate1_answers(
            db,
            company_code="COMP1",
            connection_id=9,
            run_id="run-1",
            submission=submission,
            answered_by=7,
        )

    assert answer_result.answered_count == 1
    assert relationship.right_table == "users"
    assert relationship.right_column == "id"
    assert row.status == "answered"
    assert "users.id" in row.answer_json


@pytest.mark.asyncio
async def test_accept_recommendation_resolves_grouped_relationship_candidates():
    run, row = _run_and_row()
    question = _question().model_copy(update={"linked_id": None, "linked_ids": [10, 11]})
    row.linked_id = None
    row.payload_json = question.model_dump_json()

    selected_relationship = MagicMock()
    selected_relationship.id = 10
    selected_relationship.left_table = "orders"
    selected_relationship.left_column = "user_id"
    selected_relationship.right_table = "users"
    selected_relationship.right_column = "id"
    selected_relationship.source_claim_ids_json = "[]"

    rejected_relationship = MagicMock()
    rejected_relationship.id = 11
    rejected_relationship.left_table = "orders"
    rejected_relationship.left_column = "user_id"
    rejected_relationship.right_table = "customers"
    rejected_relationship.right_column = "id"
    rejected_relationship.source_claim_ids_json = "[]"

    grouped_result = MagicMock()
    grouped_result.scalars.return_value.all.return_value = [
        selected_relationship,
        rejected_relationship,
    ]
    selected_result = MagicMock()
    selected_result.scalar_one_or_none.return_value = selected_relationship
    rejected_result = MagicMock()
    rejected_result.scalar_one_or_none.return_value = rejected_relationship
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[grouped_result, selected_result, rejected_result])

    submission = ClarificationAnswerBatch(
        answers=[ClarificationAnswer(question_id="q-1", action="accept_recommendation")]
    )

    with (
        patch(
            "knowledge_base.governance.answer_service.lock_scoped_run",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.answer_service.lock_pending_batch",
            new_callable=AsyncMock,
            return_value=[row],
        ),
        patch(
            "knowledge_base.governance.answer_service.upsert_claim",
            new_callable=AsyncMock,
        ),
        patch(
            "knowledge_base.governance.answer_service.transition_locked",
            new_callable=AsyncMock,
        ),
    ):
        answer_result = await submit_gate1_answers(
            db,
            company_code="COMP1",
            connection_id=9,
            run_id="run-1",
            submission=submission,
            answered_by=7,
        )

    assert answer_result.answered_count == 1
    assert selected_relationship.governance_state == "pending_approval"
    assert selected_relationship.relationship_type == "USER_CONFIRMED"
    assert rejected_relationship.approval_status == "rejected"
    assert rejected_relationship.governance_state == "rejected"
    assert rejected_relationship.relationship_type == "NOT_A_JOIN"


@pytest.mark.asyncio
async def test_accept_recommendation_rejects_client_option_override():
    run, row = _run_and_row()
    submission = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q-1",
                action="accept_recommendation",
                chosen_option_id="customers.id",
            )
        ]
    )

    with (
        patch(
            "knowledge_base.governance.answer_service.lock_scoped_run",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.answer_service.lock_pending_batch",
            new_callable=AsyncMock,
            return_value=[row],
        ),
    ):
        with pytest.raises(BatchValidationError, match="recommendation is 'users.id'"):
            await submit_gate1_answers(
                AsyncMock(),
                company_code="COMP1",
                connection_id=9,
                run_id="run-1",
                submission=submission,
                answered_by=7,
            )


@pytest.mark.asyncio
async def test_accept_recommended_reject_option_rejects_relationship():
    run, row = _run_and_row()
    question = _question()
    question.options = [
        ClarificationOption(
            option_id="reject_proposal",
            label="Reject this proposed join",
            value={"action": "reject"},
            is_recommended=True,
        )
    ]
    question.input_contract.allow_option_ids = ["reject_proposal"]
    question.recommended_option_id = "reject_proposal"
    row.payload_json = question.model_dump_json()

    relationship = MagicMock()
    relationship.left_table = "oauth_clients"
    relationship.left_column = "user_id"
    relationship.right_table = "oauth_users"
    relationship.right_column = "user_id"
    relationship.source_claim_ids_json = "[]"

    result = MagicMock()
    result.scalar_one_or_none.return_value = relationship
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    submission = ClarificationAnswerBatch(
        answers=[ClarificationAnswer(
            question_id="q-1",
            action="accept_recommendation",
            chosen_option_id="reject_proposal",
        )]
    )

    with (
        patch(
            "knowledge_base.governance.answer_service.lock_scoped_run",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch(
            "knowledge_base.governance.answer_service.lock_pending_batch",
            new_callable=AsyncMock,
            return_value=[row],
        ),
        patch(
            "knowledge_base.governance.answer_service.upsert_claim",
            new_callable=AsyncMock,
        ),
        patch(
            "knowledge_base.governance.answer_service.transition_locked",
            new_callable=AsyncMock,
        ),
    ):
        answer_result = await submit_gate1_answers(
            db,
            company_code="COMP1",
            connection_id=9,
            run_id="run-1",
            submission=submission,
            answered_by=7,
        )

    assert answer_result.answered_count == 1
    assert relationship.approval_status == "rejected"
    assert relationship.governance_state == "rejected"
    assert relationship.relationship_type == "NOT_A_JOIN"
