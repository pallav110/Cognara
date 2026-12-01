import asyncio

import pytest

from proactive_engine import router as engine_router
from proactive_engine.config import load_decision_settings
from proactive_engine.decision import (
    DecisionOutcome,
    DecisionProvider,
    DecisionProviderError,
    get_decision_provider,
)
from proactive_engine.decision.providers import (
    DisabledProvider,
    EvaluateContractProvider,
    LLMDecisionProvider,
)
from proactive_engine.executors import _analytical_from_final, _parse_frames, _rewrite_session
from proactive_engine.memory import _similarity, question_terms
from proactive_engine.sources import INDEXING, KIND_DATABASE, KIND_DOCUMENT, READY, KnowledgeSource


def _db(cid=1, name="Sales DB", tables=None):
    return KnowledgeSource(
        row_id=cid,
        kind=KIND_DATABASE,
        name=name,
        engine="mysql",
        connection_id=cid,
        profile={"tables": tables or ["orders", "customers", "payments"]},
    )


def _doc(cid=9, name="Refund policy.pdf", readiness=READY):
    return KnowledgeSource(
        row_id=cid,
        kind=KIND_DOCUMENT,
        name=name,
        engine="document",
        connection_id=cid,
        readiness=readiness,
        profile={"documents": [{"filename": name, "status": "completed", "topics": ["refunds", "returns"]}]},
    )


class _FakeProvider(DecisionProvider):
    name = "fake"

    def __init__(self, probs=None, fail=False):
        self.probs = probs or {}
        self.fail = fail
        self.calls = 0

    def available(self):
        return True

    async def evaluate(self, state, questions):
        self.calls += 1
        if self.fail:
            raise DecisionProviderError("boom")
        return DecisionOutcome(probabilities=dict(self.probs), provider=self.name)


def _plan(monkeypatch, question, sources, provider, fallback=None, **kw):
    monkeypatch.setattr(engine_router, "get_decision_provider", lambda settings=None: provider)
    monkeypatch.setattr(engine_router, "get_fallback_provider", lambda settings=None: fallback)
    return asyncio.run(
        engine_router.plan_route(
            question=question,
            sources=sources,
            history=[],
            memory_hits=kw.get("memory_hits", []),
            clarifications_used=kw.get("clarifications_used", 0),
            forced_source_keys=kw.get("forced"),
        )
    )


def test_provider_selection_is_config_only(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    for name, cls in (("typesafe", EvaluateContractProvider), ("laya", EvaluateContractProvider),
                      ("llm", LLMDecisionProvider), ("off", DisabledProvider)):
        monkeypatch.setenv("DECISION_PROVIDER", name)
        provider = get_decision_provider(load_decision_settings())
        assert isinstance(provider, cls)
        assert provider.name in {name, "off", "llm"}


def test_laya_preset_uses_gateway_and_overrides(monkeypatch):
    monkeypatch.setenv("DECISION_PROVIDER", "laya")
    monkeypatch.setenv("DECISION_API_KEY", "k")
    monkeypatch.delenv("DECISION_API_URL", raising=False)
    monkeypatch.delenv("DECISION_MODEL", raising=False)
    provider = get_decision_provider(load_decision_settings())
    assert provider.model == "typesafe-ai/laya"
    monkeypatch.setenv("DECISION_API_URL", "https://laya.example/v1/evaluate")
    monkeypatch.setenv("DECISION_MODEL", "laya-2")
    provider = get_decision_provider(load_decision_settings())
    assert provider.api_url == "https://laya.example/v1/evaluate"
    assert provider.model == "laya-2"


def test_custom_provider_by_import_path(monkeypatch):
    monkeypatch.setenv("DECISION_PROVIDER", "proactive_engine.decision.providers:LLMDecisionProvider")
    assert isinstance(get_decision_provider(load_decision_settings()), LLMDecisionProvider)


def test_single_source_skips_decision_call(monkeypatch):
    provider = _FakeProvider()
    plan = _plan(monkeypatch, "total revenue last month", [_db()], provider)
    assert plan.route == engine_router.ROUTE_SINGLE
    assert provider.calls == 0


def test_greeting_is_direct(monkeypatch):
    provider = _FakeProvider()
    plan = _plan(monkeypatch, "hello!", [_db(), _doc()], provider)
    assert plan.route == engine_router.ROUTE_DIRECT
    assert provider.calls == 0


def test_no_sources_is_direct(monkeypatch):
    plan = _plan(monkeypatch, "what is revenue", [], _FakeProvider())
    assert plan.route == engine_router.ROUTE_DIRECT
    assert "not bound" in plan.direct_reply.lower()


def test_binding_slot_is_connection_xor_group():
    from types import SimpleNamespace

    from fastapi import HTTPException

    from proactive_engine.sources import KIND_DATABASE, KIND_GROUP, _binding_slot, bind_or_create_session

    assert _binding_slot(SimpleNamespace(group_id=3, connection_id=None))[0] == KIND_GROUP
    assert _binding_slot(SimpleNamespace(group_id=None, connection_id=9))[0] == KIND_DATABASE
    try:
        _binding_slot(SimpleNamespace(group_id=None, connection_id=None))
        raise AssertionError("expected 409")
    except HTTPException as exc:
        assert exc.status_code == 409

    user = SimpleNamespace(id=1, company_id="acme")
    try:
        asyncio.run(bind_or_create_session(None, user=user, connection_id=1, group_id=2))
        raise AssertionError("expected 400")
    except HTTPException as exc:
        assert exc.status_code == 400
        assert "exactly one" in str(exc.detail)


def test_mentioned_document_short_circuits(monkeypatch):
    provider = _FakeProvider()
    plan = _plan(monkeypatch, "what does the refund policy say about returns", [_db(), _doc()], provider)
    assert [t.key for t in plan.targets] == ["doc:9"]
    assert provider.calls == 0


def test_mention_matches_underscores_as_spaces(monkeypatch):
    provider = _FakeProvider()
    doc = _doc(name="attention_is_all_you_need.pdfffff")
    plan = _plan(monkeypatch, "what does the attention is all you need paper say", [_db(), doc], provider)
    assert [t.key for t in plan.targets] == ["doc:9"]
    assert provider.calls == 0


def test_named_database_and_paper_cue_is_multi(monkeypatch):
    provider = _FakeProvider()
    doc = _doc(name="attention_is_all_you_need.pdfffff")
    plan = _plan(
        monkeypatch,
        "Does the transformer paper mention customers, and how many customers are in Maven?",
        [_db(name="Maven"), doc],
        provider,
    )
    assert {t.key for t in plan.targets} == {"db:1", "doc:9"}
    assert plan.route == engine_router.ROUTE_MULTI
    assert provider.calls == 0


def test_decision_selects_both_and_decomposes(monkeypatch):
    provider = _FakeProvider({"use__db_1": 0.91, "use__doc_9": 0.83, "needs_decomposition": 0.9, "ambiguous": 0.05})
    plan = _plan(monkeypatch, "are refunds above the allowed limit this quarter", [_db(), _doc(name="Terms.pdf")], provider)
    assert plan.route == engine_router.ROUTE_MULTI
    assert {t.key for t in plan.targets} == {"db:1", "doc:9"}
    assert plan.decompose is True
    assert plan.driver == "decision:fake"


def test_borderline_triggers_llm_tiebreak(monkeypatch):
    provider = _FakeProvider({"use__db_1": 0.52, "use__doc_9": 0.1, "needs_decomposition": 0.1, "ambiguous": 0.1})
    fallback = _FakeProvider({"use__db_1": 0.9, "use__doc_9": 0.0})
    plan = _plan(monkeypatch, "how are we doing", [_db(), _doc(name="Terms.pdf")], provider, fallback)
    assert fallback.calls == 1
    assert [t.key for t in plan.targets] == ["db:1"]
    assert plan.driver == "decision:fake+llm"


def test_provider_failure_falls_back_to_heuristic(monkeypatch):
    plan = _plan(
        monkeypatch,
        "total count of orders per month",
        [_db(), _doc(name="Terms.pdf")],
        _FakeProvider(fail=True),
        _FakeProvider(fail=True),
    )
    assert plan.driver == "heuristic"
    assert plan.targets and plan.targets[0].key == "db:1"


def test_ambiguous_asks_once_then_tries_best_effort(monkeypatch):
    probs = {"use__db_1": 0.1, "use__doc_9": 0.1, "ambiguous": 0.95}
    srcs = [_db(), _doc(name="Terms.pdf")]
    plan = _plan(monkeypatch, "that one", srcs, _FakeProvider(probs))
    assert plan.route == engine_router.ROUTE_CLARIFY
    # Budget used (resumed turn) or a remembered answer: never ask again, try instead.
    plan = _plan(monkeypatch, "that one", srcs, _FakeProvider(probs), clarifications_used=1)
    assert plan.route == engine_router.ROUTE_MULTI
    plan = _plan(monkeypatch, "that one", srcs, _FakeProvider(probs), memory_hits=[{"question": "x", "answer": "y"}])
    assert plan.route != engine_router.ROUTE_CLARIFY


def test_indexing_document_still_routable(monkeypatch):
    plan = _plan(monkeypatch, "summarise it", [_doc(readiness=INDEXING)], _FakeProvider())
    assert plan.route == engine_router.ROUTE_SINGLE


def test_clarification_choice_resolution():
    srcs = [_db(), _doc(name="Terms.pdf")]
    assert engine_router.resolve_clarification_choice("use Sales DB please", srcs) == ["db:1"]
    assert set(engine_router.resolve_clarification_choice("all", srcs)) == {"db:1", "doc:9"}
    assert engine_router.resolve_clarification_choice("hmm", srcs) is None


def test_memory_similarity():
    a = question_terms("What were total refunds for Q3 in the north region?")
    b = question_terms("total refunds Q3 north region")
    assert _similarity(a, b) > 0.6
    assert _similarity(a, question_terms("employee headcount")) == 0.0


def test_sse_frame_parsing_and_session_rewrite():
    events, rest = _parse_frames(b': keep-alive\n\ndata: {"type":"token","content":"hi"}\n\ndata: {"type":"fin', "")
    assert events == [{"type": "token", "content": "hi"}]
    events, rest = _parse_frames('al_answer","session_id":7,"payload":{"session_id":7}}\n\n', rest)
    assert events[0]["type"] == "final_answer" and rest == ""
    out = _rewrite_session(events[0], 99)
    assert out["session_id"] == 99 and out["payload"]["session_id"] == 99


def test_not_available_text_does_not_leak_exceptions():
    from proactive_engine.composer import not_available_text
    from proactive_engine.executors import FAILED, BranchResult

    result = BranchResult(
        source=_doc(),
        question="summarise",
        status=FAILED,
        error="JobsNotReadyError: jobs not ready: [('abc', 'index_missing')]",
    )
    text = not_available_text([result])
    assert "JobsNotReadyError" not in text
    assert "index_missing" not in text


def test_analytical_block_extraction():
    final = {
        "type": "final_answer",
        "response_type": "table",
        "payload": {"sql_query": "select 1", "query_result": [{"a": 1}], "columns": ["a"], "plot_type": "bar"},
    }
    block = _analytical_from_final(final)
    assert block["sql"] == "select 1" and block["rows_count"] == 1 and block["chart"]["plot_type"] == "bar"
    assert _analytical_from_final({"payload": {"content": "hi"}}) is None


@pytest.mark.parametrize("value,expected", [("1", True), ("0", False)])
def test_spice_request_override(monkeypatch, value, expected):
    from config import settings
    from services import spice_client

    monkeypatch.setattr(settings, "SPICE_ENABLED", True)
    token = spice_client.set_spice_request_override(value == "1")
    try:
        assert spice_client.spice_enabled() is expected
    finally:
        spice_client.reset_spice_request_override(token)
    assert spice_client.spice_enabled() is True
