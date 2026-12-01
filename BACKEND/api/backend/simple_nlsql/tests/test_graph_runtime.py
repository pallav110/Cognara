"""Graph isolation, snapshot pin, flow log, fresh-query reset, and SSE tests."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nlsql.post_graph.validator import validator_node
from simple_nlsql import flow_log
from simple_nlsql.nodes.bridge_sql import bridge_sql_node
from simple_nlsql.nodes.explainer import explainer_node_wrapper
from simple_nlsql.nodes.snapshot_pin import snapshot_pin_node
from simple_nlsql.nodes.sql_from_evidence import sql_from_evidence_node
from simple_nlsql.router import _fresh_query_reset_fields
from simple_nlsql.schema_explorer.contracts import (
    ExplorerResult,
    ExplorerStats,
    ObservedColumn,
    ObservedTable,
)
from metakb.query.snapshot import compute_scope_fingerprint
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.sql_from_evidence import build_sql_pack
from simple_nlsql.state import SimpleNLSQLState
from simple_nlsql.state import SimpleNLSQLState
from simple_nlsql.streaming import stream_graph_events

TOOL_MESSAGE_MARKERS = (
    "tool_call_id",
    '"fingerprint":',
    '"truncated":',
    '"hits":',
    "ToolMessage",
    "## Notebook summary",
)

STALE_DDL = """\
CREATE TABLE mavenerp.bar (
  `id` int NOT NULL,
  PRIMARY KEY (`id`)
);
"""

FRESH_DDL = """\
CREATE TABLE `foo` (
  `id` int NOT NULL,
  PRIMARY KEY (`id`)
);
"""


def _parse_sse(frame: str) -> dict:
    return json.loads(frame.removeprefix("data: ").strip())


async def _collect_custom_events(custom_events: list[dict]) -> list[dict]:
    class EventGraph:
        async def astream_events(self, *_args, **_kwargs):
            for item in custom_events:
                yield item

        def get_state(self):
            return MagicMock(values={}, tasks=[])

    graph = EventGraph()
    db = AsyncMock()
    with patch("simple_nlsql.streaming.persist_assistant_turn", new=AsyncMock(return_value=1)):
        frames = [
            frame
            async for frame in stream_graph_events(
                graph=graph,
                graph_input={},
                config={"configurable": {"thread_id": "simple-nlsql:1"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=db,
            )
        ]
    return [_parse_sse(frame) for frame in frames if frame.startswith("data: ")]


def _observed_table(name: str) -> ObservedTable:
    return ObservedTable(
        table=name,
        create_ddl=(
            f"CREATE TABLE `{name}` (\n"
            f"  `id` int NOT NULL,\n"
            f"  `name` varchar(100),\n"
            f"  PRIMARY KEY (`id`)\n"
            f");"
        ),
        evidence_id=f"read:{name}",
        primary_key=["id"],
        columns=[
            ObservedColumn(name="id", data_type="int", nullable=False),
            ObservedColumn(name="name", data_type="varchar(100)", nullable=True),
        ],
    )


def _ready_result() -> ExplorerResult:
    return ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="abc123",
        observed_catalog={
            "orders": _observed_table("orders"),
            "customers": _observed_table("customers"),
        },
        stats=ExplorerStats(),
    )


def _blocked_result(outcome: str) -> ExplorerResult:
    return ExplorerResult(
        outcome=outcome,  # type: ignore[arg-type]
        snapshot_id="abc123",
        stats=ExplorerStats(),
    )


@pytest.fixture(autouse=True)
def _enable_live_fallback_for_snapshot_pin(monkeypatch):
    monkeypatch.setattr("simple_nlsql.settings.SIMPLE_NLSQL_LIVE_FALLBACK", True)


def _live_fallback_state(**overrides) -> dict:
    effective_tables = overrides.pop("effective_tables", ["foo"])
    state = {
        "company_code": "AUG12MAVEN",
        "connection_id": 242,
        "effective_tables": effective_tables,
        "catalog_source": "live_fallback",
        "metakb_scope_fingerprint": compute_scope_fingerprint(effective_tables),
    }
    state.update(overrides)
    return state


@pytest.fixture
def pin_config(tmp_path: Path):
    connection = MagicMock()
    connection.id = 242
    connection.company_code = "AUG12MAVEN"
    return {
        "configurable": {
            "connection": connection,
            "db": MagicMock(),
            "user": MagicMock(company_code="AUG12MAVEN"),
        }
    }

def test_fresh_query_reset_fields_include_stale_sql_keys():
    resets = _fresh_query_reset_fields()

    assert resets["generated_sql"] == ""
    assert resets["query_result"] == []
    assert resets["final_response"] == ""
    assert resets["chart_spec"] is None
    assert resets["explorer_outcome"] == ""
    assert resets["schema_explorer_result"] == {}


def test_fresh_graph_input_overwrites_stale_checkpoint_merge():
    """LangGraph merges input over checkpoint — explicit resets must win."""
    stale_checkpoint = {
        "generated_sql": "SELECT revenue FROM old_table",
        "query_result": [{"revenue": 999}],
        "final_response": "Previous answer",
        "explorer_outcome": "ready_for_sql",
        "validation_passed": True,
    }
    graph_input = {
        "query": "show top customers",
        "chat_history": [],
        **_fresh_query_reset_fields(),
    }

    merged = {**stale_checkpoint, **graph_input}

    assert merged["query"] == "show top customers"
    assert merged["generated_sql"] == ""
    assert merged["query_result"] == []
    assert merged["final_response"] == ""
    assert merged["explorer_outcome"] == ""
    assert merged["validation_passed"] is False

def test_flow_log_writes_run_start_and_custom_event(tmp_path, monkeypatch):
    log_path = tmp_path / "simple-nlsql-flow-log.txt"
    monkeypatch.setattr(flow_log, "FLOW_LOG_PATH", log_path)
    monkeypatch.setattr(flow_log, "_FLOW_LOG_ENABLED", True)

    run = flow_log.FlowLogRun(
        query="top 5 products",
        connection_id=242,
        session_id=99,
        thread_id="simple-nlsql:99",
        effective_tables=["products", "invoice_items"],
    )
    run.log_custom_event(
        "reasoning_token",
        {"node": "phase1", "content": "The user wants a product ranking. "},
    )
    run.log_custom_event(
        "reasoning_token",
        {"node": "phase1", "content": "Units sold is the likely metric."},
    )
    run.log_custom_event("phase1_complete", {"complexity": "medium"})
    run.log_custom_event(
        "schema_explorer_completed",
        {"outcome": "ready_for_sql", "duration_ms": 1200},
    )
    run.finish(
        generated_sql="SELECT 1;",
        final_response="Here are the top products.",
        explorer_outcome="ready_for_sql",
        rows_count=5,
    )

    text = log_path.read_text(encoding="utf-8")
    assert "RUN START" in text
    assert "top 5 products" in text
    assert "REASONING (phase1)" in text
    assert "Units sold is the likely metric." in text
    assert "schema_explorer_completed" in text
    assert "SELECT 1;" in text
    assert "RUN END" in text


def test_flow_log_summarizes_node_output(monkeypatch, tmp_path):
    log_path = tmp_path / "simple-nlsql-flow-log.txt"
    monkeypatch.setattr(flow_log, "FLOW_LOG_PATH", log_path)
    monkeypatch.setattr(flow_log, "_FLOW_LOG_ENABLED", True)

    run = flow_log.FlowLogRun(
        query="count orders",
        connection_id=1,
        session_id=1,
        thread_id="simple-nlsql:1",
    )
    run.handle_langgraph_event(
        {
            "event": "on_chain_start",
            "name": "sql_from_evidence",
            "run_id": "run-1",
            "metadata": {"langgraph_node": "sql_from_evidence"},
            "data": {"input": {"query": "count orders"}},
        }
    )
    run.handle_langgraph_event(
        {
            "event": "on_chain_end",
            "name": "sql_from_evidence",
            "run_id": "run-1",
            "metadata": {"langgraph_node": "sql_from_evidence"},
            "data": {
                "output": {
                    "generated_sql": "SELECT COUNT(*) FROM orders;",
                    "sql_explanation": "Count all orders",
                }
            },
        }
    )

    text = log_path.read_text(encoding="utf-8")
    assert "NODE END: sql_from_evidence" in text
    assert "SELECT COUNT(*) FROM orders;" in text

    summary = flow_log._summarize_explorer_result(
        {
            "outcome": "ready_for_sql",
            "observed_catalog": {"orders": {"table": "orders"}},
            "stats": {"read_calls": 2},
        }
    )
    assert summary["outcome"] == "ready_for_sql"
    assert summary["observed_tables"] == ["orders"]


@pytest.mark.asyncio
async def test_snapshot_pin_rebuilds_when_index_and_rbac_do_not_intersect(
    tmp_path: Path,
    pin_config,
):
    """Stale when required RBAC tables are missing from the snapshot index."""
    snapshot_dir = tmp_path / "AUG12MAVEN" / "242"
    write_snapshot_files(
        snapshot_dir,
        STALE_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
    )

    rebuilt = write_snapshot_files(
        tmp_path / "rebuilt",
        FRESH_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
    )
    export_mock = AsyncMock(return_value=rebuilt)

    state = _live_fallback_state(effective_tables=["foo"])

    with patch(
        "simple_nlsql.nodes.snapshot_pin.snapshot_dir_for",
        return_value=snapshot_dir,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        new=AsyncMock(),
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_awaited_once()
    assert result["snapshot_id"] == rebuilt.meta.snapshot_id
    assert result["catalog_source"] == "live_fallback"


@pytest.mark.asyncio
async def test_snapshot_pin_rebuilds_when_rbac_is_superset_of_index(
    tmp_path: Path,
    pin_config,
):
    """Rebuild when index covers some RBAC tables but not all (subset bug)."""
    snapshot_dir = tmp_path / "AUG12MAVEN" / "242"
    write_snapshot_files(
        snapshot_dir,
        STALE_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
    )

    rebuilt = write_snapshot_files(
        tmp_path / "rebuilt",
        FRESH_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
    )
    export_mock = AsyncMock(return_value=rebuilt)

    state = _live_fallback_state(
        effective_tables=["bar", "foo"],
        available_tables=["bar", "foo"],
    )

    with patch(
        "simple_nlsql.nodes.snapshot_pin.snapshot_dir_for",
        return_value=snapshot_dir,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        new=AsyncMock(),
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_awaited_once()
    assert result["snapshot_id"] == rebuilt.meta.snapshot_id


@pytest.mark.asyncio
async def test_snapshot_pin_loads_valid_snapshot_without_export(tmp_path: Path, pin_config):
    snapshot_dir = tmp_path / "AUG12MAVEN" / "242"
    scope_fp = compute_scope_fingerprint(["foo"])
    existing = write_snapshot_files(
        snapshot_dir,
        FRESH_DDL,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="mavenerp",
        catalog_source="live_fallback",
        pin_scope_fingerprint=scope_fp,
    )
    export_mock = AsyncMock()
    events: list[tuple[str, dict]] = []

    async def _capture_event(name, payload):
        events.append((name, payload))

    state = _live_fallback_state(effective_tables=["foo"])

    with patch(
        "simple_nlsql.nodes.snapshot_pin.snapshot_dir_for",
        return_value=snapshot_dir,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.export_live_snapshot",
        export_mock,
    ), patch(
        "simple_nlsql.nodes.snapshot_pin.adispatch_custom_event",
        side_effect=_capture_event,
    ):
        result = await snapshot_pin_node(state, pin_config)

    export_mock.assert_not_called()
    assert result["snapshot_id"] == existing.meta.snapshot_id
    assert result["catalog_source"] == "live_fallback"
    loading_events = [payload for name, payload in events if name == "schema_snapshot_loading"]
    assert loading_events
    assert loading_events[0]["cache"] == "hit"
    assert loading_events[0]["snapshot_id"] == existing.meta.snapshot_id
    assert loading_events[0]["table_count"] == 1

@pytest.mark.asyncio
async def test_explorer_custom_events_passthrough_unchanged():
    events = await _collect_custom_events([
        {
            "event": "on_custom_event",
            "name": "schema_explorer_started",
            "data": {"message": "Exploring schema"},
        },
    ])

    explorer = next(e for e in events if e["type"] == "schema_explorer_started")
    assert explorer["message"] == "Exploring schema"


@pytest.mark.asyncio
async def test_start_event_emits_production_thinking_shape():
    events = await _collect_custom_events([
        {
            "event": "on_custom_event",
            "name": "sql_from_evidence_start",
            "data": {"message": "Writing SQL from evidence"},
        },
    ])

    thinking = next(e for e in events if e["type"] == "thinking")
    assert thinking["node"] == "sql_from_evidence"
    assert thinking["title"] == "Writing SQL"
    assert thinking["phase"] == "sql_generation"
    assert thinking["icon"] == "code"


@pytest.mark.asyncio
async def test_terminal_event_emits_agent_step_shape():
    events = await _collect_custom_events([
        {
            "event": "on_custom_event",
            "name": "token",
            "data": {"content": "Done"},
        },
    ])

    final = next(
        e for e in events
        if e.get("type") == "final_answer" or e.get("step_type") == "final_answer"
    )
    assert final["is_final"] is True
    assert final["session_id"] == 1
    assert final["payload"]["session_id"] == 1
    assert "pipeline_summary" in final

    complete = next(e for e in events if e["type"] == "complete")
    assert complete["session_id"] == 1
    assert "pipeline_summary" in complete


@pytest.mark.asyncio
async def test_blocked_outcome_skips_sql_llm():
    result = _blocked_result("schema_insufficient")
    state: SimpleNLSQLState = {
        "query": "show revenue",
        "schema_explorer_result": result.model_dump(),
        "explorer_outcome": result.outcome,
        "sql_dialect": "mysql",
    }

    with patch(
        "simple_nlsql.schema_explorer.sql_from_evidence.get_llm_reasoning"
    ) as mock_llm:
        sql, assumptions, pack, hypothesis = await __import__(
            "simple_nlsql.schema_explorer.sql_from_evidence",
            fromlist=["generate_sql_from_evidence"],
        ).generate_sql_from_evidence("show revenue", result, dialect="mysql")
        mock_llm.assert_not_called()

    assert sql is None
    assert assumptions == []
    assert hypothesis is None
    assert pack
    assert "ToolMessage" not in pack
    for marker in TOOL_MESSAGE_MARKERS:
        assert marker not in pack

    with patch(
        "simple_nlsql.nodes.sql_from_evidence.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        node_updates = await sql_from_evidence_node(state)
    assert not node_updates.get("generated_sql")


@pytest.mark.asyncio
async def test_bridge_sql_blocked_sets_message_without_sql():
    result = _blocked_result("budget_exhausted")
    state: SimpleNLSQLState = {
        "query": "top clients",
        "schema_explorer_result": result.model_dump(),
        "effective_tables": ["clients"],
    }

    with patch(
        "simple_nlsql.nodes.bridge_sql.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await bridge_sql_node(state)

    assert updates.get("schema_explorer_blocked") is True
    assert updates.get("final_response")
    assert updates.get("explorer_outcome") == "budget_exhausted"


@pytest.mark.asyncio
async def test_explainer_wrapper_preserves_blocked_schema_message():
    result = _blocked_result("schema_insufficient")
    state: SimpleNLSQLState = {
        "query": "top 5 products by units sold",
        "schema_explorer_result": result.model_dump(),
        "effective_tables": ["invoice_items"],
        "query_result": [],
    }

    with patch(
        "simple_nlsql.nodes.bridge_sql.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        bridge_updates = await bridge_sql_node(state)

    merged: SimpleNLSQLState = {**state, **bridge_updates}
    assert bridge_updates.get("schema_explorer_blocked") is True
    blocked_msg = str(bridge_updates.get("schema_explorer_blocked_message") or "")
    assert "schema evidence" in blocked_msg.lower()

    with patch(
        "simple_nlsql.nodes.explainer.adispatch_custom_event",
        new_callable=AsyncMock,
    ), patch("nlsql.post_graph.explainer.explainer_node", new_callable=AsyncMock) as mock_explainer, patch(
        "nlsql.post_graph.explainer.get_llm",
    ) as mock_get_llm:
        explainer_updates = await explainer_node_wrapper(merged)

    mock_explainer.assert_not_called()
    mock_get_llm.assert_not_called()

    final_response = str(explainer_updates.get("final_response") or "")
    assert "schema evidence" in final_response.lower()
    assert "didn't find any rows" not in final_response.lower()
    assert explainer_updates.get("response_mode") == "data"


def test_sql_pack_has_no_tool_message_content():
    pack = build_sql_pack("count orders", _ready_result(), dialect="mysql")
    for marker in TOOL_MESSAGE_MARKERS:
        assert marker not in pack
    assert "## Tables read (mini-DDL)" in pack
    assert "orders" in pack


@pytest.mark.asyncio
async def test_validator_skips_join_guardrail_when_flag_set():
    sql = (
        "SELECT o.id, c.name FROM orders o "
        "INNER JOIN customers c ON o.customer_id = c.id"
    )
    state: SimpleNLSQLState = {
        "query": "orders by customer",
        "connection_id": "1",
        "generated_sql": sql,
        "available_tables": ["orders", "customers", "invoices"],
        "grounded_tables": ["orders", "customers"],
        "column_context": {
            "orders": ["id", "customer_id"],
            "customers": ["id", "name"],
        },
        "join_conditions": [],
        "join_proofs": {},
        "assembled_context": "",
        "schema_commitments": [],
        "skip_join_guardrail": True,
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            result = await validator_node(state)

    assert result.get("validation_passed") is True
    assert not result.get("join_guardrail_blocked")


@pytest.mark.asyncio
async def test_validator_enforces_join_guardrail_without_skip_flag():
    sql = (
        "SELECT o.id, c.name FROM orders o "
        "INNER JOIN customers c ON o.customer_id = c.id"
    )
    state: SimpleNLSQLState = {
        "query": "orders by customer",
        "connection_id": "1",
        "generated_sql": sql,
        "available_tables": ["orders", "customers"],
        "grounded_tables": ["orders", "customers"],
        "column_context": {
            "orders": ["id", "customer_id"],
            "customers": ["id", "name"],
        },
        "join_conditions": [],
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
        "skip_join_guardrail": False,
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            result = await validator_node(state)

    assert result.get("validation_passed") is False
    assert result.get("join_guardrail_blocked") is not True


@pytest.mark.asyncio
async def test_explainer_wrapper_reports_validation_failure_not_empty_rows():
    state: SimpleNLSQLState = {
        "query": "top products",
        "validation_passed": False,
        "validation_errors": ["wrong fact table for units sold"],
        "rows_count": 0,
        "query_result": [],
    }

    with patch(
        "simple_nlsql.nodes.explainer.adispatch_custom_event",
        new_callable=AsyncMock,
    ) as mock_event:
        updates = await explainer_node_wrapper(state)

    mock_event.assert_awaited()
    assert "couldn't build a valid sql query" in updates["final_response"].lower()
    assert "didn't find any rows" not in updates["final_response"].lower()


@pytest.mark.asyncio
async def test_explainer_wrapper_skips_stale_validation_when_proceeding_with_rows():
    state: SimpleNLSQLState = {
        "query": "fastest growing categories",
        "validation_passed": False,
        "validation_errors": ["Query references unknown column(s): date_add"],
        "reflection_decision": "proceed",
        "rows_count": 2,
        "query_result": [{"category": "a"}, {"category": "b"}],
        "generated_sql": "SELECT category FROM sales",
    }

    with patch(
        "simple_nlsql.nodes.explainer.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        with patch(
            "nlsql.post_graph.explainer.explainer_node",
            new_callable=AsyncMock,
            return_value={"final_response": "Top category is a."},
        ) as mock_explainer:
            updates = await explainer_node_wrapper(state)

    mock_explainer.assert_awaited_once()
    assert updates["final_response"] == "Top category is a."


def test_validate_sql_columns_ignores_date_add_function():
    from services.sql_guardrails import validate_sql_columns

    column_context = {
        "olist_test.orders": ["order_id", "order_purchase_timestamp"],
    }
    sql = (
        "SELECT 1 FROM olist_test.orders AS o "
        "WHERE o.order_purchase_timestamp IS NOT NULL "
        "AND DATE_ADD(o.order_purchase_timestamp, INTERVAL 1 MONTH) <= NOW()"
    )
    assert validate_sql_columns(sql, column_context) == []


def test_validate_sql_columns_ignores_exists_predicate():
    from services.sql_guardrails import validate_sql_columns

    column_context = {
        "customers": ["customer_id", "customer_name"],
        "orders": ["order_id", "customer_id"],
        "order_items": ["order_id", "quantity", "unit_price", "discount_pct"],
        "shipments": ["customer_id", "status"],
    }
    sql = """
    SELECT c.customer_name AS customer_name, s.total_spending AS total_spending
    FROM (
      SELECT o.customer_id,
             SUM(oi.quantity * oi.unit_price * (1 - oi.discount_pct)) AS total_spending
      FROM order_items oi
      LEFT JOIN orders o ON oi.order_id = o.order_id
      GROUP BY o.customer_id
    ) s
    LEFT JOIN customers c ON s.customer_id = c.customer_id
    WHERE s.total_spending > 50000
      AND EXISTS (
        SELECT 1 FROM shipments sh
        WHERE sh.customer_id = c.customer_id AND sh.status = 'in_transit'
      )
    ORDER BY s.total_spending DESC
    LIMIT 1000
    """
    assert validate_sql_columns(sql, column_context) == []


def test_validate_sql_columns_ignores_find_in_set_with_ast_veto(monkeypatch):
    from services.sql_guardrails import validate_sql_columns

    monkeypatch.setenv("COLUMN_VALIDATOR_AST_VETO", "on")
    column_context = {
        "oauth_scopes": ["scope"],
        "oauth_access_tokens": ["scope"],
    }
    sql = (
        "SELECT 1 FROM oauth_scopes os "
        "JOIN oauth_access_tokens oat ON FIND_IN_SET(os.scope, oat.scope) > 0"
    )
    assert validate_sql_columns(sql, column_context, dialect="mysql") == []


def test_validate_sql_columns_catches_real_unknown_with_ast_veto(monkeypatch):
    from services.sql_guardrails import validate_sql_columns

    monkeypatch.setenv("COLUMN_VALIDATOR_AST_VETO", "on")
    column_context = {"orders": ["order_id", "customer_id"]}
    sql = "SELECT orders.ghost_col FROM orders"
    assert validate_sql_columns(sql, column_context, dialect="mysql") == ["orders.ghost_col"]


def test_validate_sql_columns_shadow_mode_returns_legacy_result(monkeypatch):
    from services.sql_guardrails import validate_sql_columns

    monkeypatch.setenv("COLUMN_VALIDATOR_AST_VETO", "shadow")
    column_context = {
        "oauth_scopes": ["scope"],
        "oauth_access_tokens": ["scope"],
    }
    sql = (
        "SELECT 1 FROM oauth_scopes os "
        "JOIN oauth_access_tokens oat ON FIND_IN_SET(os.scope, oat.scope) > 0"
    )
    legacy = validate_sql_columns(sql, column_context)
    shadow = validate_sql_columns(sql, column_context, dialect="mysql")
    assert shadow == legacy
    assert shadow == ["find_in_set"]


def test_validate_sql_columns_ast_veto_subset_of_legacy_corpus(monkeypatch):
    from services.shadow_flags import sql_hash
    from services.sql_guardrails import validate_sql_columns

    monkeypatch.setenv("COLUMN_VALIDATOR_AST_VETO", "on")
    column_context = {
        "orders": ["order_id", "customer_id", "order_purchase_timestamp"],
        "customers": ["customer_id", "customer_name"],
        "oauth_scopes": ["scope"],
        "oauth_access_tokens": ["scope"],
        "olist_test.orders": ["order_id", "order_purchase_timestamp"],
    }
    corpus = [
        "SELECT orders.ghost_col FROM orders",
        (
            "SELECT 1 FROM oauth_scopes os "
            "JOIN oauth_access_tokens oat ON FIND_IN_SET(os.scope, oat.scope) > 0"
        ),
        (
            "SELECT 1 FROM olist_test.orders AS o "
            "WHERE DATE_ADD(o.order_purchase_timestamp, INTERVAL 1 MONTH) <= NOW()"
        ),
        "SELECT customer_name FROM customers WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = customers.customer_id)",
        "SELECT COUNT(*) FROM orders WHERE order_id IS NOT NULL AND COALESCE(customer_id, 0) > 0",
    ]
    for sql in corpus:
        legacy = validate_sql_columns(sql, column_context)
        vetoed = validate_sql_columns(sql, column_context, dialect="mysql")
        assert set(vetoed).issubset(set(legacy)), (
            f"sql_hash={sql_hash(sql)} legacy={legacy} vetoed={vetoed}"
        )
