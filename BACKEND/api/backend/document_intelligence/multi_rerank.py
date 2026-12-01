"""Content-only reranking for multi-document retrieval (Phase 9b)."""
from __future__ import annotations

import re
from typing import Any

from document_intelligence.chunk_quality import chunk_quality_multiplier

_TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)

TEXT_BOOST = 3.0
BM25_WEIGHT = 0.1


def query_tokens(query: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(query or "")}


def _hit_text_tokens(hit: dict[str, Any]) -> set[str]:
    parts: list[str] = []
    preview = hit.get("text_preview") or ""
    parts.append(str(preview))
    chunk = hit.get("chunk")
    if chunk is not None and getattr(chunk, "text", None):
        parts.append(str(chunk.text))
    return query_tokens(" ".join(parts))


def _hit_body_text(hit: dict[str, Any]) -> str:
    chunk = hit.get("chunk")
    if chunk is not None and getattr(chunk, "text", None):
        return str(chunk.text)
    return str(hit.get("text_preview") or "")


def _hit_body_text(hit: dict[str, Any]) -> str:
    chunk = hit.get("chunk")
    if chunk is not None and getattr(chunk, "text", None):
        return str(chunk.text)
    return str(hit.get("text_preview") or "")


def _hit_is_figure(hit: dict[str, Any]) -> bool:
    """True when the hit is a figure's description rather than prose."""
    chunk = hit.get("chunk")
    if chunk is not None and getattr(chunk, "figure_id", ""):
        return True
    return bool(hit.get("figure_id"))


def rerank_score(query: str, hit: dict[str, Any]) -> float:
    """Higher = better. Chunk body overlap only; BM25 is a tie-breaker."""
    q = query_tokens(query)
    if not q:
        base = float(hit.get("score") or 0.0)
    else:
        text_overlap = len(q & _hit_text_tokens(hit))
        bm25 = float(hit.get("score") or 0.0)
        base = text_overlap * TEXT_BOOST + max(bm25, 0.0) * BM25_WEIGHT
    qual = chunk_quality_multiplier(
        _hit_body_text(hit),
        heading_text=str(hit.get("heading_text") or ""),
        query=query,
        page_start=hit.get("page_start"),
        is_figure=_hit_is_figure(hit),
    )
    return base * qual


def rerank_hit_candidates(
    query: str,
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach rerank_score and return candidates sorted best-first."""
    scored: list[dict[str, Any]] = []
    for h in candidates:
        row = dict(h)
        row["rerank_score"] = rerank_score(query, row)
        scored.append(row)
    return sorted(scored, key=lambda h: float(h.get("rerank_score") or 0.0), reverse=True)


def rerank_hits(query: str, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rerank post-search hits; reassign rank field."""
    ordered = rerank_hit_candidates(query, hits)
    for rank, h in enumerate(ordered, start=1):
        h["rank"] = rank
    return ordered


def pick_best_hit(query: str, hits: list[dict[str, Any]]) -> dict[str, Any]:
    """Select evidence hit for extractive answers (not always BM25 rank-1)."""
    if not hits:
        raise ValueError("hits must be non-empty")
    return rerank_hit_candidates(query, hits)[0]
