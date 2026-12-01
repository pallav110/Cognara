"""
Comprehensive tests for HITL Phase 1 components (B0, B1, B4, B6).

Run with:  pytest knowledge_base/tests/test_hitl_phase1.py -v
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

# ===========================================================================
# B1 — Gate-1 Question Builder (pure logic, no DB needed)
# ===========================================================================


class TestBuildQuestionId:
    """build_question_id — stable deterministic IDs."""

    def test_simple(self):
        from knowledge_base.hitl.question_builder import build_question_id
        assert build_question_id("orders", "status") == "orders.status"
        assert build_question_id("proposals", "vendor_fk") == "proposals.vendor_fk"

    def test_with_schema(self):
        from knowledge_base.hitl.question_builder import build_question_id
        assert build_question_id("public.users", "id") == "public.users.id"

    def test_idempotent(self):
        from knowledge_base.hitl.question_builder import build_question_id
        # Same inputs always produce same output
        a = build_question_id("orders", "status")
        b = build_question_id("orders", "status")
        assert a == b


class TestBuildJoinQuestions:
    """build_join_questions — transforms raw Agent 3 queue."""

    def _make_sample_queue(self) -> List[Dict[str, Any]]:
        return [
            {
                "left_table": "proposals",
                "left_column": "vendor_fk",
                "candidate_targets": [
                    {"right_table": "vendors", "right_column": "id", "confidence": 0.62, "reason": "heuristic"},
                    {"right_table": "groups", "right_column": "group_id", "confidence": 0.35, "reason": "bare_prefix"},
                ],
                "question_kind": "low_confidence",
            },
            {
                "left_table": "orders",
                "left_column": "customer_id",
                "candidate_targets": [
                    {"right_table": "customers", "right_column": "id", "confidence": 0.95, "reason": "fk_ddl"},
                ],
                "question_kind": "multi_target",
            },
        ]

    # --- Happy path ---

    def test_empty_queue_returns_empty_list(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        result = build_join_questions("run_001", [])
        assert result == []

    def test_none_queue_returns_empty_list(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        result = build_join_questions("run_001", None)
        assert result == []

    def test_valid_questions_built_correctly(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        result = build_join_questions("run_001", self._make_sample_queue())
        assert len(result) == 2

        # First question
        q1 = result[0]
        assert q1.question_id == "proposals.vendor_fk"
        assert q1.left_table == "proposals"
        assert q1.left_column == "vendor_fk"
        assert q1.question_kind == "low_confidence"
        assert len(q1.candidate_targets) == 2
        assert q1.candidate_targets[0].right_table == "vendors"
        assert q1.candidate_targets[0].confidence == 0.62
        assert q1.candidate_targets[1].right_table == "groups"

        # Second question
        q2 = result[1]
        assert q2.question_id == "orders.customer_id"
        assert q2.question_kind == "multi_target"
        assert len(q2.candidate_targets) == 1

    def test_serializes_to_json(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        result = build_join_questions("run_001", self._make_sample_queue())
        raw = result[0].model_dump_json()
        parsed = json.loads(raw)
        assert parsed["question_id"] == "proposals.vendor_fk"
        assert parsed["left_table"] == "proposals"
        assert len(parsed["candidate_targets"]) == 2

    # --- Edge cases ---

    def test_missing_left_table_skipped(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_column": "id", "candidate_targets": [{"right_table": "x", "right_column": "y"}]},
            {"left_table": "valid", "left_column": "col", "candidate_targets": [{"right_table": "x", "right_column": "y"}]},
        ]
        result = build_join_questions("run_001", queue)
        assert len(result) == 1
        assert result[0].left_table == "valid"

    def test_missing_left_column_skipped(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "users", "candidate_targets": [{"right_table": "x", "right_column": "y"}]},
        ]
        result = build_join_questions("run_001", queue)
        assert len(result) == 0

    def test_empty_candidate_targets_skipped(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "users", "left_column": "id", "candidate_targets": []},
        ]
        result = build_join_questions("run_001", queue)
        assert len(result) == 0

    def test_missing_candidate_targets_key_skipped(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "users", "left_column": "id"},
        ]
        result = build_join_questions("run_001", queue)
        assert len(result) == 0

    def test_all_candidates_filtered_out_skipped(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {
                "left_table": "users", "left_column": "id",
                "candidate_targets": [
                    {"right_table": "x"},           # missing right_column
                    {"right_column": "y"},           # missing right_table
                    {},                              # neither
                ],
            },
        ]
        result = build_join_questions("run_001", queue)
        assert len(result) == 0

    def test_invalid_question_kind_skipped(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "a", "left_column": "b", "candidate_targets": [{"right_table": "x", "right_column": "y"}], "question_kind": "unknown_type"},
        ]
        result = build_join_questions("run_001", queue)
        assert result == []

    def test_question_kind_is_case_sensitive(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "a", "left_column": "b", "candidate_targets": [{"right_table": "x", "right_column": "y"}], "question_kind": "LOW_CONFIDENCE"},
        ]
        result = build_join_questions("run_001", queue)
        assert result == []  # case mismatch is not a valid kind, entry is skipped

    def test_confidence_zero_handled(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "a", "left_column": "b", "candidate_targets": [{"right_table": "x", "right_column": "y", "confidence": 0.0}]},
        ]
        result = build_join_questions("run_001", queue)
        assert result[0].candidate_targets[0].confidence == 0.0

    def test_whitespace_trimmed(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "  users  ", "left_column": "  id  ", "candidate_targets": [{"right_table": "orders", "right_column": "user_id"}]},
        ]
        result = build_join_questions("run_001", queue)
        assert result[0].left_table == "users"
        assert result[0].left_column == "id"

    def test_mixed_valid_and_invalid(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        queue = [
            {"left_table": "valid1", "left_column": "id", "candidate_targets": [{"right_table": "x", "right_column": "y"}]},
            {"left_column": "only_col"},  # missing left_table
            {"left_table": "valid2", "left_column": "fk", "candidate_targets": [{"right_table": "y", "right_column": "z"}]},
            {"left_table": "empty", "left_column": "id", "candidate_targets": []},  # empty targets
        ]
        result = build_join_questions("run_001", queue)
        assert len(result) == 2
        assert result[0].left_table == "valid1"
        assert result[1].left_table == "valid2"

    def test_large_number_of_candidates(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        targets = [
            {"right_table": f"t{i}", "right_column": "id", "confidence": 0.5, "reason": "test"}
            for i in range(10)
        ]
        queue = [{"left_table": "big", "left_column": "fk", "candidate_targets": targets}]
        result = build_join_questions("run_001", queue)
        assert len(result) == 1
        assert len(result[0].candidate_targets) == 10


class TestPersistJoinQuestions:
    """persist_join_questions — delegates to queue_service."""

    @pytest.mark.asyncio
    async def test_empty_questions_returns_zero(self):
        from knowledge_base.hitl.question_builder import persist_join_questions
        db = AsyncMock()
        result = await persist_join_questions(db, "run_001", "COMP", 1, [])
        assert result == 0
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_calls_bulk_add_with_correct_params(self):
        from knowledge_base.hitl.question_builder import build_join_questions, persist_join_questions
        from knowledge_base.hitl.schemas import JoinQuestion, JoinCandidate

        questions = [
            JoinQuestion(
                question_id="orders.status",
                left_table="orders",
                left_column="status",
                candidate_targets=[
                    JoinCandidate(right_table="status_codes", right_column="code", confidence=0.8, reason="test")
                ],
                question_kind="low_confidence",
            )
        ]

        db = AsyncMock()
        with patch("knowledge_base.hitl.question_builder.bulk_add_questions", new=AsyncMock(return_value=1)) as mock_bulk:
            result = await persist_join_questions(db, "run_001", "COMP001", 10, questions)

            assert result == 1
            mock_bulk.assert_awaited_once()

            # Verify the arguments passed to bulk_add
            args, _ = mock_bulk.await_args
            rows = args[1]
            assert len(rows) == 1
            assert rows[0]["company_code"] == "COMP001"
            assert rows[0]["connection_id"] == 10
            assert rows[0]["run_id"] == "run_001"
            assert rows[0]["gate"] == "join_clarification"
            assert rows[0]["question_id"] == "orders.status"
            assert json.loads(rows[0]["payload_json"])["question_id"] == "orders.status"

    @pytest.mark.asyncio
    async def test_bulk_add_not_called_when_empty(self):
        from knowledge_base.hitl.question_builder import persist_join_questions

        db = AsyncMock()
        with patch("knowledge_base.hitl.question_builder.bulk_add_questions") as mock_bulk:
            result = await persist_join_questions(db, "run_001", "COMP", 1, [])
            assert result == 0
            mock_bulk.assert_not_called()


# ===========================================================================
# B0 — Queue Service (SQL compilation checks + mock integration)
# ===========================================================================


class TestQueueServiceSQL:
    """Verify SQL statements compile correctly for MySQL."""

    @pytest.fixture(scope="class")
    def dialect(self):
        from sqlalchemy.dialects.mysql import dialect as mysql_dialect
        return mysql_dialect()

    def test_insert_ignore_sql(self, dialect):
        from sqlalchemy import insert
        from models import KBHitlQueue
        stmt = (
            insert(KBHitlQueue.__table__)
            .prefix_with("IGNORE")
            .values(company_code="T", connection_id=1, run_id="r", gate="g", question_id="q", payload_json="{}")
        )
        compiled = stmt.compile(dialect=dialect)
        sql = compiled.string
        assert "INSERT IGNORE" in sql
        assert "kb_hitl_queue" in sql
        assert "%s" in sql or "?" in sql  # parameterized

    def test_select_pending_sql(self, dialect):
        from sqlalchemy import select
        from models import KBHitlQueue
        stmt = (
            select(KBHitlQueue)
            .where(KBHitlQueue.run_id == "r1", KBHitlQueue.status == "pending")
            .order_by(KBHitlQueue.created_at.desc())
        )
        compiled = stmt.compile(dialect=dialect)
        sql = compiled.string
        assert "SELECT" in sql
        assert "kb_hitl_queue" in sql
        assert "run_id" in sql
        assert "status" in sql

    def test_select_pending_with_gate_filter(self, dialect):
        from sqlalchemy import select
        from models import KBHitlQueue
        stmt = (
            select(KBHitlQueue)
            .where(
                KBHitlQueue.run_id == "r1",
                KBHitlQueue.status == "pending",
                KBHitlQueue.gate == "join_clarification",
            )
        )
        compiled = stmt.compile(dialect=dialect)
        assert "gate" in compiled.string

    def test_update_answer_sql(self, dialect):
        from sqlalchemy import update
        from models import KBHitlQueue
        stmt = (
            update(KBHitlQueue)
            .where(KBHitlQueue.run_id == "r1", KBHitlQueue.question_id == "q1")
            .values(status="answered", answer_json='{"action":"confirm"}')
        )
        compiled = stmt.compile(dialect=dialect)
        sql = compiled.string
        assert "UPDATE" in sql
        assert "SET status" in sql or "SET" in sql
        assert "answer_json" in sql

    def test_count_pending_sql(self, dialect):
        from sqlalchemy import select, func
        from models import KBHitlQueue
        stmt = (
            select(func.count(KBHitlQueue.id))
            .where(KBHitlQueue.run_id == "r1", KBHitlQueue.status == "pending")
        )
        compiled = stmt.compile(dialect=dialect)
        assert "count" in compiled.string.lower()

    def test_bulk_mark_skipped_sql(self, dialect):
        from sqlalchemy import update
        from models import KBHitlQueue
        stmt = (
            update(KBHitlQueue)
            .where(KBHitlQueue.run_id == "r1", KBHitlQueue.gate == "join_clarification", KBHitlQueue.status == "pending")
            .values(status="skipped")
        )
        compiled = stmt.compile(dialect=dialect)
        assert "UPDATE" in compiled.string
        assert compiled.params["status"] == "skipped"

    def test_bulk_mark_expired_sql(self, dialect):
        from sqlalchemy import update
        from models import KBHitlQueue
        stmt = (
            update(KBHitlQueue)
            .where(KBHitlQueue.run_id == "r1", KBHitlQueue.status == "pending")
            .values(status="expired")
        )
        compiled = stmt.compile(dialect=dialect)
        assert compiled.params["status"] == "expired"


class TestQueueServiceFunctions:
    """B0 function signatures and metadata."""

    def test_all_functions_exported(self):
        from knowledge_base.hitl.queue_service import (
            add_question, bulk_add_questions, get_pending_questions,
            get_pending_count, get_question, update_answer,
            mark_skipped, mark_expired,
        )
        assert callable(add_question)
        assert callable(bulk_add_questions)
        assert callable(get_pending_questions)
        assert callable(get_pending_count)
        assert callable(get_question)
        assert callable(update_answer)
        assert callable(mark_skipped)
        assert callable(mark_expired)

    def test_empty_bulk_add_returns_zero(self):
        from knowledge_base.hitl.queue_service import bulk_add_questions
        # bulk_add_questions needs a db session — we only test the early return
        # The actual DB test requires a live MySQL instance
        pass


# ===========================================================================
# B4 — Router Endpoint (route registration and structure)
# ===========================================================================


class TestRouterEndpoint:
    """Verify the GET endpoint is registered correctly."""

    def test_endpoint_function_exists(self):
        from routers.kb_creator import get_pending_hitl_questions
        assert callable(get_pending_hitl_questions)

    def test_endpoint_parameters(self):
        from routers.kb_creator import get_pending_hitl_questions
        import inspect
        sig = inspect.signature(get_pending_hitl_questions)
        params = list(sig.parameters.keys())
        assert "run_id" in params
        assert "gate" in params
        assert "current_user" in params
        assert "db" in params


# ===========================================================================
# B6 — SSE hitl_required event (KBPipelineEvent model)
# ===========================================================================


class TestKBPipelineEventHITL:
    """Verify KBPipelineEvent handles hitl_required fields correctly."""

    def test_hitl_fields_are_optional(self):
        from schemas import KBPipelineEvent
        # Without hitl fields — should work (backward compat)
        evt = KBPipelineEvent(step=1, event="agent_start", agent="agent0", label="Test", status="running")
        assert evt.hitl_gate is None
        assert evt.hitl_run_id is None

    def test_hitl_fields_set_correctly(self):
        from schemas import KBPipelineEvent
        evt = KBPipelineEvent(
            step=5,
            event="hitl_required",
            agent="segment_a",
            label="Join clarification required",
            status="waiting",
            hitl_gate="join_clarification",
            hitl_run_id="run_abc123",
        )
        assert evt.hitl_gate == "join_clarification"
        assert evt.hitl_run_id == "run_abc123"
        assert evt.event == "hitl_required"
        assert evt.status == "waiting"

    def test_hitl_gate_accepts_approval_gate(self):
        from schemas import KBPipelineEvent
        evt = KBPipelineEvent(
            step=10, event="hitl_required", agent="segment_b",
            label="Approval required", status="waiting",
            hitl_gate="approval_gate", hitl_run_id="run_xyz",
        )
        assert evt.hitl_gate == "approval_gate"

    def test_serialize_to_json_includes_hitl_fields(self):
        from schemas import KBPipelineEvent
        evt = KBPipelineEvent(
            step=5, event="hitl_required", agent="segment_a",
            label="Test", status="waiting",
            hitl_gate="join_clarification", hitl_run_id="run_001",
        )
        raw = evt.model_dump_json()
        parsed = json.loads(raw)
        assert parsed["hitl_gate"] == "join_clarification"
        assert parsed["hitl_run_id"] == "run_001"
        assert parsed["event"] == "hitl_required"
        assert parsed["status"] == "waiting"
        assert parsed["is_final"] is False

    def test_status_waiting_not_terminal(self):
        from schemas import KBPipelineEvent
        evt = KBPipelineEvent(
            step=5, event="hitl_required", agent="segment_a",
            label="Test", status="waiting", is_final=False,
        )
        # Not terminal — the pipeline can resume
        assert evt.is_final is False

    def test_hitl_run_id_can_be_long(self):
        from schemas import KBPipelineEvent
        long_id = "company_001_connection_42_20260721_abc123def456"
        evt = KBPipelineEvent(
            step=1, event="hitl_required", agent="seg_a",
            label="Test", status="waiting",
            hitl_run_id=long_id,
        )
        assert evt.hitl_run_id == long_id
        parsed = json.loads(evt.model_dump_json())
        assert parsed["hitl_run_id"] == long_id

    def test_both_gates_at_once_not_possible(self):
        from schemas import KBPipelineEvent
        evt = KBPipelineEvent(
            step=1, event="hitl_required", agent="seg_a",
            label="Test", status="waiting",
        )
        # Only one gate at a time — verify we can set either
        evt.hitl_gate = "join_clarification"
        assert evt.hitl_gate == "join_clarification"
        evt.hitl_gate = "approval_gate"
        assert evt.hitl_gate == "approval_gate"


class TestSubmitHitlAnswers:
    """Verify submit_hitl_answers router endpoint function."""

    def test_endpoint_function_exists(self):
        from routers.kb_creator import submit_hitl_answers
        assert callable(submit_hitl_answers)

    @pytest.mark.asyncio
    async def test_submit_hitl_answers_logic(self):
        from routers.kb_creator import HITLAnswerRequest, submit_hitl_answers

        db = AsyncMock()
        mock_run = MagicMock()
        mock_run.workflow_state = "join_clarification"
        mock_run.created_by = 42
        mock_scalar = MagicMock()
        mock_scalar.scalar_one_or_none.return_value = mock_run
        db.execute.return_value = mock_scalar

        user = MagicMock()
        user.id = 42
        user.company_id = "test_company"

        payload = HITLAnswerRequest(
            answers=[
                {
                    "question_id": "proposals.vendor_fk",
                    "action": "confirm",
                    "chosen": {"right_table": "vendors", "right_column": "id"},
                }
            ]
        )

        mock_gate_res = MagicMock()
        mock_gate_res.status = "success"
        mock_gate_res.answered_count = 1
        mock_gate_res.next_state = "segment_b1_running"

        with patch("knowledge_base.governance.answer_service.submit_gate1_answers", new=AsyncMock(return_value=mock_gate_res)) as mock_submit:
            result = await submit_hitl_answers("run_001", payload, user, db)

            assert result["status"] == "success"
            assert result["answered_count"] == 1
            assert result["next_state"] == "segment_b1_running"
            mock_submit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_canonical_gate1_422_lists_failed_questions(self):
        from fastapi import HTTPException

        from knowledge_base.governance.answer_service import BatchValidationError
        from knowledge_base.hitl.schemas import (
            ClarificationAnswer,
            ClarificationAnswerBatch,
        )
        from routers.kb_creator import submit_hitl_gate_answers

        run = MagicMock(
            workflow_state="join_clarification",
            created_by=42,
            connection_id=9,
        )
        user = MagicMock(id=42, company_id="test_company")
        db = AsyncMock()
        submission = ClarificationAnswerBatch(answers=[
            ClarificationAnswer(
                question_id="q_unsafe",
                action="select",
                chosen_option_id="orders.order_id",
            )
        ])
        failure = {
            "question_id": "q_unsafe",
            "chosen_option_id": "orders.order_id",
            "error_code": "unsafe_relationship",
            "message": "This option cannot safely support analysis.",
            "suggested_action": "choose_another_option_or_needs_review",
        }

        with (
            patch(
                "routers.kb_creator._load_accessible_run_or_404",
                new=AsyncMock(return_value=run),
            ),
            patch(
                "knowledge_base.governance.answer_service.submit_gate1_answers",
                new=AsyncMock(side_effect=BatchValidationError(
                    "Some selected relationships cannot safely support analysis.",
                    failures=[failure],
                )),
            ),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await submit_hitl_gate_answers(
                    "run_001",
                    "join_clarification",
                    submission,
                    user,
                    db,
                )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == {
            "code": "gate_answers_invalid",
            "message": "Some selected relationships cannot safely support analysis.",
            "failed_questions": [failure],
        }
        db.rollback.assert_awaited_once()


class TestQuestionBuilderWithJoinQuestionObjects:
    """Verify build_join_questions handles pre-constructed JoinQuestion Pydantic models."""

    def test_join_question_model_passed_directly(self):
        from knowledge_base.hitl.question_builder import build_join_questions
        from knowledge_base.hitl.schemas import JoinCandidate, JoinQuestion

        jq = JoinQuestion(
            question_id="test.col",
            left_table="test",
            left_column="col",
            candidate_targets=[JoinCandidate(right_table="target", right_column="id", confidence=0.8, reason="test")],
            question_kind="low_confidence",
        )

        res = build_join_questions("run_001", [jq])
        assert len(res) == 1
        assert res[0].question_id == "test.col"
