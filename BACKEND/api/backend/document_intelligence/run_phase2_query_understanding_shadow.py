"""Phase 2 shadow eval for query-understanding decision model.

Requires API key for live decision-model calls:
  AI_GATEWAY_API_KEY or TYPESAFE_API_KEY

Usage:
  cd backend/backend
  DOC_INTEL_DECISION_QUERY_UNDERSTANDING=shadow \\
  PYTHONPATH=. python3 -m document_intelligence.run_phase2_query_understanding_shadow
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from document_intelligence.query_understanding_eval import (
    DEFAULT_HOLDOUT_GOLD,
    compare_query_understanding_shadow_row,
    load_query_understanding_gold,
    phase2_shadow_approval_gates,
    summarize_shadow_rows,
)

PACKAGE = Path(__file__).resolve().parent
DEFAULT_OUT = PACKAGE / "reports/phase2_query_understanding_shadow.json"


def _has_api_key() -> bool:
    return bool(
        os.environ.get("AI_GATEWAY_API_KEY")
        or os.environ.get("TYPESAFE_API_KEY")
        or os.environ.get("VERCEL_AI_GATEWAY_API_KEY")
    )


def run_phase2_shadow(
    *,
    gold_path: Path,
    split: str = "holdout",
    out: Path,
) -> dict:
    items = [
        item
        for item in load_query_understanding_gold(gold_path)
        if not split or item.split == split
    ]
    rows = [compare_query_understanding_shadow_row(item) for item in items]
    summary = summarize_shadow_rows(rows)
    gates = phase2_shadow_approval_gates(summary)
    report = {
        "gold": str(gold_path),
        "split": split,
        "api_key_present": _has_api_key(),
        "summary": summary,
        "approval_gates": gates,
        "rows": rows,
        "notes": [
            "Shadow mode: retrieval_query must match legacy (off) path.",
            "target_docs is observational only — not wired to retrieval until Phase 3.",
            "Do not enable DOC_INTEL_DECISION_QUERY_UNDERSTANDING=1 until gates pass.",
        ],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Phase 2 query-understanding shadow eval")
    parser.add_argument(
        "--gold",
        type=Path,
        default=DEFAULT_HOLDOUT_GOLD,
        help="Gold JSON path",
    )
    parser.add_argument(
        "--split",
        default="holdout",
        help="Gold split bucket (holdout | tune | empty for all)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="Report output path",
    )
    args = parser.parse_args()
    if not _has_api_key():
        print(
            "WARNING: no decision-model API key set; "
            "rows will show decision_available=false and fall back to legacy."
        )
    report = run_phase2_shadow(
        gold_path=args.gold,
        split=args.split or "",
        out=args.out,
    )
    print(json.dumps(report["summary"], indent=2))
    print(json.dumps(report["approval_gates"], indent=2))
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
