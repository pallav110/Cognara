"""
KB Pipeline — Trigger Logic & Agent 8/9 Flow Tests

Tests every gate and branch changed in the Bug 1-5 fixes.

Run from api/backend/:
    python knowledge_base/test_pipeline_triggers.py
    python -m pytest knowledge_base/test_pipeline_triggers.py -v

Tests:
  T01  agent0._build_trigger_decisions  no-SOP  -> 5 keys, no agent8/9 keys
  T02  agent0._build_trigger_decisions  SOP     -> 5 keys, driven by sop_flags
  T03  agent0._build_trigger_decisions  never emits run_agent8/9 keys
  T04  pipeline._TRIGGER_KEY_MAP        role_mapping + flows absent
  T05  pipeline._should_trigger_agent   role_mapping -> False (not in map)
  T06  pipeline._should_trigger_agent   constraints  -> True when trigger set
  T07  pipeline._wrap_always_agent      always invokes agent_fn (no trigger check)
  T08  pipeline._wrap_triggered_agent   skips when trigger=False
  T09  pipeline._wrap_triggered_agent   runs when trigger=True
  T10  agent8  DDL-only branch          sop empty   -> DDL-only prompt, 1 LLM call
  T11  agent8  SOP branch               sop present -> SOP prompt, chunked LLM calls
  T12  agent9  DDL-only branch          sop empty   -> DDL-only prompt, 1 LLM call
  T13  agent9  SOP branch               sop present -> SOP prompt, chunked LLM calls
  T14  pipeline.build_pipeline()        compiles without error
"""
from __future__ import annotations

import asyncio
import os
import sys
import traceback
import types
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# sys.path — add api/backend so 'knowledge_base' is importable
# This file lives at api/backend/knowledge_base/test_pipeline_triggers.py
# Parent of parent = api/backend
# ---------------------------------------------------------------------------
_BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


# ---------------------------------------------------------------------------
# Stub heavy external packages BEFORE any knowledge_base imports.
#
# What triggers what:
#   agents/__init__.py imports ALL agents (agent0-agent12) at module level.
#   agent12_validation.py:23 does `from services.llm_provider import get_llm_lite`
#     at module level (inside a try block — still runs at import time).
#   knowledge_base/utils/llm_provider.py: `from services.llm_provider import ...`
#   langgraph_pipeline.py: `from services.table_recommendation_service import ...`
#                           `from config.database import db_manager`
#
# Parent packages (services, config) must be proper package stubs (__path__ set)
# so that Python accepts their submodule lookups without "not a package" errors.
# ---------------------------------------------------------------------------

def _pkg_stub(name: str):
    """Create a stub that behaves as a Python package (has __path__)."""
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)
    mod.__path__ = []          # marks it as a package
    mod.__package__ = name
    sys.modules[name] = mod
    return mod


def _mod_stub(name: str):
    """Create a plain stub module and register it."""
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


# -- config package ----------------------------------------------------------
_config          = _pkg_stub("config")
_config_db       = _mod_stub("config.database")
_config_db.db_manager = MagicMock()
_config_db.db_manager.SessionLocal = MagicMock(
    return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock())
)
_config.database = _config_db

_config_settings = _mod_stub("config.settings")
_config_settings.settings = MagicMock()
_config.settings = _config_settings

# -- services package --------------------------------------------------------
_services        = _pkg_stub("services")

# services.llm_provider — imported by knowledge_base/utils/llm_provider.py
# and by agent12_validation at module level (inside try block)
_svc_llm         = _mod_stub("services.llm_provider")
_svc_llm.get_llm_lite = MagicMock()
_svc_llm.get_llm      = MagicMock()
_services.llm_provider = _svc_llm

# services.table_recommendation_service — imported by langgraph_pipeline
_svc_tabrec      = _mod_stub("services.table_recommendation_service")
_svc_tabrec.recommend_tables = AsyncMock(return_value=([], []))
_svc_tabrec.refresh_connection_table_preferences = AsyncMock(return_value=([], []))
_services.table_recommendation_service = _svc_tabrec

# ---------------------------------------------------------------------------
# Minimal test runner (also works with pytest — each T* function is a test)
# ---------------------------------------------------------------------------

_results: List[tuple] = []


def _ok(name: str) -> None:
    _results.append(("PASS", name))
    print(f"  [PASS]  {name}")


def _fail(name: str, reason: str) -> None:
    _results.append(("FAIL", name, reason))
    print(f"  [FAIL]  {name}")
    print(f"          {reason}")


def _run(name: str, fn):
    try:
        if asyncio.iscoroutinefunction(fn):
            asyncio.get_event_loop().run_until_complete(fn())
        else:
            fn()
        _ok(name)
    except AssertionError as exc:
        _fail(name, str(exc))
    except Exception as exc:
        _fail(name, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()


def _summary() -> bool:
    passed = sum(1 for r in _results if r[0] == "PASS")
    failed = sum(1 for r in _results if r[0] == "FAIL")
    print(f"\n{'=' * 60}")
    print(f"  {passed} passed  |  {failed} failed  |  {len(_results)} total")
    print(f"{'=' * 60}")
    if failed:
        print("\nFailed:")
        for r in _results:
            if r[0] == "FAIL":
                print(f"  [FAIL] {r[1]}: {r[2]}")
    return failed == 0


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_llm_mock(items=None):
    """Return (mock_get_llm_lite, captured_prompts_list).

    mock_get_llm_lite: patches knowledge_base.utils.llm_provider.get_llm_lite
    captured_prompts_list: list filled with every prompt string sent to ainvoke()
    """
    captured: List[str] = []

    async def _fake_ainvoke(prompt: str):
        captured.append(prompt)
        result = MagicMock()
        result.items = items or []
        return result

    mock_structured = MagicMock()
    mock_structured.ainvoke = _fake_ainvoke

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value = mock_structured

    mock_get_llm = MagicMock(return_value=mock_llm)
    return mock_get_llm, captured


def _sample_columns() -> List[Dict[str, Any]]:
    return [
        {
            "table": "orders", "column": "manager_id", "datatype": "INT",
            "is_identifier": True, "is_foreign": True,
            "column_id": "orders.manager_id",
        },
        {
            "table": "orders", "column": "order_status", "datatype": "VARCHAR",
            "is_identifier": False, "is_foreign": False,
            "column_id": "orders.order_status",
            "is_temporal": False,
        },
        {
            "table": "orders", "column": "created_by", "datatype": "INT",
            "is_identifier": False, "is_foreign": True,
            "column_id": "orders.created_by",
        },
    ]


SHORT_SOP = "too short"
LONG_SOP = (
    "This is a standard operating procedure document that describes roles, "
    "approvals, and workflows for the procurement process. The manager must "
    "approve all purchase orders above $10,000. The procurement officer creates "
    "the PO and routes it through the approval chain. Status transitions from "
    "DRAFT to SUBMITTED to APPROVED to CLOSED."
)

# ---------------------------------------------------------------------------
# T01 — agent0._build_trigger_decisions  no-SOP
# ---------------------------------------------------------------------------

def test_T01_build_trigger_decisions_no_sop():
    from knowledge_base.agents.agent0_capability import _build_trigger_decisions

    result = _build_trigger_decisions({}, has_sop=False)

    expected_keys = {
        "run_agent4_constraints",
        "run_agent5_metrics",
        "run_agent6_derived_logic",
        "run_agent7_business_rules",
        "run_agent10_kpis",
    }
    assert set(result.keys()) == expected_keys, (
        f"Keys mismatch. Got: {set(result.keys())}"
    )
    assert all(v is False for v in result.values()), (
        f"All values should be False for no-SOP. Got: {result}"
    )


# ---------------------------------------------------------------------------
# T02 — agent0._build_trigger_decisions  SOP with flags
# ---------------------------------------------------------------------------

def test_T02_build_trigger_decisions_with_sop():
    from knowledge_base.agents.agent0_capability import _build_trigger_decisions

    sop_flags = {
        "constraints": True,
        "metrics": False,
        "derived_logic": True,
        "business_rules": False,
        "kpis": True,
    }
    result = _build_trigger_decisions(sop_flags, has_sop=True)

    assert result["run_agent4_constraints"] is True
    assert result["run_agent5_metrics"] is False
    assert result["run_agent6_derived_logic"] is True
    assert result["run_agent7_business_rules"] is False
    assert result["run_agent10_kpis"] is True
    assert len(result) == 5, f"Expected exactly 5 keys, got {len(result)}: {list(result.keys())}"


# ---------------------------------------------------------------------------
# T03 — run_agent8/9 keys must NEVER appear in trigger_decisions
# ---------------------------------------------------------------------------

def test_T03_no_agent8_9_in_trigger_decisions():
    from knowledge_base.agents.agent0_capability import _build_trigger_decisions

    for has_sop, flags in [(False, {}), (True, {"constraints": True, "flows": True, "role_mapping": True})]:
        result = _build_trigger_decisions(flags, has_sop=has_sop)
        assert "run_agent8_role_mapping" not in result, (
            f"run_agent8_role_mapping found in trigger_decisions (has_sop={has_sop})"
        )
        assert "run_agent9_flows" not in result, (
            f"run_agent9_flows found in trigger_decisions (has_sop={has_sop})"
        )


# ---------------------------------------------------------------------------
# T04 — pipeline._TRIGGER_KEY_MAP excludes role_mapping and flows
# ---------------------------------------------------------------------------

def test_T04_trigger_key_map_no_agent8_9():
    from knowledge_base.orchestrator.langgraph_pipeline import _TRIGGER_KEY_MAP

    assert "role_mapping" not in _TRIGGER_KEY_MAP, (
        "'role_mapping' still in _TRIGGER_KEY_MAP — agents 8 use _wrap_always_agent now"
    )
    assert "flows" not in _TRIGGER_KEY_MAP, (
        "'flows' still in _TRIGGER_KEY_MAP — agent 9 uses _wrap_always_agent now"
    )
    expected = {"constraints", "metrics", "derived_logic", "business_rules"}
    assert set(_TRIGGER_KEY_MAP.keys()) == expected, (
        f"_TRIGGER_KEY_MAP keys wrong. Got: {set(_TRIGGER_KEY_MAP.keys())}"
    )


# ---------------------------------------------------------------------------
# T05 — _should_trigger_agent  role_mapping -> False (not in map)
# ---------------------------------------------------------------------------

def test_T05_should_trigger_role_mapping_returns_false():
    from knowledge_base.orchestrator.langgraph_pipeline import _should_trigger_agent

    state = {
        "capabilitymap": {
            "trigger_decisions": {
                # Even if someone manually puts this in, key absent from _TRIGGER_KEY_MAP
                "run_agent8_role_mapping": True,
            }
        }
    }
    # "role_mapping" is not in _TRIGGER_KEY_MAP → falls back to agent_key itself
    # → triggers.get("role_mapping", False) → False
    result = _should_trigger_agent(state, "role_mapping")
    assert result is False, (
        f"_should_trigger_agent('role_mapping') should return False. Got: {result}"
    )


# ---------------------------------------------------------------------------
# T06 — _should_trigger_agent  constraints -> True when trigger set
# ---------------------------------------------------------------------------

def test_T06_should_trigger_constraints_returns_true():
    from knowledge_base.orchestrator.langgraph_pipeline import _should_trigger_agent

    state = {
        "capabilitymap": {
            "trigger_decisions": {
                "run_agent4_constraints": True,
            }
        }
    }
    result = _should_trigger_agent(state, "constraints")
    assert result is True, (
        f"_should_trigger_agent('constraints') should return True. Got: {result}"
    )


# ---------------------------------------------------------------------------
# T07 — _wrap_always_agent  always invokes agent_fn regardless of trigger state
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T07_wrap_always_agent_always_runs():
    from knowledge_base.orchestrator.langgraph_pipeline import _wrap_always_agent

    call_count = [0]

    async def fake_agent(state):
        call_count[0] += 1
        return {"rolemappings": [{"id": "test"}]}

    wrapped = _wrap_always_agent(fake_agent, "rolemappings", "TestAgent8")

    # Even with trigger_decisions missing entirely — should still run
    state_no_trigger = {"capabilitymap": {}}
    result = await wrapped(state_no_trigger)

    assert call_count[0] == 1, f"Agent should have been called once. call_count={call_count[0]}"
    assert result == {"rolemappings": [{"id": "test"}]}, f"Wrong result: {result}"

    # With trigger=False explicitly — should still run (no trigger check)
    state_trigger_false = {
        "capabilitymap": {
            "trigger_decisions": {"run_agent8_role_mapping": False}
        }
    }
    result2 = await wrapped(state_trigger_false)
    assert call_count[0] == 2, f"Agent should have been called again. call_count={call_count[0]}"
    assert result2 == {"rolemappings": [{"id": "test"}]}


# ---------------------------------------------------------------------------
# T08 — _wrap_triggered_agent  skips when trigger=False
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T08_wrap_triggered_agent_skips_when_false():
    from knowledge_base.orchestrator.langgraph_pipeline import _wrap_triggered_agent

    call_count = [0]

    async def fake_agent4(state):
        call_count[0] += 1
        return {"constraints": [{"id": "c1"}]}

    wrapped = _wrap_triggered_agent(fake_agent4, "constraints", "constraints", "TestAgent4")

    state = {
        "capabilitymap": {
            "trigger_decisions": {"run_agent4_constraints": False}
        }
    }
    result = await wrapped(state)

    assert call_count[0] == 0, f"Agent should not have been called. call_count={call_count[0]}"
    assert result == {"constraints": []}, f"Expected empty list result. Got: {result}"


# ---------------------------------------------------------------------------
# T09 — _wrap_triggered_agent  runs when trigger=True
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T09_wrap_triggered_agent_runs_when_true():
    from knowledge_base.orchestrator.langgraph_pipeline import _wrap_triggered_agent

    call_count = [0]

    async def fake_agent4(state):
        call_count[0] += 1
        return {"constraints": [{"id": "c1"}]}

    wrapped = _wrap_triggered_agent(fake_agent4, "constraints", "constraints", "TestAgent4")

    state = {
        "capabilitymap": {
            "trigger_decisions": {"run_agent4_constraints": True}
        }
    }
    result = await wrapped(state)

    assert call_count[0] == 1, f"Agent should have been called once. call_count={call_count[0]}"
    assert result == {"constraints": [{"id": "c1"}]}, f"Unexpected result: {result}"


# ---------------------------------------------------------------------------
# T10 — agent8  DDL-only branch when sop empty
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T10_agent8_ddl_only_branch():
    from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping

    mock_get_llm, captured_prompts = _make_llm_mock(items=[])

    state = {
        "sop": "",           # empty → DDL-only
        "columns": _sample_columns(),
        "_progress_callback": None,
    }

    with (
        patch("knowledge_base.utils.llm_provider.get_llm_lite", mock_get_llm),
        patch("knowledge_base.agents.agent8_role_mapping.dedup_records", side_effect=lambda x: x),
        patch(
            "knowledge_base.utils.embedding_text.enrich_records_with_llm_embedding_text",
            new_callable=AsyncMock,
        ),
        patch("knowledge_base.agents.agent8_role_mapping.prepare_sop_chunks") as mock_chunk,
    ):
        result = await agent8_role_mapping(state)

    # prepare_sop_chunks must NOT be called in DDL-only mode
    mock_chunk.assert_not_called()

    # Exactly 1 LLM call (DDL-only → single call, no chunking)
    assert len(captured_prompts) == 1, (
        f"Expected 1 LLM call for DDL-only mode. Got {len(captured_prompts)}"
    )

    # Prompt must be DDL-only (no "SOP Text:" section)
    prompt = captured_prompts[0]
    assert "SOP Text:" not in prompt, (
        "SOP prompt was used instead of DDL-only prompt"
    )
    assert "No SOP or business documentation is available" in prompt, (
        "DDL-only prompt marker not found in prompt"
    )

    assert "rolemappings" in result, "rolemappings key missing from result"


# ---------------------------------------------------------------------------
# T11 — agent8  SOP branch when sop present
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T11_agent8_sop_branch():
    from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping

    mock_get_llm, captured_prompts = _make_llm_mock(items=[])

    state = {
        "sop": LONG_SOP,     # present → SOP chunk mode
        "columns": _sample_columns(),
        "_progress_callback": None,
    }

    with (
        patch("knowledge_base.utils.llm_provider.get_llm_lite", mock_get_llm),
        patch("knowledge_base.agents.agent8_role_mapping.dedup_records", side_effect=lambda x: x),
        patch(
            "knowledge_base.utils.embedding_text.enrich_records_with_llm_embedding_text",
            new_callable=AsyncMock,
        ),
        patch(
            "knowledge_base.agents.agent8_role_mapping.prepare_sop_chunks",
            return_value=["chunk_one"],   # 1 chunk → 1 LLM call
        ) as mock_chunk,
    ):
        result = await agent8_role_mapping(state)

    # prepare_sop_chunks MUST be called in SOP mode
    mock_chunk.assert_called_once_with(LONG_SOP)

    # 1 LLM call per chunk
    assert len(captured_prompts) == 1, (
        f"Expected 1 LLM call (1 chunk). Got {len(captured_prompts)}"
    )

    # Prompt must be SOP prompt (contains "SOP Text:" section)
    prompt = captured_prompts[0]
    assert "SOP Text:" in prompt, (
        "DDL-only prompt was used instead of SOP prompt"
    )
    assert "No SOP or business documentation is available" not in prompt, (
        "DDL-only prompt marker found in SOP prompt — wrong branch"
    )

    assert "rolemappings" in result


# ---------------------------------------------------------------------------
# T12 — agent9  DDL-only branch when sop empty
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T12_agent9_ddl_only_branch():
    from knowledge_base.agents.agent9_flows import agent9_flows

    mock_get_llm, captured_prompts = _make_llm_mock(items=[])

    state = {
        "sop": "",           # empty → DDL-only
        "columns": _sample_columns(),
        "_progress_callback": None,
    }

    with (
        patch("knowledge_base.utils.llm_provider.get_llm_lite", mock_get_llm),
        patch("knowledge_base.agents.agent9_flows.dedup_records", side_effect=lambda x: x),
        patch(
            "knowledge_base.utils.embedding_text.enrich_records_with_llm_embedding_text",
            new_callable=AsyncMock,
        ),
        patch("knowledge_base.agents.agent9_flows.prepare_sop_chunks") as mock_chunk,
    ):
        result = await agent9_flows(state)

    mock_chunk.assert_not_called()

    assert len(captured_prompts) == 1, (
        f"Expected 1 LLM call for DDL-only mode. Got {len(captured_prompts)}"
    )

    prompt = captured_prompts[0]
    assert "SOP Text:" not in prompt, (
        "SOP prompt used instead of DDL-only prompt for agent9"
    )
    assert "No SOP or business documentation is available" in prompt, (
        "DDL-only prompt marker not found in agent9 prompt"
    )

    assert "flows" in result


# ---------------------------------------------------------------------------
# T13 — agent9  SOP branch when sop present
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_T13_agent9_sop_branch():
    from knowledge_base.agents.agent9_flows import agent9_flows

    mock_get_llm, captured_prompts = _make_llm_mock(items=[])

    state = {
        "sop": LONG_SOP,
        "columns": _sample_columns(),
        "_progress_callback": None,
    }

    with (
        patch("knowledge_base.utils.llm_provider.get_llm_lite", mock_get_llm),
        patch("knowledge_base.agents.agent9_flows.dedup_records", side_effect=lambda x: x),
        patch(
            "knowledge_base.utils.embedding_text.enrich_records_with_llm_embedding_text",
            new_callable=AsyncMock,
        ),
        patch(
            "knowledge_base.agents.agent9_flows.prepare_sop_chunks",
            return_value=["chunk_one"],
        ) as mock_chunk,
    ):
        result = await agent9_flows(state)

    mock_chunk.assert_called_once_with(LONG_SOP)

    assert len(captured_prompts) == 1, (
        f"Expected 1 LLM call (1 chunk). Got {len(captured_prompts)}"
    )

    prompt = captured_prompts[0]
    assert "SOP Text:" in prompt, (
        "DDL-only prompt used instead of SOP prompt for agent9"
    )
    assert "No SOP or business documentation is available" not in prompt

    assert "flows" in result


# ---------------------------------------------------------------------------
# T14 — build_pipeline() compiles without error
# ---------------------------------------------------------------------------

def test_T14_build_pipeline_compiles():
    try:
        from knowledge_base.orchestrator.langgraph_pipeline import build_pipeline
        pipeline = build_pipeline()
        assert pipeline is not None, "build_pipeline() returned None"
    except ImportError as exc:
        # Config/DB imports may fail outside app context — skip gracefully
        print(f"\n          [SKIP] ImportError (expected outside app context): {exc}")
        _results.append(("SKIP", "T14 build_pipeline compiles", str(exc)))
        return
    except Exception as exc:
        raise AssertionError(f"build_pipeline() raised: {type(exc).__name__}: {exc}") from exc


# ---------------------------------------------------------------------------
# Run all
# ---------------------------------------------------------------------------

_TESTS = [
    ("T01  agent0  no-SOP trigger decisions: 5 keys, all False",           test_T01_build_trigger_decisions_no_sop),
    ("T02  agent0  SOP trigger decisions: flags from sop_flags",            test_T02_build_trigger_decisions_with_sop),
    ("T03  agent0  run_agent8/9 never in trigger_decisions",                test_T03_no_agent8_9_in_trigger_decisions),
    ("T04  pipeline _TRIGGER_KEY_MAP: role_mapping + flows absent",         test_T04_trigger_key_map_no_agent8_9),
    ("T05  pipeline _should_trigger_agent: role_mapping -> False",          test_T05_should_trigger_role_mapping_returns_false),
    ("T06  pipeline _should_trigger_agent: constraints -> True",            test_T06_should_trigger_constraints_returns_true),
    ("T07  pipeline _wrap_always_agent: always runs regardless of trigger", test_T07_wrap_always_agent_always_runs),
    ("T08  pipeline _wrap_triggered_agent: skips when trigger=False",       test_T08_wrap_triggered_agent_skips_when_false),
    ("T09  pipeline _wrap_triggered_agent: runs when trigger=True",         test_T09_wrap_triggered_agent_runs_when_true),
    ("T10  agent8   DDL-only branch: DDL-only prompt, 1 call, no chunking", test_T10_agent8_ddl_only_branch),
    ("T11  agent8   SOP branch: SOP prompt, prepare_sop_chunks called",     test_T11_agent8_sop_branch),
    ("T12  agent9   DDL-only branch: DDL-only prompt, 1 call, no chunking", test_T12_agent9_ddl_only_branch),
    ("T13  agent9   SOP branch: SOP prompt, prepare_sop_chunks called",     test_T13_agent9_sop_branch),
    ("T14  pipeline build_pipeline() compiles without error",               test_T14_build_pipeline_compiles),
]


def main() -> None:
    print(f"\n{'=' * 60}")
    print("  KB Pipeline Trigger & Flow Tests")
    print(f"{'=' * 60}\n")

    for name, fn in _TESTS:
        _run(name, fn)

    ok = _summary()
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------------------
# pytest compatibility — each test_T* is auto-discovered
# ---------------------------------------------------------------------------

def test_T01(): test_T01_build_trigger_decisions_no_sop()
def test_T02(): test_T02_build_trigger_decisions_with_sop()
def test_T03(): test_T03_no_agent8_9_in_trigger_decisions()
def test_T04(): test_T04_trigger_key_map_no_agent8_9()
def test_T05(): test_T05_should_trigger_role_mapping_returns_false()
def test_T06(): test_T06_should_trigger_constraints_returns_true()
@pytest.mark.asyncio
async def test_T07(): await test_T07_wrap_always_agent_always_runs()
@pytest.mark.asyncio
async def test_T08(): await test_T08_wrap_triggered_agent_skips_when_false()
@pytest.mark.asyncio
async def test_T09(): await test_T09_wrap_triggered_agent_runs_when_true()
@pytest.mark.asyncio
async def test_T10(): await test_T10_agent8_ddl_only_branch()
@pytest.mark.asyncio
async def test_T11(): await test_T11_agent8_sop_branch()
@pytest.mark.asyncio
async def test_T12(): await test_T12_agent9_ddl_only_branch()
@pytest.mark.asyncio
async def test_T13(): await test_T13_agent9_sop_branch()
def test_T14(): test_T14_build_pipeline_compiles()


if __name__ == "__main__":
    main()
