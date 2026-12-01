"""SSE helpers for document /answer/stream."""
from document_intelligence.answer_stream import (
    complete_event,
    sse_data,
    token_event,
    typewriter_chunks,
)


def test_typewriter_chunks_splits_text():
    assert typewriter_chunks("abcdefghij", size=4) == ["abcd", "efgh", "ij"]
    assert typewriter_chunks("", size=4) == []


def test_sse_wrappers():
    token = token_event("hi")
    assert token.startswith("data: ")
    assert '"type": "token"' in token
    assert '"content": "hi"' in token
    assert complete_event().startswith("data: ")
    assert sse_data({"type": "thinking", "title": "x"}).endswith("\n\n")
