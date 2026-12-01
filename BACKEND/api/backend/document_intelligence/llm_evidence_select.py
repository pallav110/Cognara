"""LLM selection of which retrieved chunks actually answer the question."""
from __future__ import annotations

import os
import re
from typing import Any, Callable, Optional

from document_intelligence.models import DocumentChunk

LlmFn = Callable[[str], str]

_SELECT_PROMPT = """You are selecting evidence excerpts to answer a user question.

Rules:
- Choose ONLY excerpts whose body text directly helps answer the question.
- Ignore filenames, sheet names, and citation strings when deciding.
- Do NOT choose excerpts that are test prompts, gold QA tables, or comparison rubrics unless they literally contain the factual answer.
- Prefer primary source prose over meta tables about other documents.

Question: {query}

Evidence excerpts:
{evidence}

Reply with ONLY the excerpt numbers that should be used (comma-separated, e.g. 2,4).
Reply NONE if no excerpt is useful."""

_INDEX_RE = re.compile(r"\b(\d+)\b")


def _hit_text(hit: dict[str, Any], *, limit: int = 700) -> str:
    chunk = hit.get("chunk")
    if isinstance(chunk, DocumentChunk) and chunk.text:
        return (chunk.text or "")[:limit]
    return (hit.get("text_preview") or "")[:limit]


_OVERVIEW_HINT = (
    "\nThis is an overview question — prefer abstract, introduction, and "
    "main-contribution excerpts over title pages or author lists."
)


def build_evidence_select_prompt(
    query: str,
    hits: list[dict[str, Any]],
    *,
    chunk_char_limit: int = 700,
    overview_question: bool = False,
) -> str:
    parts: list[str] = []
    for i, hit in enumerate(hits, start=1):
        parts.append(f"[{i}]\n{_hit_text(hit, limit=chunk_char_limit)}")
    evidence = "\n\n".join(parts) if parts else "(none)"
    prompt = _SELECT_PROMPT.format(query=(query or "").strip(), evidence=evidence)
    if overview_question:
        prompt += _OVERVIEW_HINT
    return prompt


def parse_selected_indices(response: str, *, max_index: int) -> list[int]:
    text = (response or "").strip().upper()
    if not text or text == "NONE" or text.startswith("NONE"):
        return []
    indices: list[int] = []
    seen: set[int] = set()
    for match in _INDEX_RE.finditer(response or ""):
        value = int(match.group(1))
        if 1 <= value <= max_index and value not in seen:
            seen.add(value)
            indices.append(value)
    return indices


def default_select_llm_fn() -> Optional[LlmFn]:
    if not os.environ.get("OPENAI_API_KEY"):
        return None
    try:
        from document_intelligence.llm_answer import default_answer_llm, invoke_answer_llm

        model = default_answer_llm()

        def complete(prompt: str) -> str:
            return invoke_answer_llm(prompt, llm=model).text

        return complete
    except Exception:
        return None


def llm_select_evidence_hits(
    query: str,
    hits: list[dict[str, Any]],
    *,
    max_hits: int = 3,
    llm_fn: Optional[LlmFn] = None,
    candidate_pool: Optional[int] = None,
    chunk_char_limit: int = 700,
    overview_question: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return hits chosen by the LLM plus selection diagnostics."""
    from document_intelligence.multi_rerank import rerank_hit_candidates
    from document_intelligence.query_understanding import looks_like_overview_query

    if not hits:
        return [], {"mode": "empty", "selected_indices": []}

    pool_size = candidate_pool or max(max_hits * 3, 8)
    ordered = rerank_hit_candidates(query, hits)[:pool_size]
    selector = llm_fn if llm_fn is not None else default_select_llm_fn()
    if selector is None:
        return ordered[:max_hits], {
            "mode": "content_rerank_fallback",
            "selected_indices": list(range(1, min(max_hits, len(ordered)) + 1)),
        }

    overview = overview_question or looks_like_overview_query(query)
    prompt = build_evidence_select_prompt(
        query,
        ordered,
        chunk_char_limit=chunk_char_limit,
        overview_question=overview,
    )
    try:
        raw = selector(prompt)
    except Exception as exc:  # noqa: BLE001
        return ordered[:max_hits], {
            "mode": "content_rerank_fallback",
            "reason": str(exc)[:200],
            "selected_indices": list(range(1, min(max_hits, len(ordered)) + 1)),
        }

    indices = parse_selected_indices(raw, max_index=len(ordered))
    if not indices:
        return [], {
            "mode": "llm",
            "raw_response": raw[:80],
            "selected_indices": [],
            "reason": "none_selected",
        }

    selected = [ordered[i - 1] for i in indices[:max_hits]]
    return selected, {
        "mode": "llm",
        "raw_response": raw[:80],
        "selected_indices": indices[:max_hits],
    }
