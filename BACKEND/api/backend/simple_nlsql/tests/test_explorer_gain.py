"""Information gain middleware and search discovery scoring."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

from simple_nlsql.schema_explorer.contracts import ExplorerBudgets
from simple_nlsql.schema_explorer.merge import inject_table_index, merge_tool_result, new_merge_state
from simple_nlsql.schema_explorer.middleware.gain import InformationGainMiddleware
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, search_schema

FIXTURE = Path(__file__).parent / "fixtures" / "small_schema.sql"


@dataclass
class _Runtime:
    context: ExplorerContext


def _runtime(*, stop_streak: int = 3) -> _Runtime:
    budgets = ExplorerBudgets(zero_gain_stop_streak=stop_streak)
    return _Runtime(context=ExplorerContext(
        tool_context=MagicMock(),
        merge_state=new_merge_state("snap"),
        budgets=budgets,
    ))


def test_gain_middleware_resets_streak_on_positive_gain():
    middleware = InformationGainMiddleware()
    updates = middleware.after_model(
        ExplorerState(messages=[], last_information_gain=2, zero_gain_streak=2),
        _runtime(),
    )
    assert updates is not None
    assert updates["zero_gain_streak"] == 0
    assert updates.get("jump_to") is None


def test_gain_middleware_increments_streak_on_streak_eligible_zero():
    middleware = InformationGainMiddleware()
    updates = middleware.after_model(
        ExplorerState(messages=[], last_information_gain=0, zero_gain_streak=1),
        _runtime(stop_streak=3),
    )
    assert updates is not None
    assert updates["zero_gain_streak"] == 2
    assert updates.get("jump_to") is None


def test_gain_middleware_ignores_neutral_zero_gain():
    middleware = InformationGainMiddleware()
    updates = middleware.after_model(
        ExplorerState(messages=[], last_information_gain=-1, zero_gain_streak=2),
        _runtime(stop_streak=3),
    )
    assert updates is None


def test_search_gain_no_killstreak(tmp_path: Path):
    """Five valid searches without read must not accumulate a kill streak."""
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(state, ["orders", "customers"], table_index=context.table_index)
    state.compute_information_gain()

    middleware = InformationGainMiddleware()
    agent_state: ExplorerState = ExplorerState(messages=[], zero_gain_streak=0)
    runtime = _runtime(stop_streak=3)

    patterns = ["order", "customer", "total", "status", "date"]
    for pattern in patterns:
        merge_result = merge_tool_result(
            state,
            "search_schema",
            search_schema(pattern, context),
            table_index=context.table_index,
        )
        if merge_result.information_gain > 0:
            agent_state["last_information_gain"] = merge_result.information_gain
        elif merge_result.streak_eligible:
            agent_state["last_information_gain"] = 0
        else:
            agent_state["last_information_gain"] = -1

        updates = middleware.after_model(agent_state, runtime)
        if updates:
            agent_state.update(updates)

    assert agent_state.get("zero_gain_streak", 0) < 3
    assert agent_state.get("jump_to") != "end"
