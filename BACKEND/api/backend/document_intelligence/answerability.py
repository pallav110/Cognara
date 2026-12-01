"""Evidence-based answerability gate (Phase 6).

Decides whether retrieved evidence is sufficient to answer, without labeled gold.
Uses query-term coverage in top-k evidence — complements BM25 min_score, which
alone cannot reject lexical-overlap false positives (Phase 4b finding).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from document_intelligence.index import ChunkIndex, SearchMode

_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "what",
        "how",
        "who",
        "when",
        "where",
        "why",
        "in",
        "on",
        "of",
        "to",
        "and",
        "for",
        "by",
        "with",
        "this",
        "that",
        "from",
        "does",
        "do",
        "did",
        # Question/meta words. These describe how the question is phrased,
        # not the subject it is about, so a document does not have to
        # contain them for the question to be answerable. Without them in
        # the stoplist, "How often is calibration performed?" looked like
        # it was missing the subject "often", and "What is the maximum
        # flight time?" looked partly covered just because "widget" and
        # "pro" appeared in the document.
        "long",
        "often",
        "frequently",
        "usually",
        "typically",
        "document",
        "documents",
        "say",
        "says",
        "said",
        "about",
        "tell",
        "please",
        "exactly",
        "specifically",
        "mean",
        "means",
        "per",
        "etc",
        # Artifact / category words. The user names *what kind of thing*
        # they are asking for ("the BLEU score", "the title", "the value in
        # row 3"), not the subject. A document is not expected to contain
        # the word "score" just because it holds a BLEU figure, so these
        # must not count against evidence coverage.
        "score",
        "scores",
        "title",
        "table",
        "tables",
        "value",
        "values",
        "row",
        "rows",
        "column",
        "columns",
        "cell",
        "cells",
        "page",
        "pages",
        "line",
        "lines",
        "section",
        "figure",
        "chart",
        "graph",
        "number",
        "amount",
        # Measure-type words. The user names the *kind* of figure they
        # want ("Q1 sales revenue", "Payroll expense amount", "Q1 margin
        # percentage") while the document labels the column with its own
        # wording ("Q1 sales", "Net Sales"). These are synonyms for the
        # shape of the answer, not for its subject, so a document that
        # contains the subject is not penalized for not using the same
        # word for the measure.
        "revenue",
        "percent",
        "percentage",
        "pct",
        "margin",
        "expense",
        "expenses",
        "cost",
        "costs",
        "total",
        "sum",
        "average",
        "avg",
        "count",
        "metric",
        "metrics",
        "measure",
        "measures",
        "kpi",
        "kpis",
        "figure",
        "figures",
        # Structural / comparison words. The user describes the *shape* of
        # the answer they want ("which sheet", "the period header", "the
        # duplicate columns", "the as-of date") rather than naming a
        # subject the document has to contain. Counting these against
        # coverage made well-supported spreadsheet questions look
        # unanswerable.
        "which",
        "what",
        "whose",
        "not",
        "but",
        "was",
        "has",
        "have",
        "had",
        "been",
        "being",
        "there",
        "here",
        "any",
        "all",
        "each",
        "every",
        "most",
        "least",
        "first",
        "last",
        "next",
        "previous",
        "sheet",
        "sheets",
        "workbook",
        "spreadsheet",
        "header",
        "headers",
        "footer",
        "summary",
        "metadata",
        "duplicate",
        "duplicates",
        "blank",
        "empty",
        "hidden",
        "visible",
        "note",
        "notes",
        "footnote",
        "total",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)


def distinctive_query_terms(query: str) -> list[str]:
    """Content words from the query (length > 2, not stopwords)."""
    return [
        t
        for t in _TOKEN_RE.findall((query or "").lower())
        if len(t) > 2 and t not in _STOPWORDS
    ]


def evidence_term_coverage(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    """How many distinctive query terms appear in combined top-k evidence.

    Matching is done on **stems**, not exact tokens. A question that says
    "biasness" and a passage that says "bias" share a root, and the gate must
    see that: counting exact tokens made the gate report zero overlap for a
    question the document plainly answers, and the answer was thrown away.

    A term counts as found when either its exact form or its stem appears in
    the evidence, so a passage that spells the word the way the question
    does still counts.
    """
    terms = distinctive_query_terms(query)
    if not terms:
        return {
            "distinctive_terms": [],
            "terms_found": 0,
            "terms_total": 0,
            "coverage_ratio": 1.0,
        }
    parts: list[str] = []
    for hit in hits[:top_k]:
        chunk = hit.get("chunk")
        if chunk is not None and getattr(chunk, "text", None):
            parts.append(chunk.text or "")
        else:
            parts.append(hit.get("text_preview") or "")
    blob = " ".join(parts).lower()
    evidence_tokens = set(_TOKEN_RE.findall(blob))
    # Lazy import: `answerability` is imported by `index`, so importing `index`
    # (and therefore this module) at import time from `text_matching` would be
    # a cycle. `text_matching` itself has no imports from this package.
    from document_intelligence.text_matching import stem

    evidence_stems = {stem(t) for t in evidence_tokens}
    found = [
        t
        for t in terms
        if t in evidence_tokens or stem(t) in evidence_stems
    ]
    return {
        "distinctive_terms": terms,
        "terms_found": len(found),
        "terms_found_list": found,
        "terms_total": len(terms),
        "coverage_ratio": len(found) / len(terms),
        "stemmed": True,
    }


def required_distinctive_terms(terms_total: int, configured: int = 3) -> int:
    """How many of the question's terms the evidence must contain.

    The floor scales with the question instead of being a flat 3. A flat
    floor meant a question with fewer than three distinctive terms could
    never be answered however good the evidence was: "what is a confusion
    matrix" has two (confusion, matrix), so it was always rejected -- in
    a book that has a section on evaluation metrics.

    A question with two terms that are both in the evidence is better
    grounded than a question with six of which two are, so the floor is
    relative to the question's own size.
    """
    total = int(terms_total or 0)
    if total < 1:
        return 0
    if total <= 3:
        return min(total, configured)
    return max(configured, (total + 1) // 2)


def evidence_answerable(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_k: int = 5,
    min_distinctive_terms: int = 3,
    min_coverage_ratio: float = 0.67,
    min_top_score: Optional[float] = None,
    top_score: Optional[float] = None,
) -> tuple[bool, dict[str, Any]]:
    """Return (answerable, diagnostics) from retrieved hits only (no gold)."""
    if not hits:
        return False, {"reason": "no_hits", "coverage": evidence_term_coverage(query, [])}

    coverage = evidence_term_coverage(query, hits, top_k=top_k)
    score = top_score
    if score is None and hits[0].get("score") is not None:
        score = float(hits[0]["score"])

    score_ok = min_top_score is None or (score is not None and score >= min_top_score)
    required = required_distinctive_terms(
        int(coverage.get("terms_total") or 0), configured=min_distinctive_terms
    )
    overlap_ok = (
        coverage["terms_found"] >= required
        and coverage["coverage_ratio"] >= min_coverage_ratio
    )
    answerable = bool(score_ok and overlap_ok)
    return answerable, {
        "reason": "ok" if answerable else "insufficient_evidence_overlap",
        "coverage": coverage,
        "top_score": score,
        "min_top_score": min_top_score,
        "min_distinctive_terms": min_distinctive_terms,
        "required_distinctive_terms": required,
        "min_coverage_ratio": min_coverage_ratio,
        "score_ok": score_ok,
        "overlap_ok": overlap_ok,
    }


def evaluate_answerability_config(
    index: ChunkIndex,
    items: list[Any],
    *,
    expect_abstain_fn,
    query_fn,
    phrase_hit_fn,
    top_k: int = 5,
    mode: SearchMode = "bm25",
    min_distinctive_terms: int = 3,
    min_coverage_ratio: float = 0.67,
    min_top_score: Optional[float] = None,
    use_phrase_oracle: bool = False,
) -> dict[str, Any]:
    """Evaluate a gate config on labeled abstention items.

    use_phrase_oracle: eval-only upper bound — answer if gold phrase on page in top-k.
    Production path sets this False.
    """
    false_accepts = false_abstains = 0
    neg_n = pos_n = 0
    answered = citation_supported = 0
    rows: list[dict[str, Any]] = []

    for item in items:
        query = query_fn(item)
        hits = index.search(query, top_k=top_k, mode=mode)
        top_score = float(hits[0]["score"]) if hits and hits[0].get("score") is not None else None
        phrase_ok = phrase_hit_fn(item, hits) if use_phrase_oracle else False
        answerable, diag = evidence_answerable(
            query,
            hits,
            top_k=top_k,
            min_distinctive_terms=min_distinctive_terms,
            min_coverage_ratio=min_coverage_ratio,
            min_top_score=min_top_score,
            top_score=top_score,
        )
        if use_phrase_oracle and phrase_ok:
            answerable = True
            diag["phrase_oracle"] = True

        abstained = not answerable
        expect_abstain = expect_abstain_fn(item)

        supported = False
        if not abstained:
            answered += 1
            supported = phrase_ok if use_phrase_oracle else phrase_hit_fn(item, hits)
            if supported:
                citation_supported += 1

        if expect_abstain:
            neg_n += 1
            if not abstained:
                false_accepts += 1
        else:
            pos_n += 1
            if abstained:
                false_abstains += 1

        rows.append(
            {
                "id": getattr(item, "id", ""),
                "expect_abstain": expect_abstain,
                "abstained": abstained,
                "answerable": answerable,
                "top_score": top_score,
                "coverage": diag.get("coverage"),
                "phrase_oracle": diag.get("phrase_oracle"),
            }
        )

    return {
        "min_distinctive_terms": min_distinctive_terms,
        "min_coverage_ratio": min_coverage_ratio,
        "min_top_score": min_top_score,
        "use_phrase_oracle": use_phrase_oracle,
        "negative_n": neg_n,
        "positive_n": pos_n,
        "false_acceptance_rate": round(false_accepts / neg_n, 4) if neg_n else None,
        "false_abstention_rate": round(false_abstains / pos_n, 4) if pos_n else None,
        "citation_support_precision": round(citation_supported / answered, 4)
        if answered
        else None,
        "answered_n": answered,
        "results": rows,
    }
