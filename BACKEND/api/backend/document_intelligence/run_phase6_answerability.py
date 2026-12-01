"""Phase 6: evidence-based answerability vs BM25-only abstention.

Tunes gate parameters on a held-in split; reports metrics on held-out labels only.
Does not enable production gates until holdout meets agreed thresholds.

Usage:
  cd backend/backend
  PYTHONPATH=. python3 -m document_intelligence.run_phase6_answerability
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.abstention_eval import (
    AbstentionGoldItem,
    citation_supports_item,
    load_abstention_gold,
    retrieval_positive_to_abstention_items,
)
from document_intelligence.answer import answer_question
from document_intelligence.answerability import evaluate_answerability_config
from document_intelligence.llm_answerability import (
    compare_jev_shadow_rows,
    llm_evidence_answerable,
    openai_answerability_fn,
)
from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.index import ChunkIndex
from document_intelligence.retrieval_eval import load_gold, phrase_on_expected_page

PACKAGE = Path(__file__).resolve().parent
REPORTS = PACKAGE / "reports"

MAX_FALSE_ACCEPTANCE_RATE = 0.05
MAX_FALSE_ABSTENTION_RATE = 0.05
MIN_CITATION_SUPPORT_PRECISION = 0.90
CANDIDATE_MIN_SCORE = 2.783
HOLDOUT_MOD = 10
HOLDOUT_CUTOFF = 7  # id hash % 10 >= 7 → holdout (~30%)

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

HOLDOUT_EXPANSION_GOLD = PACKAGE / "gold/abstention_holdout_expansion.json"

TUNE_GRID = [
    {"min_distinctive_terms": t, "min_coverage_ratio": r, "min_top_score": s}
    for t in (2, 3, 4)
    for r in (0.34, 0.5, 0.67, 0.75)
    for s in (None, CANDIDATE_MIN_SCORE, 4.5)
]


def _split_bucket(item: AbstentionGoldItem) -> str:
    if item.split in ("tune", "holdout"):
        return item.split
    h = int(hashlib.md5(item.id.encode("utf-8")).hexdigest(), 16)
    return "holdout" if (h % HOLDOUT_MOD) >= HOLDOUT_CUTOFF else "tune"


def _phrase_hit(item: AbstentionGoldItem, hits: list[dict[str, Any]]) -> bool:
    if not item.expected_page or not item.must_find_phrase:
        return False
    for hit in hits:
        chunk = hit.get("chunk")
        if chunk is not None and phrase_on_expected_page(
            chunk, item.must_find_phrase, item.expected_page
        ):
            return True
    return False


def _collect_items() -> list[tuple[str, AbstentionGoldItem, ChunkIndex]]:
    rows: list[tuple[str, AbstentionGoldItem, ChunkIndex]] = []
    for entry in GOLD_MANIFEST:
        parsed = Path(entry["parsed"])
        if not parsed.is_file():
            continue
        pack = chunk_document(load_parsed_document(parsed), max_chars=4000)
        index = ChunkIndex.build(pack, with_dense=False)
        for item in load_abstention_gold(Path(entry["abstention_gold"])):
            rows.append((entry["doc_id"], item, index))
        if HOLDOUT_EXPANSION_GOLD.is_file():
            for item in load_abstention_gold(HOLDOUT_EXPANSION_GOLD):
                if item.document_id == entry["doc_id"]:
                    rows.append((entry["doc_id"], item, index))
        for item in retrieval_positive_to_abstention_items(
            load_gold(Path(entry["retrieval_gold"]))
        ):
            rows.append((entry["doc_id"], item, index))
    return rows


def _eval_answer_path(
    item: AbstentionGoldItem,
    index: ChunkIndex,
    *,
    min_score: Optional[float],
    evidence_gate: bool,
    min_distinctive_terms: int = 3,
    min_coverage_ratio: float = 0.67,
    llm_answerability_gate: bool = False,
    llm_answerability_fn=None,
    top_k: int = 5,
) -> dict[str, Any]:
    result = answer_question(
        item.query,
        index,
        top_k=top_k,
        mode="bm25",
        min_score=min_score,
        evidence_gate=evidence_gate,
        min_distinctive_terms=min_distinctive_terms,
        min_coverage_ratio=min_coverage_ratio,
        llm_answerability_gate=llm_answerability_gate,
        llm_answerability_fn=llm_answerability_fn,
    )
    hits = index.search(item.query, top_k=top_k, mode="bm25")
    abstained = bool(result.abstained)
    supported = False
    if not abstained:
        supported = citation_supports_item(item, hits, list(result.citations or []))
    return {
        "abstained": abstained,
        "supported": supported,
        "generator": result.generator,
        "top_score": result.top_score,
    }


def _metrics_from_rows(
    items: list[AbstentionGoldItem],
    outcomes: list[dict[str, Any]],
) -> dict[str, Any]:
    false_accepts = false_abstains = 0
    neg_n = pos_n = 0
    answered = citation_supported = 0
    for item, out in zip(items, outcomes):
        if item.expect_abstain:
            neg_n += 1
            if not out["abstained"]:
                false_accepts += 1
        else:
            pos_n += 1
            if out["abstained"]:
                false_abstains += 1
        if not out["abstained"]:
            answered += 1
            if out["supported"]:
                citation_supported += 1
    return {
        "n": len(items),
        "negative_n": neg_n,
        "positive_n": pos_n,
        "false_acceptance_rate": round(false_accepts / neg_n, 4) if neg_n else None,
        "false_abstention_rate": round(false_abstains / pos_n, 4) if pos_n else None,
        "citation_support_precision": round(citation_supported / answered, 4)
        if answered
        else None,
        "answered_n": answered,
    }


def _meets_gates(m: dict[str, Any]) -> bool:
    far = m.get("false_acceptance_rate")
    fbr = m.get("false_abstention_rate")
    cp = m.get("citation_support_precision")
    if far is None or fbr is None:
        return False
    if cp is None:
        cp = 1.0 if m.get("answered_n") == 0 else 0.0
    return (
        far <= MAX_FALSE_ACCEPTANCE_RATE
        and fbr <= MAX_FALSE_ABSTENTION_RATE
        and cp >= MIN_CITATION_SUPPORT_PRECISION
    )


def _pick_best_tune(
    tune_items: list[tuple[AbstentionGoldItem, ChunkIndex]],
) -> Optional[dict[str, Any]]:
    best: Optional[dict[str, Any]] = None
    for cfg in TUNE_GRID:
        items = [t[0] for t in tune_items]
        # Group by index (per document)
        outcomes: list[dict[str, Any]] = []
        for item, index in tune_items:
            outcomes.append(
                _eval_answer_path(
                    item,
                    index,
                    min_score=cfg["min_top_score"],
                    evidence_gate=True,
                    min_distinctive_terms=cfg["min_distinctive_terms"],
                    min_coverage_ratio=cfg["min_coverage_ratio"],
                )
            )
        m = _metrics_from_rows(items, outcomes)
        row = {**cfg, **m, "strategy": "evidence_gate"}
        if not _meets_gates(m):
            continue
        if best is None or (
            m["false_acceptance_rate"],
            m["false_abstention_rate"],
        ) < (
            best["false_acceptance_rate"],
            best["false_abstention_rate"],
        ):
            best = row
    return best


def _jev_calibrate_threshold(
    rows: list[dict[str, Any]],
    *,
    max_false_acceptance_rate: float = MAX_FALSE_ACCEPTANCE_RATE,
    max_false_abstention_rate: float = MAX_FALSE_ABSTENTION_RATE,
) -> Optional[dict[str, Any]]:
    """Pick lowest false-abstention threshold meeting false-acceptance gate."""
    with_prob = [r for r in rows if r.get("jev_probability") is not None]
    if not with_prob:
        return None
    best: Optional[dict[str, Any]] = None
    for thr_i in range(1, 100):
        thr = round(thr_i / 100, 2)
        neg = [r for r in with_prob if r["expect_abstain"]]
        pos = [r for r in with_prob if not r["expect_abstain"]]
        if not neg or not pos:
            continue
        fa = sum(1 for r in neg if (r["jev_probability"] or 0) >= thr) / len(neg)
        f_ab = sum(1 for r in pos if (r["jev_probability"] or 0) < thr) / len(pos)
        if fa <= max_false_acceptance_rate and f_ab <= max_false_abstention_rate:
            cand = {
                "threshold": thr,
                "false_acceptance_rate": round(fa, 4),
                "false_abstention_rate": round(f_ab, 4),
            }
            if best is None or f_ab < best["false_abstention_rate"]:
                best = cand
    return best


def _jev_shadow_holdout_report(
    holdout_pairs: list[tuple[AbstentionGoldItem, ChunkIndex]],
    *,
    llm_fn,
    top_k: int,
    threshold: Optional[float] = None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for item, index in holdout_pairs:
        hits = index.search(item.query, top_k=top_k, mode="bm25")
        row = compare_jev_shadow_rows(
            item.query,
            hits,
            llm_fn=llm_fn,
            top_k=top_k,
            threshold=threshold,
        )
        row["item_id"] = item.id
        row["expect_abstain"] = item.expect_abstain
        rows.append(row)

    with_prob = [r for r in rows if r.get("jev_probability") is not None]
    with_jev = [r for r in rows if r.get("jev_decision") is not None]
    agreements = [r for r in with_jev if r.get("agreement") is True]
    legacy_false_accepts = [
        r for r in rows if r["expect_abstain"] and r["legacy_decision"]
    ]
    jev_false_accepts = [
        r
        for r in with_jev
        if r["expect_abstain"] and r.get("jev_decision")
    ]
    legacy_false_abstains = [
        r for r in rows if not r["expect_abstain"] and not r["legacy_decision"]
    ]
    jev_false_abstains = [
        r
        for r in with_jev
        if not r["expect_abstain"] and not r.get("jev_decision")
    ]
    neg_n = sum(1 for r in rows if r["expect_abstain"])
    pos_n = sum(1 for r in rows if not r["expect_abstain"])
    calibrated = _jev_calibrate_threshold(rows) if threshold is None else None
    return {
        "n": len(rows),
        "threshold": threshold,
        "jev_probability_n": len(with_prob),
        "jev_available_n": len(with_jev),
        "calibrated_threshold": calibrated,
        "agreement_rate": round(len(agreements) / len(with_jev), 4) if with_jev else None,
        "legacy_false_acceptance_rate": round(len(legacy_false_accepts) / neg_n, 4)
        if neg_n
        else None,
        "jev_false_acceptance_rate": round(len(jev_false_accepts) / neg_n, 4)
        if neg_n and with_jev
        else None,
        "legacy_false_abstention_rate": round(len(legacy_false_abstains) / pos_n, 4)
        if pos_n
        else None,
        "jev_false_abstention_rate": round(len(jev_false_abstains) / pos_n, 4)
        if pos_n and with_jev
        else None,
        "rows_sample": rows[:10],
    }


def run_phase6(
    *,
    out: Path,
    top_k: int = 5,
    jev_shadow: bool = False,
    jev_threshold: Optional[float] = None,
) -> dict[str, Any]:
    all_rows = _collect_items()
    tune_rows = [
        (doc, item, idx)
        for doc, item, idx in all_rows
        if _split_bucket(item) == "tune"
    ]
    holdout_rows = [
        (doc, item, idx)
        for doc, item, idx in all_rows
        if _split_bucket(item) == "holdout"
    ]
    tune_pairs = [(item, idx) for _, item, idx in tune_rows]
    holdout_pairs = [(item, idx) for _, item, idx in holdout_rows]

    # Tune evidence gate on held-in set (gate-only eval helper for speed).
    tune_by_doc: dict[str, tuple[ChunkIndex, list[AbstentionGoldItem]]] = {}
    for doc, item, idx in tune_rows:
        tune_by_doc.setdefault(doc, (idx, []))[1].append(item)

    tune_sweep: list[dict[str, Any]] = []
    best_cfg: Optional[dict[str, Any]] = None
    for cfg in TUNE_GRID:
        agg_items: list[AbstentionGoldItem] = []
        agg_metrics: list[dict[str, Any]] = []
        for _doc, (index, items) in tune_by_doc.items():
            rep = evaluate_answerability_config(
                index,
                items,
                expect_abstain_fn=lambda i: i.expect_abstain,
                query_fn=lambda i: i.query,
                phrase_hit_fn=_phrase_hit,
                top_k=top_k,
                min_distinctive_terms=cfg["min_distinctive_terms"],
                min_coverage_ratio=cfg["min_coverage_ratio"],
                min_top_score=cfg["min_top_score"],
                use_phrase_oracle=False,
            )
            agg_items.extend(items)
            agg_metrics.append(rep)
        # Weighted aggregate across docs
        neg_n = sum(r["negative_n"] for r in agg_metrics)
        pos_n = sum(r["positive_n"] for r in agg_metrics)
        fa = sum(
            (r["false_acceptance_rate"] or 0) * r["negative_n"] for r in agg_metrics
        )
        fb = sum(
            (r["false_abstention_rate"] or 0) * r["positive_n"] for r in agg_metrics
        )
        ans = sum(r["answered_n"] for r in agg_metrics)
        cp_num = sum(
            (r["citation_support_precision"] or 0) * r["answered_n"] for r in agg_metrics
        )
        merged = {
            **cfg,
            "tune_n": len(agg_items),
            "false_acceptance_rate": round(fa / neg_n, 4) if neg_n else None,
            "false_abstention_rate": round(fb / pos_n, 4) if pos_n else None,
            "citation_support_precision": round(cp_num / ans, 4) if ans else None,
        }
        tune_sweep.append(merged)
        if _meets_gates(merged) and (
            best_cfg is None
            or (merged["false_acceptance_rate"], merged["false_abstention_rate"])
            < (best_cfg["false_acceptance_rate"], best_cfg["false_abstention_rate"])
        ):
            best_cfg = merged

    # Default tuned config if none meet gates: lowest FAR on tune set
    if best_cfg is None and tune_sweep:
        best_cfg = min(
            tune_sweep,
            key=lambda r: (
                r["false_acceptance_rate"] or 1.0,
                r["false_abstention_rate"] or 1.0,
            ),
        )

    llm_fn = openai_answerability_fn()
    llm_mode = "openai" if llm_fn is not None else "offline_strict"

    strategies = [
        ("baseline_bm25", {"min_score": None, "evidence_gate": False}),
        ("bm25_min_score_only", {"min_score": CANDIDATE_MIN_SCORE, "evidence_gate": False}),
        (
            "evidence_gate_tuned",
            {
                "min_score": best_cfg.get("min_top_score") if best_cfg else None,
                "evidence_gate": True,
                "min_distinctive_terms": best_cfg.get("min_distinctive_terms", 3)
                if best_cfg
                else 3,
                "min_coverage_ratio": best_cfg.get("min_coverage_ratio", 0.67)
                if best_cfg
                else 0.67,
            },
        ),
        (
            "llm_answerability",
            {
                "min_score": None,
                "evidence_gate": False,
                "llm_answerability_gate": True,
                "llm_answerability_fn": llm_fn,
            },
        ),
    ]

    holdout_compare: dict[str, Any] = {}
    for name, kwargs in strategies:
        items = [p[0] for p in holdout_pairs]
        t0 = time.perf_counter()
        outcomes = [
            _eval_answer_path(item, index, top_k=top_k, **kwargs)
            for item, index in holdout_pairs
        ]
        latency_s = round(time.perf_counter() - t0, 4)
        m = _metrics_from_rows(items, outcomes)
        m["eval_latency_s"] = latency_s
        m["per_query_latency_ms"] = round(1000 * latency_s / len(items), 2) if items else None
        holdout_compare[name] = m

    tuned_meets_tune = bool(best_cfg and _meets_gates(best_cfg))
    holdout_evidence = holdout_compare.get("evidence_gate_tuned", {})
    holdout_llm = holdout_compare.get("llm_answerability", {})
    production_ready = (
        tuned_meets_tune
        and _meets_gates(holdout_evidence)
        and _meets_gates(holdout_llm)
    )

    jev_shadow_report = None
    if jev_shadow:
        jev_shadow_report = _jev_shadow_holdout_report(
            holdout_pairs,
            llm_fn=llm_fn,
            top_k=top_k,
            threshold=jev_threshold,
        )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "phase": 6,
        "thresholds": {
            "max_false_acceptance_rate": MAX_FALSE_ACCEPTANCE_RATE,
            "max_false_abstention_rate": MAX_FALSE_ABSTENTION_RATE,
            "min_citation_support_precision": MIN_CITATION_SUPPORT_PRECISION,
        },
        "split": {
            "method": "explicit item.split when set; else md5(id) hash",
            "holdout_expansion_gold": str(HOLDOUT_EXPANSION_GOLD),
            "tune_n": len(tune_pairs),
            "holdout_n": len(holdout_pairs),
        },
        "llm_answerability": {
            "mode": llm_mode,
            "openai_available": llm_fn is not None,
            "note": (
                "Set OPENAI_API_KEY for live LLM eval; otherwise offline_strict rules apply."
            ),
        },
        "tune": {
            "grid_size": len(TUNE_GRID),
            "best_config": best_cfg,
            "meets_gates_on_tune": tuned_meets_tune,
            "sweep_sample": tune_sweep[:5],
        },
        "holdout_comparison": holdout_compare,
        "jev_shadow": jev_shadow_report,
        "recommendation": {
            "enable_evidence_gate_in_production": production_ready,
            "preferred_strategy": (
                "llm_answerability"
                if production_ready and _meets_gates(holdout_llm)
                else (
                    "evidence_gate_tuned"
                    if production_ready
                    else "baseline_bm25 (no score gate; abstention unresolved)"
                )
            ),
            "note": (
                "Phase 6 experiment complete. Enable evidence gate only after "
                "holdout meets all gates on human-reviewed labels."
                if not production_ready
                else "Holdout gates passed — proceed to staged rollout with latency monitoring."
            ),
        },
        "caveats": [
            "Tune and holdout splits are by item id hash — not document-level.",
            "Citation precision uses page/phrase gold; not independent claim verification.",
            "Cross-paper lexical overlap remains hard for token-coverage gates alone.",
            "Hindi OCR deferred (Phase 7).",
        ],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 6 answerability evaluation")
    p.add_argument(
        "--out",
        type=Path,
        default=REPORTS / "phase6_answerability_summary.json",
    )
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument(
        "--jev-shadow",
        action="store_true",
        help="Compare Jev vs legacy answerability on holdout (requires API key).",
    )
    p.add_argument(
        "--jev-threshold",
        type=float,
        default=None,
        help="Optional threshold for Jev shadow false-accept/abstain rates.",
    )
    args = p.parse_args(argv)
    summary = run_phase6(
        out=args.out,
        top_k=args.top_k,
        jev_shadow=args.jev_shadow,
        jev_threshold=args.jev_threshold,
    )
    print(json.dumps(summary["recommendation"], indent=2))
    print(json.dumps(summary["holdout_comparison"], indent=2))
    return 0 if summary["recommendation"]["enable_evidence_gate_in_production"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
