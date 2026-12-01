"""Unit tests for debug-trace accordion mapping (no LangSmith HTTP)."""
from datetime import datetime, timezone
from types import SimpleNamespace

from nlsql.debug_trace import (
    ACCORDION_TITLES,
    _collect_grounding_names,
    _pick_accordion_runs,
)
from nlsql.streaming import _extract_root_run_id


def test_extract_root_run_id_only_when_no_parents():
    assert _extract_root_run_id({"run_id": "abc", "parent_ids": []}) == "abc"
    assert _extract_root_run_id({"run_id": "abc", "parent_ids": ["p"]}) is None
    assert _extract_root_run_id({"parent_ids": []}) is None


def test_accordion_titles_are_full_names():
    assert ACCORDION_TITLES["phase3_assembler"] == "Phase 3 Assembler"
    assert ACCORDION_TITLES["phase4_context_validator"] == "Phase 4 Context Validator"
    assert ACCORDION_TITLES["phase5_sql_gen"] == "Phase 5 SQL Gen"
    assert ACCORDION_TITLES["synthesiser"] == "Synthesiser"
    assert "Phase 3" not in ACCORDION_TITLES.values()


def test_pick_accordion_runs_prefers_earliest_and_known_names():
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    runs = [
        SimpleNamespace(name="ChatOpenAI", start_time=t0, id="x"),
        SimpleNamespace(name="grounding", start_time=t1, id="g2"),
        SimpleNamespace(name="phase1_breakdown", start_time=t0, id="p1"),
        SimpleNamespace(name="grounding", start_time=t0, id="g1"),
    ]
    picked = _pick_accordion_runs(runs)
    assert [r.id for r in picked] == ["p1", "g1"]


def test_collect_grounding_names():
    tables, columns = _collect_grounding_names({
        "grounded_tables": ["orders", {"table": "customers"}],
        "column_context": {
            "orders": {"order_id": {}, "status": {}},
            "customers": ["customer_id"],
        },
    })
    assert tables == ["orders", "customers"]
    assert ("orders", "order_id") in columns
    assert ("orders", "status") in columns
    assert ("customers", "customer_id") in columns
