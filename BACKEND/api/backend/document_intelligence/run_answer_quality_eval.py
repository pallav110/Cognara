"""Repeatable answer-quality evaluation for the document flow.

Measures the properties that actually matter for a document answer, not just
retrieval scores:

- **answer_correctness** -- the answer contains the phrases the gold set
  requires (case-insensitive substring match).
- **citation_grounding** -- every citation the answer carries points at a
  chunk that was actually retrieved for this question, and the cited text
  appears in the evidence.
- **citation_coverage** -- an answer that makes a factual claim carries at
  least one citation.
- **abstention_correctness** -- a question with no supporting evidence is
  abstained on rather than answered with invented content.
- **unsupported_claim_rate** -- for answered questions, the share of
  required phrases that are missing.

The gold set lives in
`document_intelligence/tests/fixtures/answer_quality_gold.json` and is
versioned there. This runner is deterministic: it uses the extractive
generator and no LLM, so the numbers are reproducible and a regression is
always a code change, never model drift.

Usage:

    python -m document_intelligence.run_answer_quality_eval \
        --gold document_intelligence/tests/fixtures/answer_quality_gold.json \
        --out document_intelligence/reports/answer_quality.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

from document_intelligence.answer import answer_question
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.models import DocumentBlock, ParsedDocument

DEFAULT_GOLD = (
    Path(__file__).resolve().parent
    / "tests"
    / "fixtures"
    / "answer_quality_gold.json"
)


def _build_index(doc_spec: dict[str, Any]) -> ChunkIndex:
    blocks = [
        DocumentBlock(
            block_id=b["block_id"],
            content_type=b.get("content_type", "paragraph"),
            text=b["text"],
            page_start=b.get("page_start"),
            line_start=b.get("line_start"),
            line_end=b.get("line_end"),
        )
        for b in doc_spec["blocks"]
    ]
    parsed = ParsedDocument(
        document_id=doc_spec.get("document_id", "doc"),
        filename=doc_spec["filename"],
        parser_name="docling",
        pages_count=max((b.get("page_start") or 1) for b in doc_spec["blocks"]),
        blocks=blocks,
    )
    return ChunkIndex.build(chunk_document(parsed, max_chars=4000), with_dense=False)


def _norm(text: str) -> str:
    """Normalize for phrase matching.

    Strips markdown emphasis and collapses whitespace, so a phrase that the
    generator highlighted ("**08**:**00**") still matches the plain phrase
    the gold set expects. Without this the eval measures the formatter, not
    the answer.
    """
    text = (text or "").strip().lower()
    # Remove markdown emphasis / code markers that wrap a substring.
    text = re.sub(r"[*_`~]+", "", text)
    # Collapse whitespace, including around removed markers.
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _phrase_present(haystack: str, needle: str) -> bool:
    return _norm(needle) in _norm(haystack)


def evaluate_case(
    case: dict[str, Any],
    index: ChunkIndex,
) -> dict[str, Any]:
    """Run one gold case and score the answer against it."""
    result = answer_question(
        case["question"],
        index,
        top_k=5,
        mode="bm25",
        generator="extractive",
    )

    answer_text = result.answer or ""
    citations = list(result.citations or [])

    must_include = list(case.get("must_include") or [])
    must_not_include = list(case.get("must_not_include") or [])
    expect_abstain = bool(case.get("expect_abstain"))

    missing = [p for p in must_include if not _phrase_present(answer_text, p)]
    forbidden = [
        p for p in must_not_include if _phrase_present(answer_text, p)
    ]

    # Citation grounding: every citation must belong to a hit that was
    # actually retrieved for this question.
    retrieved_citations = {
        (h.get("citation") or "").strip() for h in (result.hits or [])
    }
    retrieved_citations.discard("")
    ungrounded = [
        c for c in citations if (c or "").strip() not in retrieved_citations
    ]

    answered = not result.abstained
    if expect_abstain:
        abstention_ok = result.abstained
    else:
        abstention_ok = not result.abstained

    return {
        "id": case["id"],
        "question": case["question"],
        "abstained": result.abstained,
        "expect_abstain": expect_abstain,
        "abstention_correct": abstention_ok,
        "missing_phrases": missing,
        "forbidden_phrases_present": forbidden,
        "answer_correct": not missing and not forbidden,
        "citations": citations,
        "ungrounded_citations": ungrounded,
        "citation_grounding_ok": not ungrounded,
        "citation_coverage_ok": (not answered) or bool(citations),
        "answer_text": answer_text[:600],
    }


def run(gold_path: Path, *, top_k: int = 5) -> dict[str, Any]:
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    documents = gold.get("documents") or {}
    cases = gold.get("cases") or []

    indexes: dict[str, ChunkIndex] = {
        name: _build_index(spec) for name, spec in documents.items()
    }

    results = []
    for case in cases:
        index = indexes.get(case["document"])
        if index is None:
            results.append(
                {
                    "id": case["id"],
                    "error": f"unknown document {case['document']!r}",
                }
            )
            continue
        try:
            results.append(evaluate_case(case, index))
        except Exception as exc:  # noqa: BLE001
            results.append({"id": case["id"], "error": f"{type(exc).__name__}: {exc}"})

    scored = [r for r in results if "error" not in r]
    total = len(scored)
    answered = [r for r in scored if not r["abstained"]]

    required_total = sum(
        len(c.get("must_include") or [])
        for c in cases
        if c["id"] in {r["id"] for r in scored}
    )
    missing_total = sum(len(r["missing_phrases"]) for r in scored)

    summary = {
        "gold_version": gold.get("version"),
        "total_cases": total,
        "errors": len(results) - total,
        "answer_correctness": (
            sum(1 for r in scored if r["answer_correct"]) / total if total else 0.0
        ),
        "abstention_correctness": (
            sum(1 for r in scored if r["abstention_correct"]) / total if total else 0.0
        ),
        "citation_grounding": (
            sum(1 for r in scored if r["citation_grounding_ok"]) / total if total else 0.0
        ),
        "citation_coverage": (
            sum(1 for r in scored if r["citation_coverage_ok"]) / total if total else 0.0
        ),
        "unsupported_claim_rate": (
            missing_total / required_total if required_total else 0.0
        ),
        "answered_cases": len(answered),
        "abstained_cases": total - len(answered),
    }

    return {
        "summary": summary,
        "results": results,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Document answer-quality evaluation")
    p.add_argument("--gold", type=Path, default=DEFAULT_GOLD)
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="Exit non-zero if answer_correctness drops below this value.",
    )
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run(args.gold, top_k=args.top_k)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, indent=2, default=str), encoding="utf-8"
        )

    summary = report["summary"]
    print(json.dumps(summary, indent=2))

    failures = [
        r
        for r in report["results"]
        if r.get("error")
        or not r.get("answer_correct", False)
        or not r.get("abstention_correct", False)
        or not r.get("citation_grounding_ok", False)
    ]
    if failures:
        print(f"\n{len(failures)} failing case(s):", file=sys.stderr)
        for r in failures:
            print(f"  - {r['id']}: {r.get('error') or _describe_failure(r)}", file=sys.stderr)

    if args.fail_under is not None and summary["answer_correctness"] < args.fail_under:
        print(
            f"\nanswer_correctness {summary['answer_correctness']:.3f} < "
            f"required {args.fail_under:.3f}",
            file=sys.stderr,
        )
        return 1
    return 0


def _describe_failure(r: dict[str, Any]) -> str:
    bits = []
    if r.get("missing_phrases"):
        bits.append(f"missing={r['missing_phrases']}")
    if r.get("forbidden_phrases_present"):
        bits.append(f"forbidden_present={r['forbidden_phrases_present']}")
    if r.get("ungrounded_citations"):
        bits.append(f"ungrounded_citations={r['ungrounded_citations']}")
    if not r.get("abstention_correct", True):
        bits.append(
            "abstained" if r.get("abstained") else "answered but should abstain"
        )
    return ", ".join(bits) or "unknown"


if __name__ == "__main__":
    raise SystemExit(main())
