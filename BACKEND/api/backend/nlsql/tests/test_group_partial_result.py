"""Regression tests: a partial group answer must say it is partial.

A group query runs each member and merges the results. When one member
fails, the merge returns the surviving side only -- and the answer was
presented as if it were complete. A reader could not tell that half the
sources were missing.

The executor now reports which members failed, and the synthesiser adds a
note to the answer.
"""
from __future__ import annotations

import pytest

from nlsql.post_graph.synthesiser import _partial_result_note


class TestPartialResultNote:
    def test_a_single_failed_source_is_reported(self):
        note = _partial_result_note([{"connection_id": 2, "error": "boom"}])
        assert "incomplete" in note.lower()
        assert "one source" in note.lower()

    def test_several_failed_sources_are_counted(self):
        note = _partial_result_note(
            [{"connection_id": 2, "error": "a"}, {"connection_id": 3, "error": "b"}]
        )
        assert "incomplete" in note.lower()
        assert "2 sources" in note.lower()

    def test_no_details_still_says_something(self):
        note = _partial_result_note([])
        assert note.strip() != ""
        assert "did not contribute" in note.lower()

    def test_the_note_does_not_claim_the_sources_were_empty(self):
        """A failed member is not an empty dataset."""
        note = _partial_result_note([{"connection_id": 2, "error": "boom"}])
        assert "could not be read" in note.lower()


class TestSynthesiserPartial:
    @pytest.mark.asyncio
    async def test_a_partial_result_gets_a_note(self, monkeypatch):
        from nlsql.post_graph import synthesiser as synth

        async def _fake_llm(*args, **kwargs):
            class _R:
                content = '{"chart_type": "table", "title": "t", "summary": "Some rows."}'

            return _R()

        monkeypatch.setattr(synth, "get_llm_lite", lambda: _fake_llm)
        monkeypatch.setattr(synth, "verify_claims", lambda summary, rows: (summary, {}))

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(synth, "adispatch_custom_event", _no_event)

        state = {
            "query": "q",
            "structured_intent": {},
            "query_result": [{"a": 1}, {"a": 2}],
            "rows_count": 2,
            "partial_result": True,
            "partial_sources": [{"connection_id": 2, "error": "boom"}],
        }

        out = await synth.synthesiser_node(state)

        assert out["partial_result"] is True
        assert out["partial_sources"], "the failed member must be reported"
        summary = str(out["chart_spec"].get("summary") or "")
        assert "incomplete" in summary.lower(), (
            "the answer must tell the reader that it is partial"
        )

    @pytest.mark.asyncio
    async def test_a_complete_result_gets_no_note(self, monkeypatch):
        from nlsql.post_graph import synthesiser as synth

        async def _fake_llm(*args, **kwargs):
            class _R:
                content = '{"chart_type": "table", "title": "t", "summary": "Some rows."}'

            return _R()

        monkeypatch.setattr(synth, "get_llm_lite", lambda: _fake_llm)
        monkeypatch.setattr(synth, "verify_claims", lambda summary, rows: (summary, {}))

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(synth, "adispatch_custom_event", _no_event)

        state = {
            "query": "q",
            "structured_intent": {},
            "query_result": [{"a": 1}, {"a": 2}],
            "rows_count": 2,
        }

        out = await synth.synthesiser_node(state)

        assert not out.get("partial_result")
        summary = str(out["chart_spec"].get("summary") or "")
        assert "incomplete" not in summary.lower()

    @pytest.mark.asyncio
    async def test_an_empty_partial_result_still_says_incomplete(self, monkeypatch):
        from nlsql.post_graph import synthesiser as synth

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(synth, "adispatch_custom_event", _no_event)

        out = await synth.synthesiser_node(
            {
                "query": "q",
                "structured_intent": {},
                "query_result": [],
                "rows_count": 0,
                "partial_result": True,
                "partial_sources": [{"connection_id": 1, "error": "down"}],
            }
        )

        assert out["partial_result"] is True
        assert "incomplete" in str(out.get("final_response") or "").lower()

    @pytest.mark.asyncio
    async def test_a_partial_scalar_still_says_incomplete(self, monkeypatch):
        from nlsql.post_graph import synthesiser as synth

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(synth, "adispatch_custom_event", _no_event)

        out = await synth.synthesiser_node(
            {
                "query": "q",
                "structured_intent": {},
                "query_result": [{"total": 12}],
                "rows_count": 1,
                "partial_result": True,
                "partial_sources": [{"connection_id": 2, "error": "boom"}],
            }
        )

        assert out["partial_result"] is True
        assert "incomplete" in str((out.get("chart_spec") or {}).get("summary") or "").lower()


class TestHopExecuterKeepsSurvivors:
    @pytest.mark.asyncio
    async def test_a_failed_second_hop_keeps_the_first_hops_rows(self, monkeypatch):
        from nlsql.post_graph import group_hop_executer as hop

        async def _run_sql(engine, sql, params=None):
            if "{keys}" in sql or "hopkey_" in sql or "IN" in sql.upper():
                raise RuntimeError("second source down")
            return [{"id": 1, "name": "A"}]

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(hop, "_run_sql", _run_sql)
        monkeypatch.setattr(hop, "_pool_for", lambda cid: (int(cid), object()))
        monkeypatch.setattr(hop, "adispatch_custom_event", _no_event)

        out = await hop.group_hop_executer_node(
            {
                "hop_plan": [
                    {
                        "connection_id": 1,
                        "engine": "mysql",
                        "sql_or_query": "SELECT id, name FROM users LIMIT 500",
                        "key_field": "id",
                    },
                    {
                        "connection_id": 2,
                        "engine": "mysql",
                        "sql_or_query": "SELECT * FROM orders WHERE user_id IN ({keys})",
                        "key_field": "user_id",
                    },
                ],
                "assembled_context": {
                    "group_join_edge": {"from_field": "user_id", "to_field": "id"}
                },
            }
        )

        assert out["partial_result"] is True
        assert out["query_result"] == [{"id": 1, "name": "A"}]
        assert out["partial_sources"][0]["connection_id"] == 2
        assert out["execution_error"] is None

    @pytest.mark.asyncio
    async def test_a_failed_first_hop_does_not_query_the_second(self, monkeypatch):
        from nlsql.post_graph import group_hop_executer as hop

        seen = []

        async def _run_sql(engine, sql, params=None):
            seen.append(sql)
            raise RuntimeError("first source down")

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(hop, "_run_sql", _run_sql)
        monkeypatch.setattr(hop, "_pool_for", lambda cid: (int(cid), object()))
        monkeypatch.setattr(hop, "adispatch_custom_event", _no_event)

        out = await hop.group_hop_executer_node(
            {
                "hop_plan": [
                    {
                        "connection_id": 1,
                        "engine": "mysql",
                        "sql_or_query": "SELECT id FROM users",
                        "key_field": "id",
                    },
                    {
                        "connection_id": 2,
                        "engine": "mysql",
                        "sql_or_query": "SELECT * FROM orders WHERE user_id IN ({keys})",
                        "key_field": "user_id",
                    },
                ]
            }
        )

        assert len(seen) == 1
        assert out["partial_result"] is True
        assert out["query_result"] == []
        assert out["partial_sources"][0]["connection_id"] == 1


class TestLangGraphKeepsPartialFlags:
    @pytest.mark.asyncio
    async def test_partial_flags_survive_the_real_state_graph(self, monkeypatch):
        from langgraph.graph import END, START, StateGraph

        from nlsql.post_graph import synthesiser as synth
        from nlsql.state import NLSQLState

        async def _exec(_state):
            return {
                "query_result": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],
                "rows_count": 2,
                "partial_result": True,
                "partial_sources": [{"connection_id": 2, "error": "boom"}],
            }

        async def _fake_llm(*args, **kwargs):
            class _R:
                content = '{"chart_type": "table", "title": "t", "summary": "Some rows."}'

            return _R()

        async def _no_event(*args, **kwargs):
            return None

        monkeypatch.setattr(synth, "get_llm_lite", lambda: _fake_llm)
        monkeypatch.setattr(synth, "verify_claims", lambda summary, rows: (summary, {}))
        monkeypatch.setattr(synth, "adispatch_custom_event", _no_event)

        builder = StateGraph(NLSQLState)
        builder.add_node("group_hop_executer", _exec)
        builder.add_node("synthesiser", synth.synthesiser_node)
        builder.add_edge(START, "group_hop_executer")
        builder.add_edge("group_hop_executer", "synthesiser")
        builder.add_edge("synthesiser", END)
        graph = builder.compile()

        out = await graph.ainvoke({"query": "q", "structured_intent": {}})

        assert out.get("partial_result") is True, (
            "LangGraph must keep partial_result; declare it on NLSQLState"
        )
        assert out.get("partial_sources"), (
            "LangGraph must keep partial_sources; declare it on NLSQLState"
        )
        summary = str((out.get("chart_spec") or {}).get("summary") or "")
        assert "incomplete" in summary.lower()
