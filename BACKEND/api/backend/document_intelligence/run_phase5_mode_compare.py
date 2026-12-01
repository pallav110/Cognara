"""Phase 5 exit: BM25 vs dense vs hybrid on full gold sets.

Adopt dense/hybrid only if pass_rate beats BM25 by > ADOPTION_MARGIN_PP.
Does not change production defaults — evidence for a go/no-go decision.

Usage:
  cd backend/backend
  PYTHONPATH=. python3 -m document_intelligence.run_phase5_mode_compare
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.run_mode_compare import compare_modes

PACKAGE = Path(__file__).resolve().parent
REPORTS = PACKAGE / "reports"

ADOPTION_MARGIN_PP = 0.05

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


def _aggregate_pass_rates(per_doc: list[dict[str, Any]], mode: str) -> tuple[int, int]:
    passed = 0
    total = 0
    for row in per_doc:
        if row.get("skipped"):
            continue
        modes = row.get("modes") or {}
        m = modes.get(mode) or {}
        n = int(m.get("n") or row.get("gold_n") or 0)
        pr = m.get("pass_rate")
        if n and pr is not None:
            passed += int(round(float(pr) * n))
            total += n
    return passed, total


def run_phase5(
    *,
    out: Path,
    top_k: int = 5,
    with_dense: bool = True,
) -> dict[str, Any]:
    per_doc: list[dict[str, Any]] = []
    dense_available_any = False
    dense_errors: list[str] = []

    for entry in GOLD_MANIFEST:
        parsed = Path(entry["parsed"])
        gold = Path(entry["gold"])
        doc_out = out.parent / f"mode_compare_{entry['doc_id']}.json"
        if not parsed.is_file():
            per_doc.append(
                {
                    "document_id": entry["doc_id"],
                    "skipped": True,
                    "reason": f"missing parsed: {parsed}",
                }
            )
            continue
        report = compare_modes(
            parsed=parsed,
            gold_path=gold,
            out=doc_out,
            top_k=top_k,
            with_dense=with_dense,
        )
        if report.get("dense_available"):
            dense_available_any = True
        if report.get("dense_error"):
            dense_errors.append(f"{entry['doc_id']}: {report['dense_error']}")
        per_doc.append(
            {
                "document_id": entry["doc_id"],
                "gold_n": report.get("gold_n"),
                "dense_available": report.get("dense_available"),
                "recommendation": report.get("recommendation"),
                "modes": {
                    m: {
                        "pass_rate": v.get("pass_rate"),
                        "hit@1": v.get("hit@1"),
                        "hit@5": v.get("hit@5"),
                        "eval_latency_s": v.get("eval_latency_s"),
                        "effective_mode": v.get("effective_mode"),
                    }
                    for m, v in (report.get("modes") or {}).items()
                },
                "report": str(doc_out),
            }
        )

    mode_names = ["bm25"]
    if dense_available_any:
        mode_names.extend(["dense", "hybrid"])

    aggregate_rates: dict[str, float] = {}
    for mode in mode_names:
        passed, total = _aggregate_pass_rates(per_doc, mode)
        aggregate_rates[mode] = round(passed / total, 4) if total else 0.0

    bm25_rate = aggregate_rates.get("bm25", 0.0)
    recommendation = "keep_bm25"
    note = (
        "BM25 remains production default on this corpus; dense/hybrid deferred. "
        "Scoped to 50 questions across Attention and BERT — not generalized to all document types."
    )
    if dense_available_any:
        hybrid_rate = aggregate_rates.get("hybrid", 0.0)
        dense_rate = aggregate_rates.get("dense", 0.0)
        if hybrid_rate > bm25_rate + ADOPTION_MARGIN_PP and hybrid_rate >= dense_rate:
            recommendation = "consider_hybrid"
            note = (
                f"hybrid aggregate pass_rate={hybrid_rate:.3f} beats BM25={bm25_rate:.3f} "
                f"by >{ADOPTION_MARGIN_PP:.0%}; weigh model download, memory, latency."
            )
        elif dense_rate > bm25_rate + ADOPTION_MARGIN_PP:
            recommendation = "consider_dense"
            note = (
                f"dense aggregate pass_rate={dense_rate:.3f} beats BM25={bm25_rate:.3f} "
                f"by >{ADOPTION_MARGIN_PP:.0%}; weigh operational cost."
            )
    elif with_dense:
        note = (
            "Dense compare skipped — fastembed unavailable. "
            "Install fastembed in doc-intel-worker image and re-run."
        )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "phase": 5,
        "top_k": top_k,
        "with_dense": with_dense,
        "dense_available": dense_available_any,
        "dense_errors": dense_errors or None,
        "corpus_scope": "attention_is_all_you_need + bert_pretraining (50 positive gold items)",
        "thresholds": {"adoption_margin_pp": ADOPTION_MARGIN_PP},
        "caveats": [
            "Results apply to the current 50-question gold set only.",
            "Dense/hybrid add model download, memory, and eval latency vs BM25.",
            "Do not generalize to long-doc, table-heavy, or multilingual corpora without re-evaluation.",
        ],
        "aggregate": {
            "gold_n": sum(int(r.get("gold_n") or 0) for r in per_doc if not r.get("skipped")),
            "pass_rates": aggregate_rates,
            "recommendation": recommendation,
            "recommendation_note": note,
            "production_default": "bm25",
            "dense_hybrid_status": (
                "deferred"
                if recommendation == "keep_bm25"
                else recommendation.replace("consider_", "evaluate_")
            ),
        },
        "documents": per_doc,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 5 batch mode compare")
    p.add_argument(
        "--out",
        type=Path,
        default=REPORTS / "phase5_mode_compare_summary.json",
    )
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--no-dense", action="store_true")
    args = p.parse_args(argv)
    summary = run_phase5(
        out=args.out,
        top_k=args.top_k,
        with_dense=not args.no_dense,
    )
    print(json.dumps(summary["aggregate"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
