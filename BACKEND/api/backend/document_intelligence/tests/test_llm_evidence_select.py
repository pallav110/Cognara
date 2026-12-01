"""LLM evidence chunk selection tests."""
from document_intelligence.llm_evidence_select import (
    build_evidence_select_prompt,
    llm_select_evidence_hits,
    parse_selected_indices,
)


def test_parse_selected_indices():
    assert parse_selected_indices("2, 4", max_index=5) == [2, 4]
    assert parse_selected_indices("NONE", max_index=3) == []


def test_llm_select_ignores_filename_and_uses_chunk_body():
    hits = [
        {
            "filename": "comparison.xlsx",
            "text_preview": "Q2 | What are BERT objectives? | MLM and NSP | bert.pdf",
            "score": 25.0,
        },
        {
            "filename": "mislabeled.pdf",
            "text_preview": "BERT pre-trains deep bidirectional representations from unlabeled text.",
            "score": 3.0,
        },
    ]
    selected, diag = llm_select_evidence_hits(
        "What is the BERT paper about?",
        hits,
        max_hits=2,
        llm_fn=lambda _prompt: "2",
    )
    assert diag["mode"] == "llm"
    assert len(selected) == 1
    assert "bidirectional" in selected[0]["text_preview"]


def test_build_evidence_select_prompt_uses_chunk_text_only():
    prompt = build_evidence_select_prompt(
        "What is BERT?",
        [{"text_preview": "BERT uses masked language modeling."}],
    )
    assert "masked language modeling" in prompt
    assert "Ignore filenames" in prompt
