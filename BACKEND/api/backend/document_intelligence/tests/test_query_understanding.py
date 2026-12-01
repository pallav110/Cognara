"""Query intent routing and session-aware rewrite."""
from __future__ import annotations

from document_intelligence.query_understanding import (
    classify_intent,
    expand_vague_query_heuristic,
    greeting_response,
    rewrite_query_for_retrieval,
    understand_query,
)


def test_classify_greeting():
    assert classify_intent("hello") == "greeting"
    assert classify_intent("Hi there") == "greeting"
    assert classify_intent("thanks!") == "greeting"


def test_classify_document_question():
    assert classify_intent("what is bert") == "document"
    assert classify_intent("diff btw the both") == "document"


def test_greeting_response_not_abstain_copy():
    reply = greeting_response("hello")
    assert "document" in reply.lower()
    assert "Not enough evidence" not in reply


def test_expand_vague_followup_with_history():
    history = [
        {"role": "user", "content": "what is the BERT paper about?"},
        {"role": "assistant", "content": "BERT uses masked language modeling."},
        {"role": "user", "content": "what about attention?"},
        {"role": "assistant", "content": "The Transformer uses self-attention."},
    ]
    docs = ["bert.pdf", "attention_is_all_you_need.pdf"]
    rewritten = expand_vague_query_heuristic(
        "diff btw the both",
        documents=docs,
        session_messages=history,
    )
    assert "compare" in rewritten.lower() or "difference" in rewritten.lower()
    assert "bert" in rewritten.lower() or "attention" in rewritten.lower()


def test_rewrite_query_heuristic_without_llm():
    query, meta = rewrite_query_for_retrieval(
        "difference between them",
        documents=["bert.pdf", "attention.pdf"],
        session_messages=[
            {"role": "user", "content": "Explain BERT"},
            {"role": "assistant", "content": "BERT pre-trains with MLM."},
        ],
        llm_fn=None,
    )
    assert query != "difference between them"
    assert meta.get("heuristic_rewrite") or "compare" in query.lower()


def test_understand_query_greeting_short_circuits():
    result = understand_query("hello", documents=["a.pdf"])
    assert result.intent == "greeting"
    assert result.greeting_reply
    assert result.retrieval_query == ""


def test_in_paper_comparison_not_cross_doc():
    from document_intelligence.query_understanding import (
        infer_legacy_query_type,
        looks_like_cross_doc_compare,
    )

    assert looks_like_cross_doc_compare("comparison ELMo OpenAI GPT") is False
    assert infer_legacy_query_type("comparison ELMo OpenAI GPT") == "specific_fact"
    assert looks_like_cross_doc_compare("diff btw the both") is True
