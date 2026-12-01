"""Phase 4b: negative gold + abstention evaluation for production min_score.

Usage:
  cd backend/backend
  PYTHONPATH=. python3 -m document_intelligence.run_phase4_abstention
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.abstention_eval import (
    evaluate_abstention_at_threshold,
    load_abstention_gold,
    pick_best_threshold,
    retrieval_positive_to_abstention_items,
    score_distribution,
)
from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.index import ChunkIndex
from document_intelligence.retrieval_eval import load_gold

PACKAGE = Path(__file__).resolve().parent
REPORTS = PACKAGE / "reports"

CANDIDATE_MIN_SCORE = 2.783
THRESHOLD_GRID = [
    1.5,
    2.0,
    2.5,
    CANDIDATE_MIN_SCORE,
    3.0,
    3.5,
    4.0,
    4.5,
    5.0,
    5.5,
    6.0,
    6.5,
    7.0,
]

MAX_FALSE_ACCEPTANCE_RATE = 0.05
MAX_FALSE_ABSTENTION_RATE = 0.05
MIN_CITATION_SUPPORT_PRECISION = 0.90

GOLD_MANIFEST = [
    {
        "doc_id": "attention_is_all_you_need",
        "parsed": REPORTS / "docling_2026_09_21_1125/per_doc/attention_is_all_you_need.json",
        "abstention_gold": PACKAGE / "gold/attention_abstention.json",
        "retrieval_gold": PACKAGE / "gold/attention_retrieval.json",
    },
    {
        "doc_id": "bert_pretraining",
        "parsed": REPORTS / "docling_2026_09_21_1127/per_doc/bert_pretraining.json",
        "abstention_gold": PACKAGE / "gold/bert_abstention.json",
        "retrieval_gold": PACKAGE / "gold/bert_retrieval.json",
    },
]


def _aggregate_sweep(
    per_doc_sweeps: list[list[dict[str, Any]]],
    min_score: float,
) -> dict[str, Any]:
    rows = [r for sweep in per_doc_sweeps for r in sweep if r["min_score"] == min_score]
    neg_n = sum(r["negative_n"] for r in rows)
    pos_n = sum(r["positive_n"] for r in rows)
    false_accepts = sum(
        sum(1 for x in r["results"] if x.get("false_accept")) for r in rows
    )
    false_abstains = sum(
        sum(1 for x in r["results"] if x.get("false_abstain")) for r in rows
    )
    answered = sum(r["answered_n"] for r in rows)
    citation_supported = sum(
        sum(1 for x in r["results"] if x.get("citation_supported")) for r in rows
    )
    return {
        "min_score": min_score,
        "negative_n": neg_n,
        "positive_n": pos_n,
        "false_acceptance_rate": round(false_accepts / neg_n, 4) if neg_n else None,
        "false_abstention_rate": round(false_abstains / pos_n, 4) if pos_n else None,
        "citation_support_precision": round(citation_supported / answered, 4)
        if answered
        else None,
        "answered_n": answered,
    }


def run_phase4_abstention(
    *,
    out: Path,
    top_k: int = 5,
    threshold_grid: Optional[list[float]] = None,
) -> dict[str, Any]:
    grid = threshold_grid or THRESHOLD_GRID
    per_doc: list[dict[str, Any]] = []
    per_doc_sweeps: list[list[dict[str, Any]]] = []
    full_positive_checks: list[dict[str, Any]] = []

    for entry in GOLD_MANIFEST:
        parsed = Path(entry["parsed"])
        abstention_path = Path(entry["abstention_gold"])
        retrieval_path = Path(entry["retrieval_gold"])
        if not parsed.is_file():
            per_doc.append(
                {
                    "document_id": entry["doc_id"],
                    "skipped": True,
                    "reason": f"missing parsed: {parsed}",
                }
            )
            continue

        pack = chunk_document(load_parsed_document(parsed), max_chars=4000)
        index = ChunkIndex.build(pack, with_dense=False)
        abstention_items = load_abstention_gold(abstention_path)
        retrieval_items = load_gold(retrieval_path)

        sweep = [
            evaluate_abstention_at_threshold(
                index, abstention_items, min_score=ms, top_k=top_k
            )
            for ms in grid
        ]
        per_doc_sweeps.append(sweep)

        candidate_row = next(
            (r for r in sweep if r["min_score"] == CANDIDATE_MIN_SCORE), sweep[0]
        )
        per_doc.append(
            {
                "document_id": entry["doc_id"],
                "abstention_gold_n": len(abstention_items),
                "negative_n": sum(1 for i in abstention_items if i.expect_abstain),
                "positive_low_score_n": sum(
                    1 for i in abstention_items if not i.expect_abstain
                ),
                "score_distributions": score_distribution(index, abstention_items),
                "at_candidate_min_score": {
                    k: candidate_row.get(k)
                    for k in (
                        "min_score",
                        "false_acceptance_rate",
                        "false_abstention_rate",
                        "citation_support_precision",
                    )
                },
                "threshold_sweep": [
                    {
                        "min_score": r["min_score"],
                        "false_acceptance_rate": r["false_acceptance_rate"],
                        "false_abstention_rate": r["false_abstention_rate"],
                        "citation_support_precision": r["citation_support_precision"],
                    }
                    for r in sweep
                ],
            }
        )

        # Full retrieval-positive false abstention at candidate threshold.
        full_pos = retrieval_positive_to_abstention_items(retrieval_items)
        full_eval = evaluate_abstention_at_threshold(
            index, full_pos, min_score=CANDIDATE_MIN_SCORE, top_k=top_k
        )
        full_positive_checks.append(
            {
                "document_id": entry["doc_id"],
                "retrieval_positive_n": len(full_pos),
                "false_abstention_rate": full_eval["false_abstention_rate"],
            }
        )

    aggregate_sweep = [_aggregate_sweep(per_doc_sweeps, ms) for ms in grid]
    best = pick_best_threshold(
        aggregate_sweep,
        max_false_acceptance=MAX_FALSE_ACCEPTANCE_RATE,
        max_false_abstention=MAX_FALSE_ABSTENTION_RATE,
        min_citation_precision=MIN_CITATION_SUPPORT_PRECISION,
    )
    candidate_agg = next(
        (r for r in aggregate_sweep if r["min_score"] == CANDIDATE_MIN_SCORE),
        None,
    )

    total_neg = sum(r.get("negative_n", 0) for r in per_doc if not r.get("skipped"))
    total_pos_low = sum(
        r.get("positive_low_score_n", 0) for r in per_doc if not r.get("skipped")
    )
    full_pos_fbr = None
    if full_positive_checks:
        total_rp = sum(r["retrieval_positive_n"] for r in full_positive_checks)
        # Weighted average of per-doc FBR on full retrieval set at candidate score.
        weighted = sum(
            r["false_abstention_rate"] * r["retrieval_positive_n"]
            for r in full_positive_checks
        )
        full_pos_fbr = round(weighted / total_rp, 4) if total_rp else None

    production_min_score_ready = best is not None
    locked_min_score = best["min_score"] if best else None

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "phase": "4b_abstention",
        "candidate_min_score": CANDIDATE_MIN_SCORE,
        "thresholds": {
            "max_false_acceptance_rate": MAX_FALSE_ACCEPTANCE_RATE,
            "max_false_abstention_rate": MAX_FALSE_ABSTENTION_RATE,
            "min_citation_support_precision": MIN_CITATION_SUPPORT_PRECISION,
        },
        "caveats": [
            "Negative/ambiguous gold requires human review — labels are not derived from parser output.",
            "BM25 min_score alone may not abstain on lexical-overlap negatives; see score_distributions.",
            "Lock production min_score only when aggregate sweep meets all thresholds.",
        ],
        "aggregate": {
            "abstention_gold_negative_n": total_neg,
            "abstention_gold_positive_low_score_n": total_pos_low,
            "at_candidate_min_score": candidate_agg,
            "full_retrieval_positive_false_abstention_at_candidate": full_pos_fbr,
            "threshold_sweep": aggregate_sweep,
            "recommended_min_score": locked_min_score,
            "production_min_score_ready": production_min_score_ready,
            "production_min_score_lock_note": (
                f"Production min_score may be locked at {locked_min_score}."
                if production_min_score_ready
                else (
                    "No threshold in sweep meets agreed false-acceptance, false-abstention, "
                    "and citation-precision gates. Do not lock production min_score."
                )
            ),
        },
        "documents": per_doc,
        "full_retrieval_positive_checks": full_positive_checks,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 4b abstention evaluation")
    p.add_argument(
        "--out",
        type=Path,
        default=REPORTS / "phase4_abstention_summary.json",
    )
    p.add_argument("--top-k", type=int, default=5)
    args = p.parse_args(argv)
    summary = run_phase4_abstention(out=args.out, top_k=args.top_k)
    print(json.dumps(summary["aggregate"], indent=2))
    return 0 if summary["aggregate"]["production_min_score_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
