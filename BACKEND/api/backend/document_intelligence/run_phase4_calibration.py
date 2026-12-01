"""Phase 4 exit: batch BM25 calibration + min_score recommendation across gold sets.

Positive gold only: proves known questions retrieve evidence at a candidate min_score.
Does not validate abstention (false acceptance / false abstention) — add a negative
gold set before locking production min_score.

Usage:
  cd backend/backend
  PYTHONPATH=. python3 -m document_intelligence.run_phase4_calibration
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.run_calibration import calibrate

PACKAGE = Path(__file__).resolve().parent
REPORTS = PACKAGE / "reports"

# Phase charter thresholds — adjust only after gold review.
MIN_GOLD_FOR_MIN_SCORE_LOCK = 50
AGREED_PASS_RATE = 0.80

GOLD_MANIFEST = [
    {
        "doc_id": "attention_is_all_you_need",
        "parsed": REPORTS / "docling_2026_09_21_1125/per_doc/attention_is_all_you_need.json",
        "gold": PACKAGE / "gold/attention_retrieval.json",
    },
    {
        "doc_id": "bert_pretraining",
        "parsed": REPORTS / "docling_2026_09_21_1127/per_doc/bert_pretraining.json",
        "gold": PACKAGE / "gold/bert_retrieval.json",
    },
]


def run_phase4(
    *,
    out: Path,
    top_k: int = 5,
    with_dense: bool = False,
) -> dict[str, Any]:
    per_doc: list[dict[str, Any]] = []
    total_gold = 0
    total_passed = 0
    suggested_scores: list[float] = []

    for entry in GOLD_MANIFEST:
        parsed = Path(entry["parsed"])
        gold = Path(entry["gold"])
        doc_out = out.parent / f"calibration_{entry['doc_id']}.json"
        if not parsed.is_file():
            per_doc.append(
                {
                    "document_id": entry["doc_id"],
                    "skipped": True,
                    "reason": f"missing parsed: {parsed}",
                }
            )
            continue
        report = calibrate(
            parsed=parsed,
            gold_path=gold,
            out=doc_out,
            top_k=top_k,
            mode="bm25",
            with_dense=with_dense,
        )
        summary = report.get("retrieval_summary") or {}
        n = int(summary.get("total") or report.get("gold_n") or 0)
        passed = int(summary.get("passed") or 0)
        total_gold += n
        total_passed += passed
        sug = report.get("suggested_min_score")
        if isinstance(sug, (int, float)):
            suggested_scores.append(float(sug))
        per_doc.append(
            {
                "document_id": entry["doc_id"],
                "gold_n": n,
                "pass_rate": report.get("retrieval_pass_rate"),
                "suggested_min_score": sug,
                "report": str(doc_out),
            }
        )

    aggregate_pass_rate = round(total_passed / total_gold, 4) if total_gold else 0.0
    recommended_min_score = (
        round(min(suggested_scores), 4) if suggested_scores else None
    )
    positive_recall_gate_met = (
        total_gold >= MIN_GOLD_FOR_MIN_SCORE_LOCK
        and aggregate_pass_rate >= AGREED_PASS_RATE
    )
    # Abstention not measured — positive-only gold cannot prove unsupported queries abstain.
    production_min_score_ready = False

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "phase": 4,
        "mode": "bm25",
        "with_dense": with_dense,
        "gold_kind": "positive_only",
        "thresholds": {
            "min_gold_for_positive_recall_gate": MIN_GOLD_FOR_MIN_SCORE_LOCK,
            "agreed_pass_rate": AGREED_PASS_RATE,
        },
        "caveats": [
            "Positive gold only: measures retrieval recall on labeled questions.",
            "suggested_min_score is a candidate lower bound from rank-1 scores; not production-locked.",
            "Run run_phase4_abstention for negative gold + abstention gates before locking min_score.",
            "Gold labels aligned to parsed Docling text should be human-reviewed to avoid circular evaluation.",
        ],
        "next_step": "document_intelligence.run_phase4_abstention",
        "aggregate": {
            "gold_n": total_gold,
            "passed": total_passed,
            "pass_rate": aggregate_pass_rate,
            "suggested_min_score": recommended_min_score,
            "positive_recall_gate_met": positive_recall_gate_met,
            "production_min_score_ready": production_min_score_ready,
            # Legacy consumers must not interpret positive recall as calibration approval.
            "can_lock_min_score": production_min_score_ready,
            "min_score_lock_note": (
                f"Positive recall gate met ({total_gold} gold, {aggregate_pass_rate:.2%} pass_rate). "
                f"Candidate min_score≈{recommended_min_score}. "
                "Do not lock production min_score until negative/abstention gold is evaluated."
                if positive_recall_gate_met
                else (
                    f"Positive recall gate not met: need gold>={MIN_GOLD_FOR_MIN_SCORE_LOCK} "
                    f"and pass_rate>={AGREED_PASS_RATE} (have {total_gold} gold, "
                    f"{aggregate_pass_rate:.2%} pass_rate)."
                )
            ),
        },
        "documents": per_doc,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 4 batch calibration")
    p.add_argument(
        "--out",
        type=Path,
        default=REPORTS / "phase4_calibration_summary.json",
    )
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--with-dense", action="store_true")
    args = p.parse_args(argv)
    summary = run_phase4(out=args.out, top_k=args.top_k, with_dense=args.with_dense)
    print(json.dumps(summary["aggregate"], indent=2))
    return 0 if summary["aggregate"]["pass_rate"] >= AGREED_PASS_RATE else 1


if __name__ == "__main__":
    raise SystemExit(main())
