"""Planner clarification flow tests.

Phase 1: pure helper functions (no LLM, no Qdrant, no DB).
Phase 2: pending-state clarification pattern (mocked LLM/KB).
Phase 3: pending-state plan preview pattern (mocked LLM/KB).
Phase 5: decision preservation — prior answers reach synthesis and phase3 override.
"""
import pytest
from unittest.mock import AsyncMock, patch
from nlsql.supervisor.planner import (
    _existing_question_signatures,
    _plan_fingerprint,
    _question_signature,
    _sanitize_planner_clarifications,
    _is_false_datasource_clarification,
)


@pytest.fixture(autouse=True)
def _no_intent_enriched_events():
    """intent_refresh emits adhoc events that need a run context; stub them for tests."""
    with patch("nlsql.intent_refresh.adispatch_custom_event", new=AsyncMock()):
        yield


class TestQuestionSignature:
    def test_lowercases(self):
        assert _question_signature("Gross or Net Revenue?") == "gross or net revenue?"

    def test_normalizes_internal_whitespace(self):
        assert _question_signature("gross  or  net") == "gross or net"

    def test_strips_leading_trailing_whitespace(self):
        assert _question_signature("  gross or net  ") == "gross or net"

    def test_empty_string(self):
        assert _question_signature("") == ""

    def test_none_coerced_to_empty(self):
        assert _question_signature(None) == ""

    def test_idempotent(self):
        q = "Do you mean gross revenue or net revenue?"
        assert _question_signature(q) == _question_signature(q)

    def test_different_questions_produce_different_signatures(self):
        assert _question_signature("which region?") != _question_signature("which metric?")


class TestSanitizePlannerClarifications:
    def test_drops_false_datasource_question_when_tables_grounded(self):
        bogus = (
            "No usable data source is currently available in the grounded context; "
            "please provide or connect a source containing sales and customer information."
        )
        assert _is_false_datasource_clarification(bogus, ["orders", "customers"]) is True
        cleaned = _sanitize_planner_clarifications(
            [bogus, "Do you mean gross or net revenue?"],
            query="Which customers have the highest sales?",
            grounded_tables=["orders"],
            kb_degraded=True,
        )
        assert cleaned == ["Do you mean gross or net revenue?"]

    def test_drops_time_period_and_top_n_defaults(self):
        question = (
            "What time period should I use, and how many top customers would you like to see?"
        )
        cleaned = _sanitize_planner_clarifications(
            [question],
            query="Which customers have the highest sales?",
            grounded_tables=["orders", "customers"],
            kb_degraded=False,
        )
        assert cleaned == []

    def test_limits_to_one_question_per_turn(self):
        cleaned = _sanitize_planner_clarifications(
            ["Which region?", "Which metric?", "Which period?"],
            query="show total revenue",
            grounded_tables=["orders"],
            kb_degraded=False,
        )
        assert cleaned == ["Which region?"]

    def test_kb_degraded_with_only_bogus_question_returns_empty(self):
        bogus = "No usable data source is currently available; please connect a source."
        cleaned = _sanitize_planner_clarifications(
            [bogus],
            query="Which customers have the highest sales?",
            grounded_tables=["orders"],
            kb_degraded=True,
        )
        assert cleaned == []


class TestExistingQuestionSignatures:
    def test_extracts_from_dict_records(self):
        asked = [
            {"signature": "gross or net revenue", "question": "Gross or net?", "answer": None},
            {"signature": "which region", "question": "Which region?", "answer": "EMEA"},
        ]
        assert _existing_question_signatures(asked) == {"gross or net revenue", "which region"}

    def test_handles_legacy_string_items(self):
        asked = ["gross or net revenue", "which region"]
        assert _existing_question_signatures(asked) == {"gross or net revenue", "which region"}

    def test_mixed_dict_and_string(self):
        asked = [
            {"signature": "gross or net", "question": "Gross or net?", "answer": "gross"},
            "which region",
        ]
        assert _existing_question_signatures(asked) == {"gross or net", "which region"}

    def test_empty_list(self):
        assert _existing_question_signatures([]) == set()

    def test_none_returns_empty_set(self):
        assert _existing_question_signatures(None) == set()

    def test_dict_without_signature_key_is_skipped(self):
        asked = [{"question": "something?", "answer": None}]
        assert _existing_question_signatures(asked) == set()

    def test_returns_set_not_list(self):
        asked = [{"signature": "foo", "question": "foo?", "answer": None}]
        result = _existing_question_signatures(asked)
        assert isinstance(result, set)


class TestPlanFingerprint:
    def _plan(self):
        return {
            "subcomponents": ["sum revenue", "group by region"],
            "join_strategy": "orders join customers on customer_id",
            "aggregation": "sum",
            "is_multi_step": False,
        }

    def _checklist(self):
        return [{"step": 1, "objective": "sum revenue", "required_context": ["orders schema"], "sql_hint": "SUM(amount)"}]

    def _tables(self):
        return ["orders", "customers"]

    def _joins(self):
        return [{"from_table": "orders", "from_col": "customer_id", "to_table": "customers", "to_col": "id"}]

    def _notes(self):
        return []

    def test_same_inputs_produce_same_fingerprint(self):
        fp1 = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), self._joins(), self._notes())
        fp2 = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), self._joins(), self._notes())
        assert fp1 == fp2

    def test_stable_for_reordered_dict_keys(self):
        plan_a = {
            "aggregation": "sum",
            "is_multi_step": False,
            "join_strategy": "orders join customers on customer_id",
            "subcomponents": ["sum revenue", "group by region"],
        }
        plan_b = {
            "subcomponents": ["sum revenue", "group by region"],
            "join_strategy": "orders join customers on customer_id",
            "aggregation": "sum",
            "is_multi_step": False,
        }
        fp_a = _plan_fingerprint(plan_a, self._checklist(), self._tables(), self._joins(), self._notes())
        fp_b = _plan_fingerprint(plan_b, self._checklist(), self._tables(), self._joins(), self._notes())
        assert fp_a == fp_b

    def test_changes_when_aggregation_changes(self):
        fp1 = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), self._joins(), self._notes())
        fp2 = _plan_fingerprint({**self._plan(), "aggregation": "count"}, self._checklist(), self._tables(), self._joins(), self._notes())
        assert fp1 != fp2

    def test_changes_when_tables_change(self):
        fp1 = _plan_fingerprint(self._plan(), self._checklist(), ["orders", "customers"], self._joins(), self._notes())
        fp2 = _plan_fingerprint(self._plan(), self._checklist(), ["orders"], self._joins(), self._notes())
        assert fp1 != fp2

    def test_changes_when_checklist_objective_changes(self):
        checklist_alt = [{"step": 1, "objective": "count users", "required_context": ["users schema"], "sql_hint": "COUNT(*)"}]
        fp1 = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), self._joins(), self._notes())
        fp2 = _plan_fingerprint(self._plan(), checklist_alt, self._tables(), self._joins(), self._notes())
        assert fp1 != fp2

    def test_changes_when_join_conditions_change(self):
        joins_alt = [{"from_table": "orders", "from_col": "user_id", "to_table": "users", "to_col": "id"}]
        fp1 = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), self._joins(), self._notes())
        fp2 = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), joins_alt, self._notes())
        assert fp1 != fp2

    def test_set_in_plan_normalizes_to_sorted_list(self):
        plan_with_set = {**self._plan(), "retrieval_targets": {"metric B", "metric A"}}
        plan_with_sorted_list = {**self._plan(), "retrieval_targets": ["metric A", "metric B"]}
        fp_set = _plan_fingerprint(plan_with_set, self._checklist(), self._tables(), self._joins(), self._notes())
        fp_list = _plan_fingerprint(plan_with_sorted_list, self._checklist(), self._tables(), self._joins(), self._notes())
        assert fp_set == fp_list

    def test_list_order_matters(self):
        fp1 = _plan_fingerprint(self._plan(), self._checklist(), ["orders", "customers"], self._joins(), self._notes())
        fp2 = _plan_fingerprint(self._plan(), self._checklist(), ["customers", "orders"], self._joins(), self._notes())
        assert fp1 != fp2

    def test_returns_16_char_hex_string(self):
        fp = _plan_fingerprint(self._plan(), self._checklist(), self._tables(), self._joins(), self._notes())
        assert isinstance(fp, str)
        assert len(fp) == 16
        assert all(c in "0123456789abcdef" for c in fp)


# ── Phase 2: pending-state clarification node tests ──────────────────────────

def _make_plan(clarification_questions=None):
    """Return (investigation_plan_dict, execution_checklist) as _synthesize_plan would."""
    plan = {
        "subcomponents": ["sum revenue"],
        "join_strategy": "orders only",
        "retrieval_targets": [],
        "aggregation": "sum",
        "is_multi_step": False,
        "clarification_questions": clarification_questions or [],
    }
    checklist = [{"step": 1, "objective": "sum revenue", "required_context": [], "sql_hint": "SUM(amount)"}]
    return plan, checklist


def _base_state(**overrides):
    state = {
        "query": "show total revenue",
        "structured_intent": {"complexity": "medium", "metric": "revenue"},
        "company_code": "TEST",
        "connection_id": "c1",
        "grounded_tables": ["orders"],
        "join_conditions": [],
        "column_context": {},
        "hints": {},
        "transformed_queries": {},
        "feedback_rules": [],
        "planner_clarification_count": 0,
        "planner_clarification_notes": [],
        "planner_asked_questions": [],
    }
    state.update(overrides)
    return state


class TestPlannerPendingClarification:
    """Phase 2 — pending-state clarification pattern."""

    @pytest.mark.asyncio
    async def test_synthesis_pass_stores_pending_no_interrupt(self):
        """Synthesis with new questions stores planner_pending_clarification and never calls interrupt."""
        plan, checklist = _make_plan(["Gross or net revenue?"])
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock, return_value=(plan, checklist)),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt") as mock_interrupt,
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(_base_state())

        mock_interrupt.assert_not_called()
        assert result["plan_approved"] is False
        pend = result.get("planner_pending_clarification")
        assert pend is not None
        assert "Gross or net revenue?" in pend["questions"]
        assert len(pend["signatures"]) == 1

    @pytest.mark.asyncio
    async def test_synthesis_pass_appends_to_asked_questions(self):
        """Synthesis pass appends {signature, question, answer: None} record to planner_asked_questions."""
        plan, checklist = _make_plan(["Gross or net revenue?"])
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock, return_value=(plan, checklist)),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(_base_state())

        asked = result["planner_asked_questions"]
        assert len(asked) == 1
        assert asked[0]["question"] == "Gross or net revenue?"
        assert asked[0]["answer"] is None
        assert "signature" in asked[0]

    @pytest.mark.asyncio
    async def test_pending_clarification_calls_interrupt_before_llm_helpers(self):
        """When pending_clarification is set, interrupt is called before _select_tools/_synthesize_plan."""
        call_order = []

        async def mock_select(*a, **kw):
            call_order.append("select_tools")
            return []

        async def mock_synthesize(*a, **kw):
            call_order.append("synthesize")
            return _make_plan()

        def mock_interrupt(payload):
            call_order.append("interrupt")
            return "gross revenue"

        state = _base_state(
            planner_pending_clarification={
                "questions": ["Gross or net revenue?"],
                "signatures": ["gross or net revenue?"],
                "markdown": "Before building the plan...",
            },
            planner_asked_questions=[
                {"signature": "gross or net revenue?", "question": "Gross or net revenue?", "answer": None}
            ],
        )
        with (
            patch("nlsql.supervisor.planner._select_tools", side_effect=mock_select),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", side_effect=mock_synthesize),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", side_effect=mock_interrupt),
        ):
            from nlsql.supervisor.planner import planner_node
            await planner_node(state)

        assert "interrupt" in call_order
        assert "select_tools" not in call_order
        assert "synthesize" not in call_order

    @pytest.mark.asyncio
    async def test_answer_updates_clarification_notes(self):
        """Resume answer is appended to planner_clarification_notes."""
        state = _base_state(
            planner_pending_clarification={
                "questions": ["Gross or net revenue?"],
                "signatures": ["gross or net revenue?"],
                "markdown": "...",
            },
        )
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="gross revenue"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        notes = result["planner_clarification_notes"]
        assert any("gross revenue" in note for note in notes)

    @pytest.mark.asyncio
    async def test_answer_updates_structured_intent_clarification(self):
        """Resume answer is written into structured_intent['clarification']."""
        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue", "clarification": ""},
            planner_pending_clarification={
                "questions": ["Gross or net revenue?"],
                "signatures": ["gross or net revenue?"],
                "markdown": "...",
            },
        )
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="gross revenue"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        si = result["structured_intent"]
        assert "gross revenue" in si.get("clarification", "")

    @pytest.mark.asyncio
    async def test_sales_clarification_routes_to_regrounding(self):
        """Answering a datasource clarification with expanded entities regrounds."""
        state = _base_state(
            structured_intent={
                "complexity": "medium",
                "metric": "units sold",
                "key_entities": ["products"],
            },
            grounded_tables=["products"],
            planner_pending_clarification={
                "questions": ["Can sales transaction data be added?"],
                "signatures": ["can sales transaction data be added?"],
                "markdown": "...",
            },
        )
        refreshed = {
            "structured_intent": {
                "complexity": "medium",
                "metric": "number of units sold",
                "key_entities": ["products", "sales_order_items"],
            },
        }
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="yes you can use sales"),
            patch(
                "nlsql.supervisor.planner.refresh_intent_after_clarification",
                new_callable=AsyncMock,
                return_value=refreshed,
            ),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        assert result["context_decision"] == "replan_grounding"
        assert result["plan_approved"] is False
        assert result["planner_reviewed_plan_fingerprint"] == ""
        assert "sales_order_items" in result["hints"]["table_hints"]

    @pytest.mark.asyncio
    async def test_answer_fills_asked_questions_answer_field(self):
        """Answer is written back into the matching planner_asked_questions record."""
        state = _base_state(
            planner_pending_clarification={
                "questions": ["Gross or net revenue?"],
                "signatures": ["gross or net revenue?"],
                "markdown": "...",
            },
            planner_asked_questions=[
                {"signature": "gross or net revenue?", "question": "Gross or net revenue?", "answer": None}
            ],
        )
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="gross revenue"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        asked = result["planner_asked_questions"]
        assert asked[0]["answer"] == "gross revenue"

    @pytest.mark.asyncio
    async def test_same_signature_not_asked_again(self):
        """When synthesis returns a question whose signature already exists in planner_asked_questions,
        no new planner_pending_clarification is stored."""
        plan, checklist = _make_plan(["Gross or net revenue?"])
        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue"},
            planner_asked_questions=[
                {"signature": "gross or net revenue?", "question": "Gross or net revenue?", "answer": "gross"}
            ],
            planner_clarification_count=1,
            planner_clarification_notes=["Questions asked: Gross or net revenue?\nUser answered: gross"],
        )
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock, return_value=(plan, checklist)),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value={"approved": True}),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        pend = result.get("planner_pending_clarification")
        assert not pend or not pend.get("questions")

    @pytest.mark.asyncio
    async def test_prior_answer_present_in_next_synthesize_call(self):
        """After pending clarification is answered, the next synthesis pass receives
        the prior answer in clarification_notes."""
        plan, checklist = _make_plan()
        prior_notes = ["Questions asked: Gross or net revenue?\nUser answered: gross revenue"]
        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue", "clarification": "gross revenue"},
            planner_clarification_count=1,
            planner_clarification_notes=prior_notes,
            planner_asked_questions=[
                {"signature": "gross or net revenue?", "question": "Gross or net?", "answer": "gross revenue"}
            ],
        )
        captured_notes = []

        async def mock_synthesize(query, intent, tables, joins, columns, phrases, kb, filter_hints, notes, **kw):
            captured_notes.extend(notes)
            return (plan, checklist)

        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", side_effect=mock_synthesize),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value={"approved": True}),
        ):
            from nlsql.supervisor.planner import planner_node
            await planner_node(state)

        assert any("gross revenue" in note for note in captured_notes)


# ── Phase 3: pending-state plan preview tests ─────────────────────────────────

def _stored_preview(plan=None, checklist=None, fingerprint="testfp16charlong"):
    p, c = _make_plan() if plan is None else (plan, checklist)
    return {
        "markdown":            "## Plan\nsome details",
        "complexity":          "medium",
        "investigation_plan":  p,
        "execution_checklist": c,
        "planner_context":     {"grounded_tables": ["orders"], "kb_results": {}},
        "fingerprint":         fingerprint,
    }


class TestPlannerPendingPreview:
    """Phase 3 — pending-state plan preview pattern."""

    @pytest.mark.asyncio
    async def test_synthesis_pass_stores_pending_preview_no_interrupt(self):
        """Medium query with no clarification questions stores planner_pending_preview; interrupt not called."""
        plan, checklist = _make_plan()
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock, return_value=(plan, checklist)),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt") as mock_interrupt,
        ):
            from nlsql.supervisor.planner import planner_node
            state = _base_state(structured_intent={"complexity": "medium", "metric": "revenue"})
            result = await planner_node(state)

        mock_interrupt.assert_not_called()
        assert result["plan_approved"] is False
        pend = result.get("planner_pending_preview")
        assert pend is not None
        assert "markdown" in pend
        assert "investigation_plan" in pend
        assert "execution_checklist" in pend
        assert "fingerprint" in pend

    @pytest.mark.asyncio
    async def test_pending_preview_calls_interrupt_before_llm_helpers(self):
        """When pending_preview is set, interrupt is called before _select_tools/_synthesize_plan."""
        call_order = []

        async def mock_select(*a, **kw):
            call_order.append("select_tools")
            return []

        async def mock_synthesize(*a, **kw):
            call_order.append("synthesize")
            return _make_plan()

        def mock_interrupt(payload):
            call_order.append("interrupt")
            return {"approved": True}

        state = _base_state(planner_pending_preview=_stored_preview())
        with (
            patch("nlsql.supervisor.planner._select_tools", side_effect=mock_select),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", side_effect=mock_synthesize),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", side_effect=mock_interrupt),
        ):
            from nlsql.supervisor.planner import planner_node
            await planner_node(state)

        assert "interrupt" in call_order
        assert "select_tools" not in call_order
        assert "synthesize" not in call_order

    @pytest.mark.asyncio
    async def test_approval_commits_stored_plan(self):
        """Pending preview approval returns the stored investigation_plan/checklist/planner_context."""
        plan, checklist = _make_plan()
        stored_context = {"grounded_tables": ["orders"], "kb_results": {}}
        preview = _stored_preview(plan, checklist)
        preview["planner_context"] = stored_context

        state = _base_state(planner_pending_preview=preview)
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value={"approved": True}),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        assert result["plan_approved"] is True
        assert result["investigation_plan"] == plan
        assert result["execution_checklist"] == checklist
        assert result["planner_context"] == stored_context
        assert result.get("planner_pending_preview") is None

    @pytest.mark.asyncio
    async def test_approval_clears_stale_replan_grounding(self):
        """Approving a pending preview clears stale context_decision=replan_grounding."""
        preview = _stored_preview()
        state = _base_state(
            planner_pending_preview=preview,
            context_decision="replan_grounding",
        )
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value={"approved": True}),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        assert result["plan_approved"] is True
        assert result.get("context_decision") is None

        from nlsql.supervisor.graph import _route_after_planner
        merged = {**state, **result}
        assert _route_after_planner(merged) == "phase3_assembler"

    @pytest.mark.asyncio
    async def test_approval_records_reviewed_fingerprint(self):
        """Pending preview approval stores fingerprint in planner_reviewed_plan_fingerprint."""
        fingerprint = "abc1234567890def"
        state = _base_state(planner_pending_preview=_stored_preview(fingerprint=fingerprint))
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="approve"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        assert result.get("planner_reviewed_plan_fingerprint") == fingerprint

    @pytest.mark.asyncio
    async def test_correction_appends_notes_routes_back(self):
        """Correction in preview appends to clarification_notes and routes back (plan_approved=False)."""
        state = _base_state(planner_pending_preview=_stored_preview())
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="use net revenue not gross"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        assert result["plan_approved"] is False
        assert result.get("planner_pending_preview") is None
        notes = result["planner_clarification_notes"]
        assert any("net revenue" in note for note in notes)

    @pytest.mark.asyncio
    async def test_correction_does_not_resynthesize_inline(self):
        """Correction in pending preview does not call _synthesize_plan inline."""
        state = _base_state(planner_pending_preview=_stored_preview())
        with (
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock) as mock_synth,
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="use net revenue"),
        ):
            from nlsql.supervisor.planner import planner_node
            await planner_node(state)

        mock_synth.assert_not_called()

    @pytest.mark.asyncio
    async def test_same_fingerprint_proceeds_silently(self):
        """When new plan fingerprint matches planner_reviewed_plan_fingerprint, silent proceed without interrupt."""
        plan, checklist = _make_plan()
        # Fingerprint computed after clarification_questions is popped
        plan_clean = {k: v for k, v in plan.items() if k != "clarification_questions"}
        from nlsql.supervisor.planner import _plan_fingerprint
        fp = _plan_fingerprint(plan_clean, ["orders"], [], [], [])

        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue"},
            planner_reviewed_plan_fingerprint=fp,
        )
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock, return_value=(plan, checklist)),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt") as mock_interrupt,
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        mock_interrupt.assert_not_called()
        assert result["plan_approved"] is True
        assert result.get("planner_pending_preview") is None

    @pytest.mark.asyncio
    async def test_changed_fingerprint_stores_new_pending_preview(self):
        """When synthesized plan differs from last reviewed, stores planner_pending_preview."""
        plan, checklist = _make_plan()
        different_plan = {**plan, "aggregation": "count"}
        plan_clean = {k: v for k, v in different_plan.items() if k != "clarification_questions"}
        from nlsql.supervisor.planner import _plan_fingerprint
        old_fp = _plan_fingerprint(plan_clean, checklist, ["orders"], [], [])

        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue"},
            planner_reviewed_plan_fingerprint=old_fp,
        )
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", new_callable=AsyncMock, return_value=(plan, checklist)),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt") as mock_interrupt,
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        mock_interrupt.assert_not_called()
        assert result["plan_approved"] is False
        pend = result.get("planner_pending_preview")
        assert pend is not None
        assert pend["fingerprint"] != old_fp


# ── Phase 5: decision preservation ───────────────────────────────────────────

class TestDecisionPreservation:
    """Phase 5 — prior clarification answers reach synthesis and influence the plan."""

    @pytest.mark.asyncio
    async def test_clarification_answer_reaches_synthesis_and_plan(self):
        """Full flow: clarification note in state → synthesis called with that note → plan preserved."""
        captured_notes = []
        gross_revenue_plan = {
            "subcomponents": ["sum gross revenue by region"],
            "join_strategy": "orders only",
            "retrieval_targets": [],
            "aggregation": "sum",
            "is_multi_step": False,
        }
        checklist = [{"step": 1, "objective": "sum gross revenue", "required_context": [], "sql_hint": "SUM(gross_amount)"}]

        async def mock_synthesize(query, intent, tables, joins, columns, phrases, kb, filter_hints, notes, **kw):
            captured_notes.extend(notes)
            return (gross_revenue_plan, checklist)

        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue", "clarification": "gross revenue"},
            planner_clarification_count=1,
            planner_clarification_notes=["Questions asked: Gross or net revenue?\nUser answered: gross revenue"],
            planner_asked_questions=[
                {"signature": "gross or net revenue?", "question": "Gross or net?", "answer": "gross revenue"}
            ],
        )
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", side_effect=mock_synthesize),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        assert any("gross revenue" in note for note in captured_notes)

        pend = result.get("planner_pending_preview")
        plan_out = pend["investigation_plan"] if pend else result.get("investigation_plan", {})
        assert any("gross revenue" in sub for sub in (plan_out.get("subcomponents") or []))

    @pytest.mark.asyncio
    async def test_preview_correction_preserves_prior_clarification_note(self):
        """After preview correction, both the prior clarification note and the new correction are in notes."""
        prior_note = "Questions asked: Gross or net revenue?\nUser answered: gross revenue"
        state = _base_state(
            planner_clarification_notes=[prior_note],
            planner_clarification_count=1,
            planner_pending_preview=_stored_preview(),
        )
        with (
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value="actually use net revenue"),
        ):
            from nlsql.supervisor.planner import planner_node
            result = await planner_node(state)

        notes = result["planner_clarification_notes"]
        assert any("gross revenue" in n for n in notes)
        assert any("net revenue" in n for n in notes)
        assert len(notes) >= 2

    @pytest.mark.asyncio
    async def test_both_notes_reach_synthesis_after_correction(self):
        """When synthesis runs after a correction, it receives both the original clarification and the correction."""
        captured_notes = []
        plan, checklist = _make_plan()

        async def mock_synthesize(query, intent, tables, joins, columns, phrases, kb, filter_hints, notes, **kw):
            captured_notes.extend(notes)
            return (plan, checklist)

        state = _base_state(
            structured_intent={"complexity": "medium", "metric": "revenue", "clarification": "gross revenue; actually use net revenue"},
            planner_clarification_count=2,
            planner_clarification_notes=[
                "Questions asked: Gross or net revenue?\nUser answered: gross revenue",
                "actually use net revenue",
            ],
        )
        with (
            patch("nlsql.supervisor.planner._select_tools", new_callable=AsyncMock, return_value=[]),
            patch("nlsql.supervisor.planner._fetch_kb_results", new_callable=AsyncMock, return_value={}),
            patch("nlsql.supervisor.planner._synthesize_plan", side_effect=mock_synthesize),
            patch("nlsql.supervisor.planner.adispatch_custom_event", new_callable=AsyncMock),
            patch("nlsql.supervisor.planner.interrupt", return_value={"approved": True}),
        ):
            from nlsql.supervisor.planner import planner_node
            await planner_node(state)

        assert any("gross revenue" in n for n in captured_notes)
        assert any("net revenue" in n for n in captured_notes)


class TestPhase3ClarificationOverride:
    """Phase 5 — phase3 propagates clarification notes as clarification_override in assembled context."""

    def _phase3_state(self, clarification="", notes=None):
        return {
            "query": "show revenue",
            "structured_intent": {
                "complexity": "medium",
                "metric": "revenue",
                "clarification": clarification,
            },
            "company_code": "TEST",
            "connection_id": "1",
            "grounded_tables": ["orders"],
            "schema_agent_result": {},
            "column_context": {},
            "feedback_rules": [],
            "feedback_examples": [],
            "planner_context": {"kb_results": {}},
            "kb_agent_result": {},
            "planner_clarification_notes": notes or [],
        }

    @pytest.mark.asyncio
    async def test_clarification_override_from_structured_intent(self):
        """Phase3 emits clarification_override when structured_intent contains clarification text."""
        state = self._phase3_state(clarification="gross revenue")
        with (
            patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new_callable=AsyncMock, return_value=None),
            patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new_callable=AsyncMock),
        ):
            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(state)

        p4_intent = result["assembled_context"]["p4_intent"]
        assert "clarification_override" in p4_intent
        assert "gross revenue" in p4_intent["clarification_override"]

    @pytest.mark.asyncio
    async def test_clarification_override_from_planner_notes(self):
        """Phase3 merges planner_clarification_notes into clarification_override."""
        state = self._phase3_state(notes=["User answered: gross revenue"])
        with (
            patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new_callable=AsyncMock, return_value=None),
            patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new_callable=AsyncMock),
        ):
            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(state)

        p4_intent = result["assembled_context"]["p4_intent"]
        assert "clarification_override" in p4_intent
        assert "gross revenue" in p4_intent["clarification_override"]

    @pytest.mark.asyncio
    async def test_no_clarification_override_without_clarification(self):
        """Phase3 omits clarification_override when there is no clarification text or notes."""
        state = self._phase3_state()
        with (
            patch("nlsql.supervisor.phase3_assembler.get_governed_graph", new_callable=AsyncMock, return_value=None),
            patch("nlsql.supervisor.phase3_assembler.adispatch_custom_event", new_callable=AsyncMock),
        ):
            from nlsql.supervisor.phase3_assembler import phase3_assembler_node
            result = await phase3_assembler_node(state)

        p4_intent = result["assembled_context"]["p4_intent"]
        assert "clarification_override" not in p4_intent
