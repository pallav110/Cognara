"""Phase-2 exit harness: ParsedDocument → chunk → index → gold eval → answer.

Offline only. Does not wire onboarding / KB Qdrant / document_extractor.

Exit criteria (Phase 2):
  1. Chunks from BERT/Attention ParsedDocument with stable citations
  2. Retrieval gold pass_rate >= AGREED_RETRIEVAL_PASS_RATE on labeled set
  3. One end-to-end question → answer + filename p.X l.Y
  4. Long-doc cost noted (async/queue); Galaxy not a structure gate

Usage:
  python3 -m document_intelligence.run_phase2 \\
    --parsed …/per_doc/attention_is_all_you_need.json \\
    --gold document_intelligence/gold/attention_retrieval.json \\
    --out document_intelligence/reports/phase2_attention_exit.json \\
    --query "What is scaled dot-product attention?"
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.answer import answer_question
from document_intelligence.chunking import chunk_document, load_parsed_document, write_chunks_json
from document_intelligence.index import ChunkIndex
from document_intelligence.retrieval_eval import evaluate_with_search, load_gold

AGREED_RETRIEVAL_PASS_RATE = 0.8

LONG_DOC_NOTE = (
    "Galaxy-class / ~100-page magazines: Docling may take 5–10+ minutes and ~4GB RSS "
    "on CPU. Phase-2 parse/chunk must stay offline or behind an async job/queue — "
    "not a synchronous HTTP request. Weak magazine structure (page-level RAG only) "
    "is expected; BERT/Attention-class digital PDFs are the quality bar."
)

NON_GOALS = [
    "No ParsedDocument / line-semantics changes",
    "No MinerU",
    "No onboarding / document_extractor wiring",
    "No KB schema Qdrant collections (local ChunkIndex only in Phase 2)",
    "Dense/fastembed optional; BM25 is the default proven path",
    "Inline LLM citation validation deferred (controlled Sources only)",
    "min_score abstention disabled until calibrated on this gold",
]


def run_phase2(
    *,
    parsed: Path,
    gold_path: Path,
    out: Path,
    query: str,
    index_dir: Optional[Path] = None,
    max_chars: int = 4000,
    top_k: int = 5,
    mode: str = "bm25",
    doc_id: Optional[str] = None,
    with_dense: bool = False,
    min_pass_rate: float = AGREED_RETRIEVAL_PASS_RATE,
) -> dict[str, Any]:
    doc = load_parsed_document(parsed, doc_id=doc_id)
    pack = chunk_document(doc, max_chars=max_chars)
    index = ChunkIndex.build(pack, with_dense=with_dense)

    if index_dir is not None:
        index.save(index_dir)
        write_chunks_json(pack, index_dir / "chunks.json")

    gold = load_gold(gold_path)

    def search_fn(q: str, k: int):
        return index.search_tuples(q, k, mode=mode)  # type: ignore[arg-type]

    retrieval = evaluate_with_search(
        pack,
        gold,
        search_fn,
        top_k=top_k,
        config={
            **index.config(),
            "top_k": top_k,
            "requested_mode": mode,
            "effective_mode": index.effective_mode(mode),  # type: ignore[arg-type]
        },
        extra_report={
            "requested_mode": mode,
            "effective_mode": index.effective_mode(mode),  # type: ignore[arg-type]
        },
    )

    answer = answer_question(query, index, top_k=top_k, mode=mode)  # type: ignore[arg-type]
    pass_rate = float(retrieval["summary"]["pass_rate"])
    retrieval_ok = pass_rate >= min_pass_rate
    e2e_ok = bool(answer.citations) and any(
        "p." in c for c in answer.citations
    )
    chunks_ok = pack.chunk_count > 0 and all(c.citation for c in pack.chunks)

    criteria = {
        "chunks_with_citations": {
            "pass": chunks_ok,
            "chunk_count": pack.chunk_count,
            "policy": pack.policy,
        },
        "retrieval_gold": {
            "pass": retrieval_ok,
            "pass_rate": pass_rate,
            "threshold": min_pass_rate,
            "summary": retrieval["summary"],
        },
        "e2e_answer_with_page_citation": {
            "pass": e2e_ok,
            "query": query,
            "generator": answer.generator,
            "citations": answer.citations,
            "table_cell_citations": answer.table_cell_citations,
            "answer_preview": (answer.answer or "")[:500],
        },
        "long_doc_async_noted": {
            "pass": True,
            "note": LONG_DOC_NOTE,
        },
    }
    all_pass = all(c["pass"] for c in criteria.values())

    report: dict[str, Any] = {
        "phase": 2,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "exit_pass": all_pass,
        "document_id": pack.document_id,
        "filename": pack.filename,
        "parsed_path": str(parsed),
        "gold_path": str(gold_path),
        "index_dir": str(index_dir) if index_dir else None,
        "criteria": criteria,
        "non_goals": NON_GOALS,
        "retrieval_results": retrieval["results"],
        "answer": answer.model_dump(),
    }

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Phase-2 exit: chunk → index → gold → answer")
    p.add_argument("--parsed", type=Path, required=True)
    p.add_argument("--gold", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--query", type=str, required=True)
    p.add_argument("--index-dir", type=Path, default=None)
    p.add_argument("--doc-id", type=str, default=None)
    p.add_argument("--max-chars", type=int, default=4000)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--mode", choices=["bm25", "dense", "hybrid"], default="bm25")
    p.add_argument("--with-dense", action="store_true")
    p.add_argument(
        "--min-pass-rate",
        type=float,
        default=AGREED_RETRIEVAL_PASS_RATE,
        help=f"Agreed retrieval threshold (default {AGREED_RETRIEVAL_PASS_RATE})",
    )
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_phase2(
        parsed=args.parsed,
        gold_path=args.gold,
        out=args.out,
        query=args.query,
        index_dir=args.index_dir,
        max_chars=args.max_chars,
        top_k=args.top_k,
        mode=args.mode,
        doc_id=args.doc_id,
        with_dense=args.with_dense,
        min_pass_rate=args.min_pass_rate,
    )
    print(args.out)
    print(
        json.dumps(
            {
                "exit_pass": report["exit_pass"],
                "document_id": report["document_id"],
                "retrieval_pass_rate": report["criteria"]["retrieval_gold"]["pass_rate"],
                "e2e_citations": report["criteria"]["e2e_answer_with_page_citation"]["citations"],
            },
            indent=2,
        )
    )
    return 0 if report["exit_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
