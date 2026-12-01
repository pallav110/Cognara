"""Pre-review abstention gold against parsed Docling output (Phase 6 step 1).

Checks negatives are not directly supported in doc text; positives retrieve
expected phrase on page. Writes review report for human sign-off.

Usage:
  PYTHONPATH=. python3 -m document_intelligence.run_review_abstention_gold
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.abstention_eval import load_abstention_gold
from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.index import ChunkIndex
from document_intelligence.retrieval_eval import phrase_on_expected_page

PACKAGE = Path(__file__).resolve().parent
REPORTS = PACKAGE / "reports"

MANIFEST = [
    {
        "document_id": "attention_is_all_you_need",
        "parsed": REPORTS / "docling_2026_09_21_1125/per_doc/attention_is_all_you_need.json",
        "abstention_gold": PACKAGE / "gold/attention_abstention.json",
    },
    {
        "document_id": "bert_pretraining",
        "parsed": REPORTS / "docling_2026_09_21_1127/per_doc/bert_pretraining.json",
        "abstention_gold": PACKAGE / "gold/bert_abstention.json",
    },
    {
        "document_id": "attention_is_all_you_need",
        "parsed": REPORTS / "docling_2026_09_21_1125/per_doc/attention_is_all_you_need.json",
        "abstention_gold": PACKAGE / "gold/abstention_holdout_expansion.json",
    },
    {
        "document_id": "bert_pretraining",
        "parsed": REPORTS / "docling_2026_09_21_1127/per_doc/bert_pretraining.json",
        "abstention_gold": PACKAGE / "gold/abstention_holdout_expansion.json",
    },
]


def review_item(
    item,
    *,
    index: ChunkIndex,
    full_text_lower: str,
    top_k: int = 5,
) -> dict[str, Any]:
    hits = index.search(item.query, top_k=top_k, mode="bm25")
    top_score = float(hits[0]["score"]) if hits and hits[0].get("score") is not None else None
    phrase_in_topk = False
    if item.expected_page and item.must_find_phrase:
        for h in hits:
            c = h.get("chunk")
            if c and phrase_on_expected_page(c, item.must_find_phrase, item.expected_page):
                phrase_in_topk = True
                break
    phrase_in_doc = (
        item.must_find_phrase.lower() in full_text_lower if item.must_find_phrase else None
    )
    flags: list[str] = []
    if item.expect_abstain:
        if phrase_in_topk:
            flags.append("negative_but_phrase_in_topk")
        if item.must_find_phrase and phrase_in_doc:
            flags.append("negative_but_phrase_in_document")
    else:
        if not phrase_in_topk:
            flags.append("positive_missing_phrase_in_topk")
    auto_ok = not flags
    return {
        "id": item.id,
        "document_id": item.document_id,
        "gold_kind": item.gold_kind,
        "expect_abstain": item.expect_abstain,
        "split": item.split or None,
        "query": item.query,
        "top_score": top_score,
        "phrase_in_topk": phrase_in_topk,
        "phrase_in_document": phrase_in_doc,
        "flags": flags,
        "auto_verified": auto_ok,
        "review_status": "auto_verified" if auto_ok else "needs_human_review",
    }


def run_review(*, out: Path) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for entry in MANIFEST:
        gold_path = Path(entry["abstention_gold"])
        parsed_path = Path(entry["parsed"])
        if not gold_path.is_file() or not parsed_path.is_file():
            continue
        items = [
            i for i in load_abstention_gold(gold_path) if i.document_id == entry["document_id"]
        ]
        if not items:
            continue
        pack = chunk_document(load_parsed_document(parsed_path), max_chars=4000)
        index = ChunkIndex.build(pack, with_dense=False)
        data = json.loads(parsed_path.read_text(encoding="utf-8"))
        full = " ".join(
            (b.get("text") or "") for b in data["normalized"]["blocks"]
        ).lower()
        for item in items:
            rows.append(review_item(item, index=index, full_text_lower=full))

    needs_human = [r for r in rows if not r["auto_verified"]]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "phase": "6_review",
        "total": len(rows),
        "auto_verified": sum(1 for r in rows if r["auto_verified"]),
        "needs_human_review": len(needs_human),
        "items": rows,
        "human_review_note": (
            "Labels are authoritative for eval; auto_verified means consistent with "
            "parsed Docling blocks, not independent PDF reading."
        ),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Review abstention gold vs parsed docs")
    p.add_argument(
        "--out",
        type=Path,
        default=REPORTS / "phase6_abstention_review.json",
    )
    args = p.parse_args(argv)
    report = run_review(out=args.out)
    print(
        json.dumps(
            {
                "total": report["total"],
                "auto_verified": report["auto_verified"],
                "needs_human_review": report["needs_human_review"],
                "out": str(args.out),
            },
            indent=2,
        )
    )
    return 0 if report["needs_human_review"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
