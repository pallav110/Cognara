"""
Tests for KB HITL 3-choice + recommended answer + 'Other' path.

Tests components in isolation without pulling full sqlalchemy chain.
"""

import asyncio
import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Mock the llm_provider dependency chain before importing the module under test
_fake_llm_provider = MagicMock()
_fake_llm_provider.get_llm_lite = MagicMock()
_fake_llm_provider.get_llm = MagicMock()
sys.modules["services.llm_provider"] = _fake_llm_provider
_fake_kb_llm_provider = MagicMock()
_fake_kb_llm_provider.get_llm_lite = MagicMock()
_fake_kb_llm_provider.get_llm = MagicMock()
sys.modules["knowledge_base.utils.llm_provider"] = _fake_kb_llm_provider

from knowledge_base.governance.question_recommendation_service import (
    _deterministic_fallback,
    _evidence_priority,
    _normalize_gate1_options,
    _parse_llm_response,
    recommend_option,
)
from knowledge_base.hitl.schemas import (
    ClarificationAnswer,
    ClarificationOption,
    ClarificationQuestion,
    InputContract,
    AnswerAction,
)


def _make_question(options=None):
    if options is None:
        options = [
            ClarificationOption(option_id="users.id", label="Use users.id", value={"right_table": "users", "right_column": "id"}, evidence={"origin": "ddl"}, rank=1),
            ClarificationOption(option_id="customers.id", label="Use customers.id", value={"right_table": "customers", "right_column": "id"}, evidence={"origin": "heuristic"}, rank=2),
            ClarificationOption(option_id="employees.id", label="Use employees.id", value={"right_table": "employees", "right_column": "id"}, evidence={"origin": "llmparser"}, rank=3),
        ]
    return ClarificationQuestion(
        question_id="q_test_1",
        run_id="run_1",
        gate="join_clarification",
        round=1,
        domain="relationship",
        subject_key="rel_orders_users",
        finding_code="multiple_valid_targets",
        question_text="Which column does orders.user_id join to?",
        options=options,
        input_contract=InputContract(
            allow_option_ids=[o.option_id for o in options],
            allow_other=True,
        ),
        schema_reality={"left_table": "orders", "left_column": "user_id"},
    )


# =============================================================================
# Tests: LLM Recommendation Service
# =============================================================================


class TestRecommendOption:
    @pytest.mark.asyncio
    async def test_deterministic_fallback_when_disabled(self):
        with patch("knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATIONS_ENABLED", False):
            question = _make_question()
            result = await recommend_option(question, question.options)
            assert result["source"] == "deterministic_fallback"
            assert result["recommended_option_id"] is not None

    @pytest.mark.asyncio
    async def test_llm_success_marks_recommended(self):
        fake_llm = AsyncMock()
        fake_llm.ainvoke.return_value.content = json.dumps({
            "recommended_option_id": "customers.id",
            "confidence": 0.85,
            "reason": "Best semantic match",
        })

        with patch("knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATIONS_ENABLED", True), \
             patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=fake_llm):
            question = _make_question()
            result = await recommend_option(question, question.options)

            assert result["source"] == "lite_llm"
            assert result["recommended_option_id"] == "customers.id"
            assert result["confidence"] == 0.85

    @pytest.mark.asyncio
    async def test_invalid_llm_output_falls_back_to_deterministic(self):
        fake_llm = AsyncMock()
        fake_llm.ainvoke.return_value.content = '{"recommended_option_id": "nonexistent.id", "confidence": 0.9}'

        with patch("knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATIONS_ENABLED", True), \
             patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=fake_llm):
            question = _make_question()
            result = await recommend_option(question, question.options)

            assert result["source"] == "deterministic_fallback"
            assert result["recommended_option_id"] is not None

    @pytest.mark.asyncio
    async def test_llm_exception_falls_back(self):
        fake_llm = AsyncMock()
        fake_llm.ainvoke.side_effect = Exception("API timeout")

        with patch("knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATIONS_ENABLED", True), \
             patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=fake_llm):
            question = _make_question()
            result = await recommend_option(question, question.options)

            assert result["source"] == "deterministic_fallback"

    @pytest.mark.asyncio
    async def test_missing_evidence_skips_llm_call(self):
        fake_llm = AsyncMock()
        options = [
            ClarificationOption(
                option_id="users.id",
                label="Use users.id",
                value={"right_table": "users", "right_column": "id"},
                rank=1,
            ),
            ClarificationOption(
                option_id="customers.id",
                label="Use customers.id",
                value={"right_table": "customers", "right_column": "id"},
                rank=2,
            ),
        ]

        with patch(
            "knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATIONS_ENABLED",
            True,
        ), patch(
            "knowledge_base.utils.llm_provider.get_llm_lite",
            return_value=fake_llm,
        ):
            result = await recommend_option(_make_question(options), options)

        assert result["source"] == "deterministic_fallback"
        fake_llm.ainvoke.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_llm_timeout_falls_back(self):
        fake_llm = AsyncMock()

        async def never_returns(*_args, **_kwargs):
            await asyncio.Event().wait()

        fake_llm.ainvoke.side_effect = never_returns
        with patch(
            "knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATIONS_ENABLED",
            True,
        ), patch(
            "knowledge_base.governance.question_recommendation_service.KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS",
            0.01,
        ), patch(
            "knowledge_base.utils.llm_provider.get_llm_lite",
            return_value=fake_llm,
        ):
            result = await recommend_option(_make_question(), _make_question().options)

        assert result["source"] == "deterministic_fallback"

    @pytest.mark.asyncio
    async def test_no_options_returns_empty(self):
        question = _make_question(options=[])
        result = await recommend_option(question, [])
        assert result["recommended_option_id"] is None

    def test_parse_llm_response_valid(self):
        raw = json.dumps({"recommended_option_id": "a.b", "confidence": 0.75, "reason": "Good match"})
        result = _parse_llm_response(raw, {"a.b", "c.d"})
        assert result is not None
        assert result["recommended_option_id"] == "a.b"
        assert result["confidence"] == 0.75

    def test_parse_llm_response_confidence_clamped(self):
        raw = json.dumps({"recommended_option_id": "a.b", "confidence": 1.5, "reason": "ok"})
        result = _parse_llm_response(raw, {"a.b"})
        assert result is not None
        assert result["confidence"] == 1.0

    def test_parse_llm_response_invalid_option_id(self):
        raw = json.dumps({"recommended_option_id": "x.y", "confidence": 0.75})
        result = _parse_llm_response(raw, {"a.b", "c.d"})
        assert result is None

    def test_parse_llm_response_not_json(self):
        result = _parse_llm_response("not json at all", {"a.b"})
        assert result is None

    def test_parse_llm_response_with_code_fence(self):
        raw = '```\n{"recommended_option_id": "a.b", "confidence": 0.8, "reason": "ok"}\n```'
        result = _parse_llm_response(raw, {"a.b"})
        assert result is not None
        assert result["recommended_option_id"] == "a.b"

    def test_parse_llm_response_with_inline_code_fence(self):
        raw = '```json\n{"recommended_option_id": "a.b", "confidence": 0.8, "reason": "ok"}\n```'
        result = _parse_llm_response(raw, {"a.b"})
        assert result is not None
        assert result["recommended_option_id"] == "a.b"


# =============================================================================
# Tests: Deterministic Fallback
# =============================================================================


class TestDeterministicFallback:
    def test_picks_lowest_rank(self):
        opts = [
            ClarificationOption(option_id="c", label="C", value={}, rank=3),
            ClarificationOption(option_id="a", label="A", value={}, rank=1),
            ClarificationOption(option_id="b", label="B", value={}, rank=2),
        ]
        result = _deterministic_fallback(opts)
        assert result["recommended_option_id"] == "a"

    def test_empty_list_returns_none(self):
        result = _deterministic_fallback([])
        assert result["recommended_option_id"] is None

    def test_fallback_returns_reason(self):
        opts = [
            ClarificationOption(option_id="x", label="X", value={}, rank=1, evidence={"origin": "ddl"}),
        ]
        result = _deterministic_fallback(opts)
        assert result["recommended_option_id"] == "x"
        assert result["source"] == "deterministic_fallback"
        assert "ddl" in result["reason"]


# =============================================================================
# Tests: Schema Contract
# =============================================================================


class TestSchemaContract:
    def test_answer_action_includes_other(self):
        valid_actions = AnswerAction.__args__
        assert "other" in valid_actions
        assert "accept_recommendation" in valid_actions

    def test_answer_action_accept_recommendation_with_chosen_option(self):
        ans = ClarificationAnswer(
            question_id="q_1",
            action="accept_recommendation",
            chosen_option_id="users.id",
        )
        assert ans.action == "accept_recommendation"
        assert ans.chosen_option_id == "users.id"

    def test_clarification_option_has_recommendation_fields(self):
        opt = ClarificationOption(
            option_id="test.id",
            label="Test",
            value={"right_table": "x", "right_column": "y"},
            rank=1,
            is_recommended=True,
            recommendation_reason="Best match",
        )
        assert opt.rank == 1
        assert opt.is_recommended is True
        assert opt.recommendation_reason == "Best match"

    def test_clarification_question_has_recommendation_fields(self):
        q = ClarificationQuestion(
            question_id="q_1",
            run_id="r_1",
            gate="join_clarification",
            round=1,
            domain="relationship",
            subject_key="rel_x",
            finding_code="multiple_valid_targets",
            question_text="Test?",
            options=[],
            input_contract=InputContract(allow_option_ids=[]),
            recommended_option_id="opt_1",
            recommendation_source="lite_llm",
            recommendation_confidence=0.85,
            recommendation_reason="Best match",
        )
        assert q.recommended_option_id == "opt_1"
        assert q.recommendation_source == "lite_llm"
        assert q.recommendation_confidence == 0.85
        assert q.recommendation_reason == "Best match"

    def test_input_contract_has_other_fields(self):
        ic = InputContract(
            allow_option_ids=["a", "b"],
            allow_other=True,
            other_input_type="textarea",
            other_max_length=2000,
        )
        assert ic.allow_other is True
        assert ic.other_input_type == "textarea"
        assert ic.other_max_length == 2000

    def test_clarification_answer_has_other_text(self):
        ans = ClarificationAnswer(
            question_id="q_1",
            action="other",
            other_text="Custom answer here",
        )
        assert ans.action == "other"
        assert ans.other_text == "Custom answer here"
        assert ans.chosen_option_id is None

    def test_clarification_answer_other_rejects_extra_fields(self):
        with pytest.raises(Exception):
            ClarificationAnswer(
                question_id="q_1",
                action="other",
                other_text="test",
                unknown_field="bad",
            )

    def test_answer_action_select_with_chosen_option(self):
        ans = ClarificationAnswer(
            question_id="q_1",
            action="select",
            chosen_option_id="users.id",
        )
        assert ans.action == "select"
        assert ans.chosen_option_id == "users.id"


# =============================================================================
# Tests: 3-Choice Normalizer from question_service
# =============================================================================


class TestNormalizeGate1Options:
    """Test the normalizer logic directly from question_recommendation_service."""

    def test_evidence_based_sorting(self):
        """Verify DDL FK comes first, document claim last."""
        finding = {
            "options": [
                {"option_id": "empid", "value": {"right_table": "e", "right_column": "id"}, "evidence": {"origin": "llmparser"}},
                {"option_id": "custid", "value": {"right_table": "c", "right_column": "id"}, "evidence": {"origin": "ddl", "edge_type": "DIRECT_FK"}},
                {"option_id": "shipid", "value": {"right_table": "s", "right_column": "id"}, "evidence": {"origin": "document_claim"}},
            ]
        }
        result = _normalize_gate1_options(finding, finding["options"])
        assert len(result) == 3
        assert result[0]["option_id"] == "custid"  # DDL FK
        assert result[1]["option_id"] == "empid"    # LLM
        assert result[2]["option_id"] == "shipid"   # Document claim

    def test_fills_to_exactly_3(self):
        finding = {
            "options": [
                {"option_id": "a", "value": {"right_table": "x", "right_column": "y"}, "evidence": {"origin": "heuristic"}},
            ]
        }
        result = _normalize_gate1_options(finding, finding["options"])
        assert len(result) == 3
        assert result[0]["option_id"] == "a"
        assert result[1]["option_id"] in ("reject_proposal", "needs_review", "use_existing_proposal")
        assert result[2]["option_id"] in ("reject_proposal", "needs_review", "use_existing_proposal")
        assert result[1]["option_id"] != result[2]["option_id"]

    def test_rank_assigned(self):
        finding = {
            "options": [
                {"option_id": "a", "value": {"right_table": "x", "right_column": "y"}, "evidence": {"origin": "heuristic"}},
                {"option_id": "b", "value": {"right_table": "x", "right_column": "z"}, "evidence": {"origin": "llmparser"}},
            ]
        }
        result = _normalize_gate1_options(finding, finding["options"])
        for i, opt in enumerate(result):
            assert opt["_rank"] == i + 1

    def test_ddl_fk_is_highest_priority(self):
        ddl_opt = {"evidence": {"origin": "ddl", "edge_type": "DIRECT_FK"}}
        heuristic_opt = {"evidence": {"origin": "heuristic"}}
        assert _evidence_priority(ddl_opt) < _evidence_priority(heuristic_opt)

    def test_inferred_with_pk_beats_plain(self):
        pk_opt = {"evidence": {"origin": "heuristic", "edge_type": "INFERRED"}, "value": {"is_primary_key": True}}
        plain_opt = {"evidence": {"origin": "heuristic", "edge_type": "INFERRED"}}
        assert _evidence_priority(pk_opt) < _evidence_priority(plain_opt)

    def test_no_evidence_is_lowest(self):
        opt = {}
        assert _evidence_priority(opt) == (5, 0, "", "")

    def test_empty_options_returns_all_fallbacks(self):
        result = _normalize_gate1_options({}, [])
        assert len(result) == 3
        assert result[0]["option_id"] == "reject_proposal"
        assert result[1]["option_id"] == "needs_review"
        assert result[2]["option_id"] == "use_existing_proposal"


# =============================================================================
# Tests: Pending API Parsed Response
# =============================================================================


class TestPendingApiParsedResponse:
    """Test the shape of the parsed response returned by GET /hitl/pending."""

    def test_parsed_response_has_all_expected_fields(self):
        question = _make_question()
        question.recommended_option_id = "users.id"
        question.recommendation_source = "lite_llm"
        question.recommendation_confidence = 0.85
        question.recommendation_reason = "Best match"
        for opt in question.options:
            opt.is_recommended = (opt.option_id == "users.id")

        qd = question.model_dump()
        ic = qd.get("input_contract") or {}
        parsed_options = []
        for opt in (qd.get("options") or []):
            parsed_options.append({
                "option_id": opt.get("option_id"),
                "label": opt.get("label"),
                "is_recommended": opt.get("is_recommended", False),
                "recommendation_reason": opt.get("recommendation_reason"),
            })
        parsed = {
            "question_id": qd.get("question_id"),
            "question_text": qd.get("question_text"),
            "finding_code": qd.get("finding_code"),
            "recommended_option_id": qd.get("recommended_option_id"),
            "recommendation_source": qd.get("recommendation_source"),
            "recommendation_confidence": qd.get("recommendation_confidence"),
            "recommendation_reason": qd.get("recommendation_reason"),
            "options": parsed_options,
            "other": {
                "enabled": ic.get("allow_other", True),
                "label": "Other",
                "input_type": ic.get("other_input_type", "text"),
                "max_length": ic.get("other_max_length", 1000),
            },
        }

        assert parsed["question_id"] == "q_test_1"
        assert parsed["question_text"] == "Which column does orders.user_id join to?"
        assert parsed["finding_code"] == "multiple_valid_targets"
        assert parsed["recommended_option_id"] == "users.id"
        assert parsed["recommendation_source"] == "lite_llm"
        assert parsed["recommendation_confidence"] == 0.85
        assert parsed["recommendation_reason"] == "Best match"

        assert len(parsed["options"]) == 3
        recommended_opts = [o for o in parsed["options"] if o["is_recommended"]]
        assert len(recommended_opts) == 1
        assert recommended_opts[0]["option_id"] == "users.id"

        assert parsed["other"]["enabled"] is True
        assert parsed["other"]["label"] == "Other"
        assert parsed["other"]["input_type"] == "text"
        assert parsed["other"]["max_length"] == 1000

    def test_parsed_response_still_has_raw_payload_json(self):
        """Simulate the actual route behavior: payload_json kept alongside parsed_question."""
        question = _make_question()
        raw_json = question.model_dump_json()
        parsed_qd = question.model_dump()
        ic = parsed_qd.get("input_contract") or {}
        parsed = {
            "question_id": parsed_qd.get("question_id"),
            "question_text": parsed_qd.get("question_text"),
            "options": [{"option_id": o.get("option_id"), "label": o.get("label"), "is_recommended": o.get("is_recommended")} for o in (parsed_qd.get("options") or [])],
            "other": {"enabled": ic.get("allow_other", True), "label": "Other", "input_type": ic.get("other_input_type", "text"), "max_length": ic.get("other_max_length", 1000)},
        }

        entry = {
            "payload_json": raw_json,
            "parsed_question": parsed,
        }

        assert isinstance(entry["payload_json"], str)
        assert json.loads(entry["payload_json"])["question_id"] == "q_test_1"
        assert entry["parsed_question"]["question_id"] == "q_test_1"
        assert entry["parsed_question"]["other"]["enabled"] is True
        assert len(entry["parsed_question"]["options"]) == 3
