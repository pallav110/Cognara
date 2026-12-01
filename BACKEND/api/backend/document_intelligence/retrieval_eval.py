"""Phase-2 Slice B: labeled retrieval evaluation over ChunkPack (in-memory BM25).

Gold: expected page + phrase (strong), optional expected_chunk_id (strongest).
Phrase must appear in block/cell provenance *on that page*, not merely in a
multi-page chunk that also covers the page.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.models import ChunkPack, DocumentChunk
from document_intelligence.text_matching import stem

# search_fn(query, top_k) -> ranked (chunk, score) pairs
SearchFn = Callable[[str, int], list[tuple[DocumentChunk, float]]]

BM25_K1 = 1.5
BM25_B = 0.75
BM25_EPSILON = 0.25

try:
    from rank_bm25 import BM25Okapi

    _HAS_BM25 = True
except ImportError:  # pragma: no cover
    BM25Okapi = None  # type: ignore
    _HAS_BM25 = False


def _rank_bm25_version() -> Optional[str]:
    try:
        return importlib.metadata.version("rank-bm25")
    except importlib.metadata.PackageNotFoundError:
        return None


class RetrievalGoldItem(BaseModel):
    id: str
    query: str
    document_id: str = ""
    """If empty, use the ChunkPack document_id."""
    expected_page: int
    """1-based page that must be covered by a hit."""
    must_find_phrase: str
    """Phrase that must appear in provenance text on expected_page."""
    expected_chunk_id: str = ""
    """Optional strongest check: this exact chunk_id must appear in top-k."""
    question_type: str = ""
    """narrative | table | heading | figure — for calibration breakdown."""
    notes: str = ""


class RetrievalGoldFile(BaseModel):
    items: list[RetrievalGoldItem] = Field(default_factory=list)


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def chunk_covers_page(chunk: DocumentChunk, page: int) -> bool:
    if chunk.page_start is not None and chunk.page_end is not None:
        if chunk.page_start <= page <= chunk.page_end:
            return True
    for bc in chunk.block_citations:
        if bc.page == page:
            return True
    for tc in chunk.table_cell_citations:
        if tc.page == page:
            return True
    return False


def phrase_on_expected_page(chunk: DocumentChunk, phrase: str, page: int) -> bool:
    """True if phrase appears in block/cell text whose page == expected_page.

    Does not use the concatenated chunk.text alone — that can false-pass when a
    multi-page chunk covers the expected page but the phrase lives on another page.
    """
    if not phrase:
        return False
    for bc in chunk.block_citations:
        if bc.page == page and phrase in (bc.text or ""):
            return True
    for tc in chunk.table_cell_citations:
        if tc.page == page and phrase in (tc.text or ""):
            return True
    # Single-page chunk fallback when provenance text was not populated (legacy packs)
    if (
        chunk.page_start == page
        and chunk.page_end == page
        and phrase in (chunk.text or "")
        and not any(bc.text for bc in chunk.block_citations)
        and not chunk.table_cell_citations
    ):
        return True
    return False


class Bm25ChunkIndex:
    def __init__(
        self,
        chunks: list[DocumentChunk],
        *,
        k1: float = BM25_K1,
        b: float = BM25_B,
        epsilon: float = BM25_EPSILON,
        stemming: bool = True,
    ):
        self.chunks = chunks
        self.k1 = k1
        self.b = b
        self.epsilon = epsilon
        self.stemming = stemming
        # Both sides are reduced to stems, so a query and a document that
        # share a root match: "biasness" in the question reaches "biases" in
        # the book. Tokenizing without stemming made exact spelling the
        # retrieval key, so a question phrased with an inflection the index
        # does not contain scored near zero on the right passages.
        self._tokens = [self._terms(c.text) for c in chunks]
        if _HAS_BM25 and chunks:
            self._bm25 = BM25Okapi(self._tokens, k1=k1, b=b, epsilon=epsilon)
        else:
            self._bm25 = None

    def _terms(self, text: str) -> list[str]:
        tokens = _tokenize(text)
        if not self.stemming:
            return tokens
        return [stem(t) for t in tokens]

    def search(self, query: str, *, top_k: int = 5) -> list[tuple[DocumentChunk, float]]:
        if top_k <= 0:
            raise ValueError("top_k must be > 0")
        if not (query or "").strip():
            raise ValueError("query must be non-empty")
        if not self.chunks:
            return []
        q = self._terms(query)
        if not q:
            raise ValueError("query must contain alphanumeric tokens")
        if self._bm25 is not None:
            scores = list(self._bm25.get_scores(q))
        else:
            qset = set(q)
            scores = [float(len(qset & set(toks))) for toks in self._tokens]
        ranked = sorted(range(len(self.chunks)), key=lambda i: scores[i], reverse=True)
        out: list[tuple[DocumentChunk, float]] = []
        for i in ranked[:top_k]:
            if scores[i] <= 0 and self._bm25 is None:
                continue
            out.append((self.chunks[i], float(scores[i])))
        if not out and ranked:
            for i in ranked[:top_k]:
                out.append((self.chunks[i], float(scores[i])))
        return out


def eval_config(
    *,
    chunk_policy: str,
    max_chars: int,
    top_k: int,
    retriever: str,
    k1: float,
    b: float,
    epsilon: float,
) -> dict[str, Any]:
    return {
        "chunk_policy": chunk_policy,
        "max_chars_budget": max_chars,
        "retriever": retriever,
        "embedding_model": None,
        "embedding_version": None,
        "bm25": {
            "library": "rank_bm25.BM25Okapi" if _HAS_BM25 else "token_overlap_fallback",
            "package_version": _rank_bm25_version(),
            "available": _HAS_BM25,
            "k1": k1,
            "b": b,
            "epsilon": epsilon,
        },
        "top_k": top_k,
        "reranker": None,
        "gold_metric": (
            "hit if top-k chunk has must_find_phrase in block/cell provenance "
            "whose page == expected_page; optional expected_chunk_id must appear in top-k"
        ),
    }


def evaluate_with_search(
    pack: ChunkPack,
    gold_items: list[RetrievalGoldItem],
    search_fn: SearchFn,
    *,
    top_k: int = 5,
    config: Optional[dict[str, Any]] = None,
    caveats: Optional[list[str]] = None,
    extra_report: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Score gold against any search_fn(query, top_k) -> [(chunk, score), ...].

    Shared validation for all modes (BM25 / dense / hybrid):
    empty queries and document_id mismatches fail without calling search_fn.
    """
    if top_k <= 0:
        raise ValueError("top_k must be > 0")

    results = []
    passes = 0
    for item in gold_items:
        if not (item.query or "").strip():
            results.append(
                {
                    "id": item.id,
                    "pass": False,
                    "reason": "empty_query",
                    "first_matching_rank": None,
                }
            )
            continue
        if item.document_id and item.document_id != pack.document_id:
            results.append(
                {
                    "id": item.id,
                    "pass": False,
                    "reason": "document_id_mismatch",
                    "expected_document_id": item.document_id,
                    "pack_document_id": pack.document_id,
                    "first_matching_rank": None,
                }
            )
            continue

        hits = search_fn(item.query, top_k)
        hit_rows = []
        page_phrase_hit = False
        chunk_id_hit = False
        first_matching_rank: Optional[int] = None
        for rank, (chunk, score) in enumerate(hits, start=1):
            on_page = phrase_on_expected_page(
                chunk, item.must_find_phrase, item.expected_page
            )
            covers = chunk_covers_page(chunk, item.expected_page)
            phrase_anywhere = item.must_find_phrase in (chunk.text or "")
            if on_page:
                page_phrase_hit = True
                if first_matching_rank is None:
                    first_matching_rank = rank
            if item.expected_chunk_id and chunk.chunk_id == item.expected_chunk_id:
                chunk_id_hit = True
            hit_rows.append(
                {
                    "rank": rank,
                    "chunk_id": chunk.chunk_id,
                    "score": score,
                    "citation": chunk.citation,
                    "page_start": chunk.page_start,
                    "page_end": chunk.page_end,
                    "covers_expected_page": covers,
                    "phrase_anywhere_in_chunk": phrase_anywhere,
                    "phrase_on_expected_page": on_page,
                    "heading_text": chunk.heading_text,
                }
            )

        ok = page_phrase_hit
        if item.expected_chunk_id:
            ok = ok and chunk_id_hit
        if ok:
            passes += 1

        results.append(
            {
                "id": item.id,
                "query": item.query,
                "expected_page": item.expected_page,
                "must_find_phrase": item.must_find_phrase,
                "expected_chunk_id": item.expected_chunk_id or None,
                "pass": ok,
                "phrase_on_expected_page_in_topk": page_phrase_hit,
                "expected_chunk_id_in_topk": chunk_id_hit if item.expected_chunk_id else None,
                "first_matching_rank": first_matching_rank,
                "notes": item.notes,
                "hits": hit_rows,
            }
        )

    total = len(gold_items)
    report: dict[str, Any] = {
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "document_id": pack.document_id,
        "filename": pack.filename,
        "chunk_count": pack.chunk_count,
        "config": config or {},
        "summary": {
            "total": total,
            "passed": passes,
            "failed": total - passes,
            "pass_rate": round(passes / total, 4) if total else 0.0,
        },
        "caveats": caveats
        or [
            "phrase_anywhere_in_chunk alone is not a pass.",
            "must_find_phrase must appear in block_citations/table_cell_citations text on expected_page.",
        ],
        "results": results,
    }
    if extra_report:
        report.update(extra_report)
    return report


def evaluate_retrieval(
    pack: ChunkPack,
    gold_items: list[RetrievalGoldItem],
    *,
    top_k: int = 5,
    k1: float = BM25_K1,
    b: float = BM25_B,
    epsilon: float = BM25_EPSILON,
) -> dict[str, Any]:
    index = Bm25ChunkIndex(pack.chunks, k1=k1, b=b, epsilon=epsilon)
    retriever_name = "bm25_okapi" if _HAS_BM25 else "token_overlap"
    cfg = eval_config(
        chunk_policy=pack.policy,
        max_chars=pack.max_chars_budget,
        top_k=top_k,
        retriever=retriever_name,
        k1=k1,
        b=b,
        epsilon=epsilon,
    )

    def search_fn(query: str, k: int) -> list[tuple[DocumentChunk, float]]:
        return index.search(query, top_k=k)

    return evaluate_with_search(
        pack,
        gold_items,
        search_fn,
        top_k=top_k,
        config=cfg,
        caveats=[
            "phrase_anywhere_in_chunk alone is not a pass.",
            "must_find_phrase must appear in block_citations/table_cell_citations text on expected_page.",
            "Slice B uses lexical BM25 over chunks, not dense embeddings.",
        ],
    )


def load_gold(path: Path) -> list[RetrievalGoldItem]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [RetrievalGoldItem.model_validate(x) for x in data]
    return RetrievalGoldFile.model_validate(data).items


def load_chunk_pack(path: Path) -> ChunkPack:
    return ChunkPack.model_validate(json.loads(path.read_text(encoding="utf-8")))


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Labeled retrieval eval over chunks (Slice B)")
    p.add_argument("--chunks", type=Path, help="ChunkPack JSON from chunking.py")
    p.add_argument("--parsed", type=Path, help="Or ParsedDocument/report JSON — chunk then eval")
    p.add_argument("--gold", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--doc-id", type=str, default=None)
    p.add_argument("--max-chars", type=int, default=4000)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--bm25-k1", type=float, default=BM25_K1)
    p.add_argument("--bm25-b", type=float, default=BM25_B)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.top_k <= 0:
        print("top_k must be > 0", file=sys.stderr)
        return 2
    if args.chunks:
        pack = load_chunk_pack(args.chunks)
    elif args.parsed:
        doc = load_parsed_document(args.parsed, doc_id=args.doc_id)
        pack = chunk_document(doc, max_chars=args.max_chars)
    else:
        print("Provide --chunks or --parsed", file=sys.stderr)
        return 2

    gold = load_gold(args.gold)
    report = evaluate_retrieval(
        pack, gold, top_k=args.top_k, k1=args.bm25_k1, b=args.bm25_b
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    s = report["summary"]
    print(args.out)
    print(f"pass_rate={s['pass_rate']} passed={s['passed']}/{s['total']} top_k={args.top_k}")
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
