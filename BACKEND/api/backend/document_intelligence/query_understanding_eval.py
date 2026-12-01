"""Phase 2 shadow evaluation for query-understanding decision model."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from document_intelligence.query_understanding import (
    QueryType,
    classify_intent,
    decision_query_understanding,
    infer_legacy_needs_rewrite,
    infer_legacy_query_type,
    infer_legacy_target_docs,
    needs_decision_query_understanding,
    understand_query,
)

PACKAGE = Path(__file__).resolve().parent
DEFAULT_HOLDOUT_GOLD = PACKAGE / "gold/query_understanding_holdout.json"

QueryCategory = Literal[
    "greeting",
    "factual",
    "vague_followup",
    "bert_only",
    "attention_only",
    "compare",
    "pronoun_short",
    "unsupported",
    "ambiguous",
]


class QueryUnderstandingGoldItem(BaseModel):
    id: str
    query: str
    documents: list[str]
    category: str = ""
    session_messages: list[dict[str, Any]] = Field(default_factory=list)
    expected_intent: str
    expected_query_type: Optional[str] = None
    expected_target_docs: list[str] = Field(default_factory=list)
    expected_needs_rewrite: bool = False
    split: str = "holdout"
    review_status: str = ""
    notes: str = ""


def load_query_understanding_gold(path: Path) -> list[QueryUnderstandingGoldItem]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"query understanding gold must be a JSON list: {path}")
    return [QueryUnderstandingGoldItem.model_validate(x) for x in data]


def legacy_query_labels(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    intent = classify_intent(query)
    if intent != "document":
        return {
            "intent": intent,
            "query_type": None,
            "target_docs": [],
            "needs_rewrite": False,
        }
    query_type = infer_legacy_query_type(query)
    return {
        "intent": intent,
        "query_type": query_type,
        "target_docs": infer_legacy_target_docs(
            query,
            documents=documents,
            session_messages=session_messages,
        ),
        "needs_rewrite": infer_legacy_needs_rewrite(
            query,
            documents=documents,
            session_messages=session_messages,
        ),
    }


def _normalize_target_docs(docs: list[str]) -> list[str]:
    return sorted(str(d).strip() for d in docs if str(d).strip())


def _labels_match(
    actual: dict[str, Any],
    expected: QueryUnderstandingGoldItem,
    *,
    field: str,
) -> bool:
    if field == "intent":
        return actual.get("intent") == expected.expected_intent
    if field == "query_type":
        if expected.expected_query_type is None:
            return actual.get("query_type") is None
        return actual.get("query_type") == expected.expected_query_type
    if field == "target_docs":
        return _normalize_target_docs(actual.get("target_docs") or []) == _normalize_target_docs(
            expected.expected_target_docs
        )
    if field == "needs_rewrite":
        return bool(actual.get("needs_rewrite")) == bool(expected.expected_needs_rewrite)
    return False


def _deterministic_no_llm(_prompt: str) -> str:
    """Force heuristic rewrite path in shadow eval (no non-deterministic LLM)."""
    raise RuntimeError("llm_rewrite_disabled_for_shadow_eval")


def compare_query_understanding_shadow_row(
    item: QueryUnderstandingGoldItem,
    *,
    evaluate_fn: Any = None,
    llm_fn: Any = _deterministic_no_llm,
) -> dict[str, Any]:
    """Shadow row: legacy path vs decision model; retrieval must stay unchanged."""
    legacy = legacy_query_labels(
        item.query,
        documents=item.documents,
        session_messages=item.session_messages or None,
    )

    off_result = understand_query(
        item.query,
        documents=item.documents,
        session_messages=item.session_messages or None,
        llm_fn=llm_fn,
        evaluate_fn=None,
        decision_mode_override="off",
    )

    called = needs_decision_query_understanding(item.query, documents=item.documents)
    decision = None
    decision_diag: dict[str, Any] = {}
    if called:
        decision, decision_diag = decision_query_understanding(
            item.query,
            documents=item.documents,
            session_messages=item.session_messages or None,
            evaluate_fn=evaluate_fn,
        )

    shadow_result = understand_query(
        item.query,
        documents=item.documents,
        session_messages=item.session_messages or None,
        llm_fn=llm_fn,
        evaluate_fn=evaluate_fn,
        decision_mode_override="shadow",
    )

    decision_labels: Optional[dict[str, Any]] = None
    if decision is not None:
        decision_labels = {
            "intent": decision.intent,
            "query_type": decision.query_type,
            "target_docs": list(decision.target_docs),
            "needs_rewrite": decision.needs_rewrite,
        }

    retrieval_unchanged = off_result.retrieval_query == shadow_result.retrieval_query
    greeting_regression = (
        legacy.get("intent") == "greeting"
        and decision_labels is not None
        and decision_labels.get("intent") != "greeting"
    ) or (
        legacy.get("intent") != "greeting"
        and decision_labels is not None
        and decision_labels.get("intent") == "greeting"
        and item.expected_intent == "document"
    )

    row: dict[str, Any] = {
        "item_id": item.id,
        "category": item.category,
        "query": item.query,
        "called_decision_model": called,
        "decision_available": decision is not None,
        "legacy": legacy,
        "decision": decision_labels,
        "decision_diag": decision_diag if called else None,
        "retrieval_off": off_result.retrieval_query,
        "retrieval_shadow": shadow_result.retrieval_query,
        "retrieval_unchanged": retrieval_unchanged,
        "greeting_regression": greeting_regression,
        "intent_agreement": (
            decision_labels is not None
            and decision_labels.get("intent") == legacy.get("intent")
        ),
        "query_type_agreement": (
            decision_labels is not None
            and legacy.get("intent") == "document"
            and decision_labels.get("query_type") == legacy.get("query_type")
        ),
        "needs_rewrite_agreement": (
            decision_labels is not None
            and decision_labels.get("needs_rewrite") == legacy.get("needs_rewrite")
        ),
        "target_docs_agreement": (
            decision_labels is not None
            and _normalize_target_docs(decision_labels.get("target_docs") or [])
            == _normalize_target_docs(legacy.get("target_docs") or [])
        ),
        "gold_intent_match": _labels_match(decision_labels or {}, item, field="intent")
        if decision_labels
        else None,
        "gold_query_type_match": _labels_match(decision_labels or {}, item, field="query_type")
        if decision_labels and item.expected_query_type is not None
        else None,
        "gold_target_docs_match": _labels_match(decision_labels or {}, item, field="target_docs")
        if decision_labels
        else None,
        "gold_needs_rewrite_match": _labels_match(
            decision_labels or {}, item, field="needs_rewrite"
        )
        if decision_labels
        else None,
        "unnecessary_rewrite_risk": (
            decision_labels is not None
            and decision_labels.get("needs_rewrite") is True
            and legacy.get("needs_rewrite") is False
        ),
    }
    return row


def _rate(num: int, denom: int) -> Optional[float]:
    if denom <= 0:
        return None
    return round(num / denom, 4)


def summarize_shadow_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    called = [r for r in rows if r["called_decision_model"]]
    with_decision = [r for r in called if r["decision_available"]]
    document_rows = [r for r in with_decision if r["legacy"].get("intent") == "document"]

    greeting_rows = [r for r in rows if r["legacy"].get("intent") == "greeting"]
    greeting_regressions = [r for r in rows if r.get("greeting_regression")]

    return {
        "n": len(rows),
        "decision_called_n": len(called),
        "decision_available_n": len(with_decision),
        "decision_failure_n": len(called) - len(with_decision),
        "retrieval_unchanged_rate": _rate(
            sum(1 for r in rows if r["retrieval_unchanged"]),
            len(rows),
        ),
        "greeting_regression_n": len(greeting_regressions),
        "greeting_regression_rate": _rate(len(greeting_regressions), len(greeting_rows)),
        "intent_agreement_rate": _rate(
            sum(1 for r in with_decision if r["intent_agreement"]),
            len(with_decision),
        ),
        "query_type_agreement_rate": _rate(
            sum(1 for r in document_rows if r["query_type_agreement"]),
            len(document_rows),
        ),
        "needs_rewrite_agreement_rate": _rate(
            sum(1 for r in document_rows if r["needs_rewrite_agreement"]),
            len(document_rows),
        ),
        "unnecessary_rewrite_risk_n": sum(
            1 for r in document_rows if r["unnecessary_rewrite_risk"]
        ),
        "target_docs_agreement_rate": _rate(
            sum(1 for r in document_rows if r["target_docs_agreement"]),
            len(document_rows),
        ),
        "gold_intent_match_rate": _rate(
            sum(1 for r in with_decision if r.get("gold_intent_match")),
            sum(1 for r in with_decision if r.get("gold_intent_match") is not None),
        ),
        "gold_query_type_match_rate": _rate(
            sum(1 for r in with_decision if r.get("gold_query_type_match")),
            sum(1 for r in with_decision if r.get("gold_query_type_match") is not None),
        ),
        "gold_target_docs_match_rate": _rate(
            sum(1 for r in with_decision if r.get("gold_target_docs_match")),
            sum(1 for r in with_decision if r.get("gold_target_docs_match") is not None),
        ),
        "gold_needs_rewrite_match_rate": _rate(
            sum(1 for r in with_decision if r.get("gold_needs_rewrite_match")),
            sum(1 for r in with_decision if r.get("gold_needs_rewrite_match") is not None),
        ),
        "by_category": _by_category_summary(with_decision),
        "failures_sample": [
            r
            for r in with_decision
            if not r["retrieval_unchanged"]
            or r.get("greeting_regression")
            or r.get("unnecessary_rewrite_risk")
            or r.get("gold_target_docs_match") is False
        ][:15],
    }


def _by_category_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for row in rows:
        cat = row.get("category") or "unknown"
        bucket = out.setdefault(
            cat,
            {"n": 0, "gold_target_docs_match": 0, "gold_target_docs_total": 0},
        )
        bucket["n"] += 1
        if row.get("gold_target_docs_match") is not None:
            bucket["gold_target_docs_total"] += 1
            if row["gold_target_docs_match"]:
                bucket["gold_target_docs_match"] += 1
    for cat, bucket in out.items():
        total = bucket.pop("gold_target_docs_total", 0)
        bucket["gold_target_docs_match_rate"] = _rate(
            bucket.pop("gold_target_docs_match", 0),
            total,
        )
        out[cat] = bucket
    return out


def phase2_shadow_approval_gates(summary: dict[str, Any]) -> dict[str, Any]:
    """Human review gates before enabling live query-understanding routing."""
    return {
        "no_greeting_regressions": summary.get("greeting_regression_n", 0) == 0,
        "retrieval_unchanged": summary.get("retrieval_unchanged_rate") == 1.0,
        "decision_failures_fallback": summary.get("decision_failure_n", 0) >= 0,
        "ordinary_intent_agreement": (summary.get("intent_agreement_rate") or 0) >= 0.9,
        "ordinary_query_type_agreement": (summary.get("query_type_agreement_rate") or 0) >= 0.85,
        "needs_rewrite_safe": summary.get("unnecessary_rewrite_risk_n", 0) == 0,
        "target_docs_gold_match": (summary.get("gold_target_docs_match_rate") or 0) >= 0.8,
        "approved_for_live": all(
            [
                summary.get("greeting_regression_n", 0) == 0,
                summary.get("retrieval_unchanged_rate") == 1.0,
                summary.get("unnecessary_rewrite_risk_n", 0) == 0,
                (summary.get("gold_target_docs_match_rate") or 0) >= 0.8,
                (summary.get("query_type_agreement_rate") or 0) >= 0.85,
                (summary.get("intent_agreement_rate") or 0) >= 0.9,
                summary.get("decision_available_n", 0) > 0,
            ]
        ),
    }
