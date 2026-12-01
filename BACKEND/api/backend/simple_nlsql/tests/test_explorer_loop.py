"""Explorer agent loop: factory, bootstrap, phase guards, failures."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from simple_nlsql.schema_explorer.completeness import anchor_evidence_ready, should_enter_trace_phase
from simple_nlsql.schema_explorer.contracts import (
    EvidenceNotebook,
    ExplorerBudgets,
    ExplorerRequest,
    ObservedColumn,
    ObservedTable,
)
from simple_nlsql.schema_explorer.explorer import build_explorer_agent
from simple_nlsql.schema_explorer.fingerprints import tool_action_fingerprint
from simple_nlsql.schema_explorer.graph import bootstrap_searches, run_explorer, _prepare_context
from simple_nlsql.schema_explorer.merge import (
    inject_table_index,
    merge_read_result,
    merge_tool_result,
    new_merge_state,
)
from simple_nlsql.schema_explorer.middleware.phase_model import (
    PhaseAndModelMiddleware,
    _prepare_model_request,
)
from simple_nlsql.schema_explorer.outcome import result_from_explorer_failure
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState
from simple_nlsql.schema_explorer.term_expand import expand_search_terms_sync
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema

FIXTURE = Path(__file__).parent / "fixtures" / "small_schema.sql"

_PRODUCTS_DDL = """
CREATE TABLE `products` (
  `product_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`product_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `inventory_items` (
  `item_id` int(11) NOT NULL AUTO_INCREMENT,
  `product_fk` int(11) DEFAULT NULL,
  PRIMARY KEY (`item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def _request(snapshot_id: str) -> ExplorerRequest:
    return ExplorerRequest(
        question="How many orders per customer?",
        snapshot_id=snapshot_id,
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
        budgets=ExplorerBudgets(bootstrap_search_count=3),
    )


def _notebook_with_tables(*table_names: str) -> EvidenceNotebook:
    catalog = {
        name: ObservedTable(
            table=name,
            create_ddl=f"CREATE TABLE `{name}` (`id` int)",
            evidence_id=f"ev:{name}",
            primary_key=["id"],
            columns=[ObservedColumn(name="id", data_type="int", nullable=False)],
        )
        for name in table_names
    }
    return EvidenceNotebook(snapshot_id="test", observed_catalog=catalog)


def test_build_explorer_agent_compiles():
    agent = build_explorer_agent()
    assert agent is not None
    assert hasattr(agent, "ainvoke")


def test_build_explorer_agent_three_tools():
    captured: dict = {}

    def fake_create_agent(**kwargs):
        captured.update(kwargs)

        class Agent:
            async def ainvoke(self, *args, **kwargs):
                return {}

        return Agent()

    with patch("simple_nlsql.schema_explorer.explorer.create_agent", side_effect=fake_create_agent):
        build_explorer_agent()

    tool_names = sorted(getattr(tool, "name", str(tool)) for tool in captured["tools"])
    assert tool_names == [
        "ask_clarification",
        "emit_grounded_evidence",
        "read_schema",
        "search_schema",
    ]


def test_build_explorer_agent_no_completeness_middleware():
    captured: dict = {}

    def fake_create_agent(**kwargs):
        captured.update(kwargs)

        class Agent:
            async def ainvoke(self, *args, **kwargs):
                return {}

        return Agent()

    with patch("simple_nlsql.schema_explorer.explorer.create_agent", side_effect=fake_create_agent):
        build_explorer_agent()

    middleware_names = [type(m).__name__ for m in captured["middleware"]]
    assert "CompletenessMiddleware" not in middleware_names


def test_bootstrap_populates_seen_tables_without_llm(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = _prepare_context(
        _request(snapshot.meta.snapshot_id),
        ["order", "customer"],
        snapshot=snapshot,
    )
    count = bootstrap_searches(context, ["order", "customer"])

    assert count >= 1
    assert context.merge_state.seen_tables
    assert context.bootstrap_done is True
    assert context.search_call_count >= 1


def test_bootstrap_does_not_register_agent_fingerprints(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap2",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = _prepare_context(
        _request(snapshot.meta.snapshot_id),
        ["orders"],
        snapshot=snapshot,
    )
    bootstrap_searches(context, ["orders"])

    assert not context.action_fingerprints
    assert not context.tool_context.search_fingerprints

    from simple_nlsql.schema_explorer.tools import search_schema

    response = search_schema("orders", context.tool_context)
    assert response.ok is True


def test_run_explorer_default_skips_bootstrap():
    assert ExplorerBudgets().bootstrap_search_count == 0


@pytest.mark.asyncio
async def test_run_explorer_default_does_not_call_bootstrap(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap3",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    request = ExplorerRequest(
        question="How many orders?",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
        search_terms=["order"],
    )
    with patch("simple_nlsql.schema_explorer.graph.bootstrap_searches") as mock_bootstrap:
        with patch("simple_nlsql.schema_explorer.graph.build_explorer_agent") as mock_agent:
            mock_agent.return_value.ainvoke = _async_noop_agent
            await run_explorer(request, snapshot_dir=tmp_path / "snap3")

    mock_bootstrap.assert_not_called()


async def _async_noop_agent(initial_state, context=None, config=None):
    return initial_state


def _context_with_orders_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    request = ExplorerRequest(
        question="How many orders?",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
        search_terms=["order"],
    )
    context = _prepare_context(request, request.search_terms, snapshot=snapshot)
    merge_read_result(
        context.merge_state,
        read_schema("orders", context.tool_context),
        table_index=context.tool_context.table_index,
    )
    context.read_call_count = 1
    context.gain_events = 2
    context.trace_model_calls = 3
    return request, context


def test_result_from_explorer_failure_keeps_read_tables(tmp_path: Path):
    request, context = _context_with_orders_read(tmp_path)
    state: ExplorerState = ExplorerState(messages=[], model_call_count=5, zero_gain_streak=2)
    exc = RuntimeError("Recursion limit of 70 reached")

    result = result_from_explorer_failure(
        exc=exc,
        context=context,
        request=request,
        search_terms=request.search_terms,
        state=state,
        started=0.0,
    )

    assert "orders" in result.observed_catalog
    assert result.outcome == "ready_for_sql"
    assert result.error_message == str(exc)
    assert result.stats.model_calls == 5
    assert result.stats.read_calls == 1
    assert result.stats.gain_events == 2
    assert result.stats.trace_model_calls == 3
    assert result.stats.zero_gain_streak_max == 2


def test_result_from_explorer_failure_empty_catalog_is_error(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "empty",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    request = ExplorerRequest(
        question="How many orders?",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
        search_terms=["order"],
    )
    context = _prepare_context(request, request.search_terms, snapshot=snapshot)
    exc = RuntimeError("agent crashed")

    result = result_from_explorer_failure(
        exc=exc,
        context=context,
        request=request,
        search_terms=request.search_terms,
        state=ExplorerState(messages=[]),
        started=0.0,
    )

    assert result.observed_catalog == {}
    assert result.outcome == "error"
    assert result.error_message == str(exc)


@pytest.mark.asyncio
async def test_run_explorer_recursion_error_keeps_read_tables(tmp_path: Path):
    request, context = _context_with_orders_read(tmp_path)

    async def _raise_recursion(initial_state, context=None, config=None):
        context.read_call_count = 1
        context.gain_events = 1
        raise RuntimeError("Recursion limit of 70 reached")

    with patch("simple_nlsql.schema_explorer.graph._prepare_context", return_value=context):
        with patch("simple_nlsql.schema_explorer.graph.build_explorer_agent") as mock_agent:
            mock_agent.return_value.ainvoke = _raise_recursion
            result = await run_explorer(request, snapshot_dir=tmp_path / "snap")

    assert "orders" in result.observed_catalog
    assert result.outcome == "ready_for_sql"
    assert "Recursion limit" in (result.error_message or "")
    assert result.stats.read_calls == 1
    assert result.stats.gain_events == 1


@pytest.mark.parametrize(
    ("tables", "question", "expected"),
    [
        (("inventory_items",), "Top products sold this month", False),
        (("products",), "Top products sold this month", True),
        (("inventory_items", "products"), "Top products sold this month", True),
    ],
)
def test_anchor_evidence_ready_entity_match(tables: tuple[str, ...], question: str, expected: bool):
    notebook = _notebook_with_tables(*tables)
    assert (
        anchor_evidence_ready(
            notebook,
            question=question,
            model_call_count=0,
            discover_force_trace_after=8,
        )
        is expected
    )


def test_anchor_evidence_ready_force_valve():
    notebook = _notebook_with_tables("inventory_items")
    assert anchor_evidence_ready(
        notebook,
        question="Top products sold",
        model_call_count=8,
        discover_force_trace_after=8,
    )


def test_should_enter_trace_requires_bootstrap_and_first_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "products",
        _PRODUCTS_DDL,
        connection_id=5,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["products", "inventory_items"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("inventory_items", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    assert should_enter_trace_phase(
        phase="DISCOVER",
        first_read_done=True,
        bootstrap_done=True,
        model_call_count=1,
        discover_force_trace_after=8,
        notebook=notebook,
        question="Top products sold",
    ) is False

    merge_tool_result(
        state,
        "read_schema",
        read_schema("products", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()
    assert should_enter_trace_phase(
        phase="DISCOVER",
        first_read_done=True,
        bootstrap_done=True,
        model_call_count=1,
        discover_force_trace_after=8,
        notebook=notebook,
        question="Top products sold",
    ) is True


def test_should_enter_trace_without_bootstrap_before_force_valve():
    notebook = _notebook_with_tables("products")
    assert should_enter_trace_phase(
        phase="DISCOVER",
        first_read_done=True,
        bootstrap_done=False,
        model_call_count=2,
        discover_force_trace_after=8,
        notebook=notebook,
        question="Top products sold",
    ) is False

    assert should_enter_trace_phase(
        phase="DISCOVER",
        first_read_done=True,
        bootstrap_done=False,
        model_call_count=8,
        discover_force_trace_after=8,
        notebook=notebook,
        question="Top products sold",
    ) is True


def test_prepare_model_request_uses_reasoning_from_turn_zero(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "products",
        _PRODUCTS_DDL,
        connection_id=5,
        company_code="test",
        database="testdb",
    )
    tool_ctx = ExplorerToolContext.from_snapshot(snapshot, ["products", "inventory_items"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, ["products", "inventory_items"], table_index=tool_ctx.table_index)

    ctx = ExplorerContext(
        tool_context=tool_ctx,
        merge_state=merge_state,
        budgets=ExplorerBudgets(),
        question="Top products sold",
    )

    class _Runtime:
        def __init__(self, context):
            self.context = context

    class _Request:
        def __init__(self, state, runtime):
            self.state = state
            self.runtime = runtime
            self.kwargs = {}

        def override(self, **kwargs):
            self.kwargs = kwargs
            return self

    agent_state = {
        "phase": "TRACE",
        "model_call_count": 0,
        "first_read_done": False,
        "bootstrap_done": True,
        "question": "Top products sold",
        "search_terms": ["product"],
        "phase_switches": 0,
        "decision_summaries": [],
    }
    request = _Request(agent_state, _Runtime(ctx))

    with patch("simple_nlsql.schema_explorer.middleware.phase_model.get_llm_reasoning") as mock_reasoning:
        mock_reasoning.return_value = "reasoning-model"
        _prepare_model_request(request)

    mock_reasoning.assert_called_once()
    assert request.kwargs.get("model") == "reasoning-model"
    assert request.kwargs.get("system_prompt", "").find("Join tracing") >= 0
    assert ctx.trace_model_calls == 1


def test_after_model_does_not_emit_phase_switch_updates(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "products",
        _PRODUCTS_DDL,
        connection_id=5,
        company_code="test",
        database="testdb",
    )
    tool_ctx = ExplorerToolContext.from_snapshot(snapshot, ["products", "inventory_items"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, ["products", "inventory_items"], table_index=tool_ctx.table_index)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("products", tool_ctx),
        table_index=tool_ctx.table_index,
    )

    ctx = ExplorerContext(
        tool_context=tool_ctx,
        merge_state=merge_state,
        budgets=ExplorerBudgets(),
        question="Top products sold",
    )
    ctx.first_read_done = True
    ctx.bootstrap_done = True

    class _Runtime:
        def __init__(self, context):
            self.context = context

    agent_state = {
        "phase": "TRACE",
        "model_call_count": 2,
        "first_read_done": True,
        "bootstrap_done": True,
        "question": "Top products sold",
        "search_terms": ["product"],
        "phase_switches": 0,
        "decision_summaries": [],
    }
    middleware = PhaseAndModelMiddleware()
    updates = middleware.after_model(agent_state, _Runtime(ctx))  # type: ignore[arg-type]

    assert updates is not None
    assert updates.get("model_call_count") == 3
    assert "phase" not in updates
    assert "phase_switches" not in updates


def test_after_model_jumps_to_end_at_max_model_calls():
    class _Runtime:
        def __init__(self, context):
            self.context = context

    ctx = ExplorerContext(
        tool_context=None,  # type: ignore[arg-type]
        merge_state=None,  # type: ignore[arg-type]
        budgets=ExplorerBudgets(max_model_calls=20),
    )
    middleware = PhaseAndModelMiddleware()
    updates = middleware.after_model(
        {"model_call_count": 19},
        _Runtime(ctx),  # type: ignore[arg-type]
    )

    assert updates is not None
    assert updates["model_call_count"] == 20
    assert updates.get("budget_exhausted") is True
    assert updates.get("jump_to") == "end"


def test_search_fingerprint_normalizes_case():
    a = tool_action_fingerprint("search_schema", {"pattern": "Sales"}, "snap1")
    b = tool_action_fingerprint("search_schema", {"pattern": "sales"}, "snap1")
    assert a == b


def test_read_fingerprint_differs_by_table():
    a = tool_action_fingerprint("read_schema", {"table": "orders"}, "snap1")
    b = tool_action_fingerprint("read_schema", {"table": "customers"}, "snap1")
    assert a != b


def test_fingerprint_differs_by_snapshot():
    a = tool_action_fingerprint("search_schema", {"pattern": "sales"}, "snap1")
    b = tool_action_fingerprint("search_schema", {"pattern": "sales"}, "snap2")
    assert a != b


def test_fallback_expand_includes_user_tokens():
    terms = expand_search_terms_sync("top salesperson by sales amount")
    lowered = {t.lower() for t in terms}
    assert "salesperson" in lowered or "sales" in lowered
    assert "amount" in lowered
    assert "invoice" not in lowered


def test_fallback_expand_no_empty_terms():
    terms = expand_search_terms_sync("count active customers")
    assert terms
    assert all(term.strip() for term in terms)


def test_expand_total_revenue_no_industry_injection():
    terms = {t.lower() for t in expand_search_terms_sync("give me total revenue")}
    assert "revenue" in terms
    assert "total" in terms
    for banned in ("invoice", "billing", "claim", "encounter", "receipt", "ticket"):
        assert banned not in terms


def test_expand_total_claims_includes_claims():
    terms = {t.lower() for t in expand_search_terms_sync("total claims this month")}
    assert "claims" in terms or "claim" in terms


@pytest.mark.asyncio
async def test_expand_search_terms_keeps_llm_terms_not_in_question_tokens():
    from simple_nlsql.schema_explorer.term_expand import SearchTerms, expand_search_terms

    class _FakeLLM:
        def with_structured_output(self, _schema):
            return self

        async def ainvoke(self, _messages):
            return SearchTerms(terms=["sales", "revenue", "amount"])

    with patch("simple_nlsql.schema_explorer.term_expand.get_llm_lite", return_value=_FakeLLM()):
        terms = await expand_search_terms("top salesperson of all time")

    lowered = {t.lower() for t in terms}
    assert "sales" in lowered
    assert "revenue" in lowered
