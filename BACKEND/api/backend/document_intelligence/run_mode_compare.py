"""Compare BM25 vs dense vs hybrid RRF on the same gold set.

Does not lock min_score. Dense/hybrid skipped cleanly if fastembed unavailable.

Usage:
  python3 -m document_intelligence.run_mode_compare \\
    --parsed …/attention_is_all_you_need.json \\
    --gold document_intelligence/gold/attention_retrieval.json \\
    --out document_intelligence/reports/mode_compare_attention.json
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.index import ChunkIndex
from document_intelligence.retrieval_eval import evaluate_with_search, load_gold


def _try_build_dense(pack) -> tuple[Optional[ChunkIndex], Optional[str]]:
    try:
        return ChunkIndex.build(pack, with_dense=True), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"[:300]


def compare_modes(
    *,
    parsed: Path,
    gold_path: Path,
    out: Path,
    top_k: int = 5,
    with_dense: bool = True,
) -> dict[str, Any]:
    doc = load_parsed_document(parsed)
    pack = chunk_document(doc, max_chars=4000)
    gold = load_gold(gold_path)

    bm25_index = ChunkIndex.build(pack, with_dense=False)
    dense_index: Optional[ChunkIndex] = None
    dense_error: Optional[str] = None
    if with_dense:
        dense_index, dense_error = _try_build_dense(pack)

    modes = ["bm25"]
    if dense_index is not None:
        modes.extend(["dense", "hybrid"])

    results: dict[str, Any] = {}
    for mode in modes:
        index = dense_index if mode in ("dense", "hybrid") and dense_index else bm25_index

        def search_fn(q: str, k: int, _mode=mode, _index=index):
            return _index.search_tuples(q, k, mode=_mode)  # type: ignore[arg-type]

        t0 = time.perf_counter()
        retrieval = evaluate_with_search(pack, gold, search_fn=search_fn, top_k=top_k)
        latency = round(time.perf_counter() - t0, 3)
        summary = retrieval.get("summary") or {}
        items = retrieval.get("results") or []
        n = len(items) or int(summary.get("total") or 0) or 1

        def _rate(pred) -> float:
            if not items:
                return 0.0
            return round(sum(1 for r in items if pred(r)) / len(items), 4)

        hit_at = {}
        for k in (1, 3, 5):
            hit_at[f"hit@{k}"] = _rate(
                lambda r, kk=k: (r.get("first_matching_rank") or 999) <= kk
            )

        results[mode] = {
            "pass_rate": summary.get("pass_rate"),
            **hit_at,
            "phrase_on_page_rate": _rate(
                lambda r: bool(r.get("phrase_on_expected_page_in_topk"))
            ),
            "empty_result_rate": _rate(lambda r: not (r.get("hits") or [])),
            "n": summary.get("total") or len(items),
            "eval_latency_s": latency,
            "effective_mode": index.effective_mode(mode),  # type: ignore[arg-type]
            "summary": summary,
        }

    # Simple adoption guidance — BM25 wins ties.
    recommendation = "keep_bm25"
    note = "BM25 remains the production fallback."
    if "hybrid" in results and results["bm25"].get("pass_rate") is not None:
        bm25_pr = float(results["bm25"]["pass_rate"] or 0)
        hybrid_pr = float(results["hybrid"]["pass_rate"] or 0)
        dense_pr = float((results.get("dense") or {}).get("pass_rate") or 0)
        best = max(bm25_pr, hybrid_pr, dense_pr)
        if hybrid_pr >= best and hybrid_pr > bm25_pr + 0.05:
            recommendation = "consider_hybrid"
            note = (
                f"hybrid pass_rate={hybrid_pr:.3f} beats BM25={bm25_pr:.3f} by >5pp; "
                "weigh model download, memory, latency before adopting."
            )
        elif dense_pr >= best and dense_pr > bm25_pr + 0.05:
            recommendation = "consider_dense"
            note = (
                f"dense pass_rate={dense_pr:.3f} beats BM25={bm25_pr:.3f} by >5pp; "
                "weigh operational cost before adopting."
            )

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "document_id": pack.document_id,
        "gold_path": str(gold_path),
        "gold_n": len(gold),
        "min_score_note": "Do not calibrate production min_score until gold reaches agreed size.",
        "dense_available": dense_index is not None,
        "dense_error": dense_error,
        "modes": results,
        "recommendation": recommendation,
        "recommendation_note": note,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Compare BM25 / dense / hybrid on gold")
    p.add_argument("--parsed", type=Path, required=True)
    p.add_argument("--gold", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--no-dense", action="store_true")
    args = p.parse_args(argv)
    report = compare_modes(
        parsed=args.parsed,
        gold_path=args.gold,
        out=args.out,
        top_k=args.top_k,
        with_dense=not args.no_dense,
    )
    print(
        json.dumps(
            {
                "gold_n": report["gold_n"],
                "dense_available": report["dense_available"],
                "recommendation": report["recommendation"],
                "modes": {
                    m: {"pass_rate": v.get("pass_rate"), "effective_mode": v.get("effective_mode")}
                    for m, v in (report.get("modes") or {}).items()
                },
                "out": str(args.out),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
