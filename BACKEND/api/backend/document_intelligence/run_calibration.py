"""BM25 / min_score calibration harness over labeled gold (BERT/Attention).

Does not invent questions — expands measurement as gold files grow toward 50–100.
Dense/hybrid evaluation is opt-in via --with-dense after BM25 is calibrated.

Usage:
  python3 -m document_intelligence.run_calibration \\
    --parsed …/attention_is_all_you_need.json \\
    --gold document_intelligence/gold/attention_retrieval.json \\
    --out document_intelligence/reports/calibration_attention.json
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.answer import answer_question
from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.index import ChunkIndex
from document_intelligence.retrieval_eval import evaluate_with_search, load_gold


def _citation_supported(answer: dict[str, Any]) -> bool:
    cites = answer.get("citations") or []
    return bool(cites) and any("p." in c for c in cites)


def calibrate(
    *,
    parsed: Path,
    gold_path: Path,
    out: Path,
    top_k: int = 5,
    mode: str = "bm25",
    with_dense: bool = False,
    min_score_grid: Optional[list[Optional[float]]] = None,
    sample_query: Optional[str] = None,
) -> dict[str, Any]:
    doc = load_parsed_document(parsed)
    pack = chunk_document(doc, max_chars=4000)
    index = ChunkIndex.build(pack, with_dense=with_dense)
    gold = load_gold(gold_path)

    def search_fn(q: str, k: int):
        return index.search_tuples(q, k, mode=mode)  # type: ignore[arg-type]

    retrieval = evaluate_with_search(pack, gold, search_fn=search_fn, top_k=top_k)

    grid = min_score_grid
    if grid is None:
        grid = [None, 0.0, 1.0, 2.0, 5.0, 10.0]

    # Score distribution at rank-1 for gold queries (helps pick min_score).
    rank1_scores: list[float] = []
    for item in gold:
        hits = index.search(item.query, top_k=1, mode=mode)  # type: ignore[arg-type]
        if hits and hits[0].get("score") is not None:
            rank1_scores.append(float(hits[0]["score"]))

    rows: list[dict[str, Any]] = []
    query = sample_query or (gold[0].query if gold else "test")
    for ms in grid:
        t0 = time.perf_counter()
        ans = answer_question(query, index, top_k=top_k, mode=mode, min_score=ms)  # type: ignore[arg-type]
        latency = round(time.perf_counter() - t0, 4)
        payload = ans.model_dump()
        rows.append(
            {
                "min_score": ms,
                "abstained": payload.get("abstained"),
                "top_score": payload.get("top_score"),
                "citation_ok": _citation_supported(payload),
                "answer_len": len(payload.get("answer") or ""),
                "latency_s": latency,
            }
        )

    # Suggested floor: below p20 of rank-1 scores so true hits rarely abstain.
    suggested = None
    if rank1_scores:
        ordered = sorted(rank1_scores)
        p20 = ordered[max(0, len(ordered) // 5)]
        suggested = round(max(0.0, p20 * 0.5), 4)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "document_id": pack.document_id,
        "gold_path": str(gold_path),
        "gold_n": len(gold),
        "gold_target_note": "Expand labeled gold toward 50–100 before locking production min_score.",
        "mode": mode,
        "with_dense": with_dense,
        "retrieval_pass_rate": (retrieval.get("summary") or {}).get("pass_rate"),
        "retrieval_summary": retrieval.get("summary"),
        "rank1_score_stats": {
            "n": len(rank1_scores),
            "min": min(rank1_scores) if rank1_scores else None,
            "max": max(rank1_scores) if rank1_scores else None,
            "mean": round(sum(rank1_scores) / len(rank1_scores), 4) if rank1_scores else None,
        },
        "suggested_min_score": suggested,
        "min_score_sweep": rows,
        "dense_deferred": not with_dense,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Calibrate BM25 min_score on gold")
    p.add_argument("--parsed", type=Path, required=True)
    p.add_argument("--gold", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--mode", default="bm25")
    p.add_argument("--with-dense", action="store_true")
    p.add_argument("--query", default=None)
    args = p.parse_args(argv)
    report = calibrate(
        parsed=args.parsed,
        gold_path=args.gold,
        out=args.out,
        top_k=args.top_k,
        mode=args.mode,
        with_dense=args.with_dense,
        sample_query=args.query,
    )
    print(
        json.dumps(
            {
                "gold_n": report["gold_n"],
                "retrieval_pass_rate": report["retrieval_pass_rate"],
                "suggested_min_score": report["suggested_min_score"],
                "out": str(args.out),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
