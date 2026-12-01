import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.hitl.schemas import (
    ClarificationOption,
    ClarificationQuestion,
    InputContract,
)
from routers.kb_creator import (
    PublishKBRunRequest,
    _active_kb_run_for_update_stmt,
    _normalize_hitl_answers,
    _require_run_creator,
    get_final_review_items,
    get_pending_hitl_questions,
    publish_governed_kb_run,
    stream_governed_kb_run_status,
)


def test_active_run_guard_uses_mysql_locking_read():
    from sqlalchemy.dialects import mysql

    statement = _active_kb_run_for_update_stmt(
        company_code="COMP1",
        connection_id=197,
    )
    compiled = str(statement.compile(dialect=mysql.dialect()))

    assert "FOR UPDATE" in compiled
    assert "kb_pipeline_runs.company_code" in compiled
    assert "kb_pipeline_runs.connection_id" in compiled


def test_run_creator_can_continue_governed_run():
    _require_run_creator(
        MagicMock(created_by=42),
        MagicMock(id=42),
    )


def test_non_creator_cannot_continue_governed_run():
    with pytest.raises(HTTPException) as exc_info:
        _require_run_creator(
            MagicMock(created_by=42),
            MagicMock(id=43),
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_stage6_final_review_get_is_creator_only():
    user = MagicMock(id=43, company_id="COMP1")
    run = MagicMock(created_by=42, connection_id=197, workflow_state=WorkflowState.FINAL_REVIEW.value)
    with patch(
        "routers.kb_creator._load_accessible_run_or_404",
        new_callable=AsyncMock,
        return_value=run,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await get_final_review_items(
                "run-1",
                refresh=False,
                current_user=user,
                db=AsyncMock(),
            )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_final_review_get_returns_business_safe_items_only():
    user = MagicMock(id=42, company_id="COMP1")
    cached_item = {
        "item_id": "item_entity_1",
        "record_key": "entity:table:orders",
        "domain": "entity",
        "display": {"title": "Orders", "summary": "Purchase transactions", "kind": "Business concept"},
        "authority_view": {
            "source_fact": "Source comment",
            "ai_proposal": "AI proposal",
            "approved_value": "Not approved yet.",
        },
        "allowed_actions": ["approve", "reject"],
        "review_reasons": ["entity_identity_or_grain"],
    }
    from types import SimpleNamespace

    run = SimpleNamespace(
        created_by=42,
        connection_id=197,
        workflow_state=WorkflowState.FINAL_REVIEW.value,
        plan_json=json.dumps(
            {
                "final_review_snapshot": {
                    "status": "ready",
                    "built_at": "2026-09-01T10:00:00+00:00",
                    "items": [cached_item],
                    "summary": {"total": 1, "actionable": 1, "read_only": 0, "by_reason": {}},
                    "count": 1,
                }
            }
        ),
    )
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
        ),
    ):
        response = await get_final_review_items(
            "run-1",
            refresh=False,
            current_user=user,
            db=AsyncMock(),
        )

    build_mock.assert_not_called()
    item = response["items"][0]
    assert item["display"]["title"] == "Orders"
    assert item["authority_view"]["source_fact"] == "Source comment"
    assert "evidence_claims" not in item
    assert "validation" not in item
    assert "resolution_history" not in item
    assert response["snapshot"]["cached"] is True


@pytest.mark.asyncio
async def test_final_review_get_reuses_persisted_snapshot():
    user = MagicMock(id=42, company_id="COMP1")
    cached_item = {
        "item_id": "item_entity_1",
        "record_key": "entity:table:orders",
        "domain": "entity",
        "display": {"title": "Orders", "summary": "Cached", "kind": "Business concept"},
        "allowed_actions": ["approve"],
        "review_reasons": ["new_or_changed"],
    }
    from types import SimpleNamespace

    run = SimpleNamespace(
        created_by=42,
        connection_id=197,
        workflow_state=WorkflowState.FINAL_REVIEW.value,
        plan_json=json.dumps(
            {
                "final_review_snapshot": {
                    "status": "ready",
                    "built_at": "2026-09-01T10:00:00+00:00",
                    "items": [cached_item],
                    "summary": {"total": 1, "actionable": 1, "read_only": 0, "by_reason": {}},
                    "count": 1,
                }
            }
        ),
    )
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
        ),
    ):
        response = await get_final_review_items(
            "run-1",
            refresh=False,
            current_user=user,
            db=AsyncMock(),
        )

    build_mock.assert_not_called()
    assert response["snapshot"]["cached"] is True
    assert response["items"][0]["display"]["summary"] == "Cached"


@pytest.mark.asyncio
async def test_stage6_legacy_publish_rejects_approval_mutations():
    user = MagicMock()
    user.is_admin.return_value = True
    with pytest.raises(HTTPException) as exc_info:
        await publish_governed_kb_run(
            "run-1",
            PublishKBRunRequest(approve_all=True),
            current_user=user,
            db=AsyncMock(),
        )

    assert exc_info.value.status_code == 422
    assert "cannot approve or reject" in str(exc_info.value.detail)


def test_stage6_frontend_fixture_preserves_authority_and_sql_safe_contract():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "stage6_final_review_response.json").read_text()
    )
    item = fixture["items"][0]

    assert fixture["reviewer"]["creator_only"] is True
    assert set(item["authority_view"]) == {
        "source_fact", "ai_proposal", "approved_value", "previous_approved_value"
    }
    assert item["validation"]["flags"]["sql_safe"] is False
    assert "approve" in item["allowed_actions"]


def test_normalize_hitl_answers_preserves_supported_actions():
    answers = _normalize_hitl_answers(
        [
            {"question_id": "q-select", "action": "select", "chosen_option_id": "users.id"},
            {"question_id": "q-recommend", "action": "accept_recommendation"},
            {
                "question_id": "q-provide",
                "action": "provide",
                "structured_value": {"left_table": "orders"},
            },
            {"question_id": "q-reject", "action": "reject"},
            {"question_id": "q-confirm-all", "action": "confirm_all"},
            {"question_id": "q-reject-all", "action": "reject_all"},
            {
                "question_id": "q-flag",
                "action": "flag_wrong",
                "rejected": [{"right_table": "users", "right_column": "id"}],
            },
            {"question_id": "q-other", "action": "other", "other_text": "Use another key"},
        ]
    )

    assert [answer.action for answer in answers] == [
        "select",
        "accept_recommendation",
        "provide",
        "reject",
        "confirm_all",
        "reject_all",
        "flag_wrong",
        "other",
    ]
    assert answers[2].structured_value == {"left_table": "orders"}
    assert answers[6].rejected == [{"right_table": "users", "right_column": "id"}]


def test_normalize_hitl_answers_rejects_unknown_action():
    with pytest.raises(HTTPException) as exc_info:
        _normalize_hitl_answers(
            [{"question_id": "q-unknown", "action": "silently_reject_everything"}]
        )

    assert exc_info.value.status_code == 422
    assert "Unsupported HITL action" in str(exc_info.value.detail)


def test_normalize_hitl_answers_supports_legacy_confirm_shape():
    answers = _normalize_hitl_answers(
        [
            {
                "question_id": "q-legacy",
                "action": "confirm",
                "chosen": {"option_id": "users.id"},
            }
        ]
    )

    assert answers[0].action == "select"
    assert answers[0].chosen_option_id == "users.id"


def test_normalize_hitl_answers_supports_legacy_submit_shape():
    answers = _normalize_hitl_answers(
        [
            {
                "question_id": "q-legacy-submit",
                "action": "submit",
                "structured_value": {"corrected_formula_sql": "SUM(orders.amount)"},
            }
        ]
    )

    assert answers[0].action == "provide"
    assert answers[0].structured_value == {
        "corrected_formula_sql": "SUM(orders.amount)"
    }


@pytest.mark.asyncio
async def test_pending_questions_returns_business_safe_contract():
    option = ClarificationOption(
        option_id="users.id",
        label="Use users.id",
        value={"right_table": "users", "right_column": "id"},
        evidence={"origin": "ddl"},
        rank=1,
        is_recommended=True,
    )
    question = ClarificationQuestion(
        question_id="q-1",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:orders:user_id",
        finding_code="multiple_valid_targets",
        question_text="Which user table should orders use?",
        options=[option],
        input_contract=InputContract(allow_option_ids=[option.option_id]),
        recommended_option_id=option.option_id,
    )
    run = MagicMock(connection_id=187, workflow_state=WorkflowState.JOIN_CLARIFICATION.value)
    row = MagicMock()
    row.id = 1
    row.company_code = "COMP1"
    row.connection_id = 187
    row.run_id = "run-1"
    row.gate = "join_clarification"
    row.question_id = "q-1"
    row.payload_json = question.model_dump_json()
    row.status = "pending"
    row.created_at = None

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
            new=AsyncMock(side_effect=lambda payloads: payloads),
        ),
    ):
        response = await get_pending_hitl_questions(
            run_id="run-1",
            gate="join_clarification",
            current_user=MagicMock(company_id="COMP1"),
            db=AsyncMock(),
        )

    parsed = response["questions"][0]["parsed_question"]
    assert parsed["input_contract"]["allow_option_ids"] == ["users.id"]
    assert "run_id" not in parsed
    assert "subject_key" not in parsed
    assert "schema_reality" not in parsed
    assert "value" not in parsed["options"][0]
    assert "evidence" not in parsed["options"][0]
    assert parsed["options"][0]["rank"] == 1


@pytest.mark.asyncio
async def test_sse_periodically_reemits_unchanged_status():
    status_payload = {
        "run_id": "run-1",
        "workflow_state": WorkflowState.SEGMENT_A_RUNNING.value,
        "pending_questions_count": 0,
        "progress_percent": 10,
        "updated_at": "2026-07-28T07:00:00",
    }
    request = MagicMock()
    request.is_disconnected = AsyncMock(side_effect=[False] * 7 + [True])
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=AsyncMock())
    session_context.__aexit__ = AsyncMock(return_value=None)

    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=MagicMock(connection_id=187),
        ),
        patch(
            "knowledge_base.governance.status_service.build_run_status_payload",
            new_callable=AsyncMock,
            return_value=status_payload,
        ),
        patch(
            "routers.kb_creator.db_manager.SessionLocal",
            return_value=session_context,
        ),
        patch("routers.kb_creator.asyncio.sleep", new_callable=AsyncMock),
    ):
        response = await stream_governed_kb_run_status(
            run_id="run-1",
            request=request,
            current_user=MagicMock(company_id="COMP1"),
            db=AsyncMock(),
        )
        chunks = [chunk async for chunk in response.body_iterator]

    assert sum("event: status" in chunk for chunk in chunks) == 2
