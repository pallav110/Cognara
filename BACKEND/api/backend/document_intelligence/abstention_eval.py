"""Abstention / negative-gold evaluation for min_score calibration.

Measures false acceptance, false abstention, citation-support precision, and
rank-1 score distributions across positive, low-score positive, and negative queries.
"""
from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from document_intelligence.answer import answer_question
from document_intelligence.index import ChunkIndex, SearchMode
from document_intelligence.retrieval_eval import (
    phrase_on_expected_page,
    load_gold,
    RetrievalGoldItem,
)

GoldKind = Literal[
    "negative_unsupported",
    "negative_ambiguous",
    "positive_low_score",
]


class AbstentionGoldItem(BaseModel):
    id: str
    query: str
    document_id: str
    gold_kind: GoldKind
    expect_abstain: bool
    expected_page: int = 0
    must_find_phrase: str = ""
    split: str = ""
    """Explicit tune | holdout; empty → hash split in Phase 6 runner."""
    review_status: str = ""
    """pending | auto_verified | human_verified"""
    review_notes: str = ""
    notes: str = ""


def load_abstention_gold(path: Path) -> list[AbstentionGoldItem]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"abstention gold must be a JSON list: {path}")
    return [AbstentionGoldItem.model_validate(x) for x in data]


def _hit_chunk(hit: dict[str, Any]):
    return hit.get("chunk")


def citation_supports_item(
    item: AbstentionGoldItem,
    hits: list[dict[str, Any]],
    citations: list[str],
) -> bool:
    """True when a non-abstaining answer cites the expected page with phrase support."""
    if item.expect_abstain:
        return False
    if item.expected_page and item.must_find_phrase:
        for hit in hits:
            chunk = _hit_chunk(hit)
            if chunk is not None and phrase_on_expected_page(
                chunk, item.must_find_phrase, item.expected_page
            ):
                return True
        page_needle = f"p.{item.expected_page}"
        if citations and any(page_needle in c for c in citations):
            return True
        return False
    return bool(citations) and any("p." in c for c in citations)


def evaluate_abstention_at_threshold(
    index: ChunkIndex,
    items: list[AbstentionGoldItem],
    *,
    min_score: float,
    top_k: int = 5,
    mode: SearchMode = "bm25",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    negatives = [i for i in items if i.expect_abstain]
    positives = [i for i in items if not i.expect_abstain]

    false_accepts = 0
    false_abstains = 0
    answered = 0
    citation_supported = 0

    for item in items:
        result = answer_question(
            item.query,
            index,
            top_k=top_k,
            mode=mode,
            min_score=min_score,
        )
        abstained = bool(result.abstained)
        raw_hits = index.search(item.query, top_k=top_k, mode=mode)
        cites = list(result.citations or [])
        supported = False
        if not abstained:
            answered += 1
            supported = citation_supports_item(item, raw_hits, cites)
            if supported:
                citation_supported += 1

        if item.expect_abstain and not abstained:
            false_accepts += 1
        if not item.expect_abstain and abstained:
            false_abstains += 1

        rows.append(
            {
                "id": item.id,
                "gold_kind": item.gold_kind,
                "expect_abstain": item.expect_abstain,
                "abstained": abstained,
                "top_score": result.top_score,
                "citation_supported": supported if not abstained else None,
                "false_accept": item.expect_abstain and not abstained,
                "false_abstain": (not item.expect_abstain) and abstained,
            }
        )

    neg_n = len(negatives) or 1
    pos_n = len(positives) or 1
    return {
        "min_score": min_score,
        "n": len(items),
        "negative_n": len(negatives),
        "positive_n": len(positives),
        "false_acceptance_rate": round(false_accepts / neg_n, 4),
        "false_abstention_rate": round(false_abstains / pos_n, 4),
        "citation_support_precision": round(
            citation_supported / answered, 4
        )
        if answered
        else None,
        "answered_n": answered,
        "results": rows,
    }


def score_distribution(
    index: ChunkIndex,
    items: list[AbstentionGoldItem],
    *,
    mode: SearchMode = "bm25",
) -> dict[str, Any]:
    buckets: dict[str, list[float]] = {
        "negative_unsupported": [],
        "negative_ambiguous": [],
        "positive_low_score": [],
    }
    for item in items:
        hits = index.search(item.query, top_k=1, mode=mode)
        score = float(hits[0]["score"]) if hits and hits[0].get("score") is not None else 0.0
        buckets.setdefault(item.gold_kind, []).append(score)

    def stats(vals: list[float]) -> dict[str, Any]:
        if not vals:
            return {"n": 0}
        ordered = sorted(vals)
        return {
            "n": len(vals),
            "min": round(min(vals), 4),
            "p20": round(ordered[max(0, len(ordered) // 5)], 4),
            "median": round(statistics.median(vals), 4),
            "max": round(max(vals), 4),
            "mean": round(sum(vals) / len(vals), 4),
        }

    return {kind: stats(vals) for kind, vals in buckets.items()}


def retrieval_positive_to_abstention_items(
    items: list[RetrievalGoldItem],
) -> list[AbstentionGoldItem]:
    """Map retrieval gold to abstention positives (must not abstain)."""
    out: list[AbstentionGoldItem] = []
    for item in items:
        out.append(
            AbstentionGoldItem(
                id=f"retrieval_{item.id}",
                query=item.query,
                document_id=item.document_id,
                gold_kind="positive_low_score",
                expect_abstain=False,
                expected_page=item.expected_page,
                must_find_phrase=item.must_find_phrase,
                notes="From retrieval positive gold (full set FBR check).",
            )
        )
    return out


def pick_best_threshold(
    sweep: list[dict[str, Any]],
    *,
    max_false_acceptance: float,
    max_false_abstention: float,
    min_citation_precision: float,
) -> Optional[dict[str, Any]]:
    eligible = []
    for row in sweep:
        far = row.get("false_acceptance_rate")
        fbr = row.get("false_abstention_rate")
        cp = row.get("citation_support_precision")
        if far is None or fbr is None:
            continue
        if cp is None:
            cp = 1.0 if row.get("answered_n") == 0 else 0.0
        if (
            far <= max_false_acceptance
            and fbr <= max_false_abstention
            and cp >= min_citation_precision
        ):
            eligible.append(row)
    if not eligible:
        return None
    # Prefer lowest false acceptance, then lowest false abstention.
    return sorted(
        eligible,
        key=lambda r: (r["false_acceptance_rate"], r["false_abstention_rate"]),
    )[0]
