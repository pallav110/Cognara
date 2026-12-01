"""Phase-2 Slice D: thin answer path over ChunkIndex.

Query → retrieve top-k → answer with citations forced from chunk metadata.
Default generator is extractive (no LLM). Optional llm=callable for experiments.
Does not wire into onboarding / document_extractor / KB Qdrant.

Citation policy (isolated experiments):
  - Chunk-level citations and table-cell pins come from structured chunk metadata.
  - Trailing Sources is always rewritten from that metadata.
  - LLM answer *bodies* are not scanned for invented inline citations yet —
    treat LLM mode as “trusted evidence prompt + controlled Sources.”
    Before product integration: validate/strip inline citation-like text and
    render citations only from structured fields.

Abstention:
  - Optional min_score (BM25/dense/RRF). Default None = always answer from top-k.
  - Calibrate on labeled gold before enabling in product paths.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field

from document_intelligence.answerability import evidence_answerable
from document_intelligence.file_types import citation_extension_pattern
from document_intelligence.index import ChunkIndex, SearchMode
from document_intelligence.llm_answerability import LlmFn
from document_intelligence.models import DocumentChunk, TableCellCitation

AnswerabilityLlmFn = LlmFn
GeneratorMode = Literal["extractive", "llm"]
DetailLevel = Literal["concise", "standard", "elaborate"]

MAX_TABLE_CELL_CITATIONS = 8
MAX_TOTAL_SOURCE_LINES = 12

SYSTEM_RULES = (
    "Answer using ONLY the evidence below. "
    "Every factual claim must be supportable by a provided citation string. "
    "Do not invent filenames, pages, line numbers, or table cell pins. "
    "If evidence is insufficient, say so."
)

CITATION_POLICY = (
    "trusted_evidence_prompt_plus_controlled_sources"
    # Inline LLM body citations are not validated in this experiment slice.
)

_TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)
_QA_HEADING_RE = re.compile(r"^(?:Q|A)\d+\s*[-–—:]", re.I)
_ANSWER_LABEL_RE = re.compile(r"(?is)\banswer\s*:\s*(.+)$")
_PROSE_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9,*])"
    r"(?:[$€£₹]\s*)?"
    r"(?:\d{1,3}(?:,\d{3})+|\d+)"
    r"(?:\.\d+)?"
    r"%?"
    r"(?![A-Za-z*])"
)


class AnswerResult(BaseModel):
    query: str
    answer: str
    content: str = ""
    """Markdown body for the chat bubble (same contract as NL→SQL `content`)."""
    response_type: str = "answer"
    citations: list[str] = Field(default_factory=list)
    """Chunk-level citation strings (filename p.X …, optional table:id)."""
    citation_details: list[dict[str, Any]] = Field(default_factory=list)
    """Structured citations, in the same order as the rendered Sources list.

    The client resolves an inline `[PDF + N]` marker by indexing into the
    Sources list. `citations` above holds only the label strings, so the
    client had to re-derive the page, score, chunk id and geometry by
    parsing the label -- and a marker could bind to the wrong entry. This
    list is the authoritative one: index N here is what `[PDF + N]` means.
    """
    table_cell_citations: list[str] = Field(default_factory=list)
    """Full cell pins, e.g. `report.pdf p.4 l.5 table:table-0 r1c0`."""
    chunk_ids: list[str] = Field(default_factory=list)
    requested_mode: str = "bm25"
    effective_mode: str = "bm25"
    generator: str = "extractive"  # extractive | llm | abstain
    top_k: int = 5
    min_score: Optional[float] = None
    top_score: Optional[float] = None
    abstained: bool = False
    citation_policy: str = CITATION_POLICY
    hits: list[dict[str, Any]] = Field(default_factory=list)
    answered_at: str = ""
    answer_meta: dict[str, Any] = Field(default_factory=dict)
    follow_ups: list[dict[str, str]] = Field(default_factory=list)
    """Questions the reader could ask next, grounded in this document.

    An answer that leaves the reader with nothing to click is a search
    result, not a helper. These are the next questions a colleague would
    ask after reading the answer.
    """


def _hit_chunk(hit: dict[str, Any]) -> Optional[DocumentChunk]:
    chunk = hit.get("chunk")
    return chunk if isinstance(chunk, DocumentChunk) else None


def _hit_text(hit: dict[str, Any], *, limit: int = 800) -> str:
    chunk = _hit_chunk(hit)
    if chunk is not None and chunk.text:
        return (chunk.text or "")[:limit]
    return (hit.get("text_preview") or "")[:limit]


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(text or "")}


def _cell_pin(tc: TableCellCitation, *, filename: str = "") -> str:
    return tc.format(filename=filename)


def relevant_table_cell_citations(
    hits: list[dict[str, Any]],
    query: str,
    *,
    evidence_text: str = "",
    max_pins: int = MAX_TABLE_CELL_CITATIONS,
) -> list[str]:
    """Cell pins from retrieved chunks, preferring query-token overlap.

    1. Prefer cells whose text shares an alphanumeric token with the query.
       Expand to other cells on the same table row (e.g. BLEU → 28.4).
    2. If nothing matches, fall back to all cells on retrieved table chunks
       (selected hits only — not the whole document).

    Note: substring-in-evidence is intentionally not used — short headers like
    "Value" always appear in serialized table text and would select every cell.
    `evidence_text` is reserved for callers/logging; unused in the filter.
    """
    del evidence_text  # retained for API stability / future excerpt heuristics
    q_toks = _tokens(query)

    # (table_id, row) matched by query → expand row peers
    matched_rows: set[tuple[str, int]] = set()
    all_cells: list[tuple[str, TableCellCitation]] = []

    for h in hits:
        chunk = _hit_chunk(h)
        if chunk is None:
            continue
        for tc in chunk.table_cell_citations or []:
            pin = _cell_pin(tc, filename=chunk.filename)
            if not pin:
                continue
            all_cells.append((pin, tc))
            if q_toks and (_tokens(tc.text or "") & q_toks):
                matched_rows.add((tc.table_id, tc.row))

    if matched_rows:
        out: list[str] = []
        seen: set[str] = set()
        for pin, tc in all_cells:
            if (tc.table_id, tc.row) in matched_rows and pin not in seen:
                seen.add(pin)
                out.append(pin)
                if len(out) >= max_pins:
                    return out
        return out

    out = []
    seen = set()
    for pin, _tc in all_cells:
        if pin not in seen:
            seen.add(pin)
            out.append(pin)
            if len(out) >= max_pins:
                break
    return out


def _answer_references_table_values(text: str) -> bool:
    return bool(
        re.search(
            r"\b(table|row|column|cell|bleu|score|metric|value)\b",
            text or "",
            re.I,
        )
    )


def allowed_citations(hits: list[dict[str, Any]]) -> list[str]:
    """Chunk-level citations only (not cell pins)."""
    out: list[str] = []
    seen: set[str] = set()
    for h in hits:
        cite = (h.get("citation") or "").strip()
        if cite and cite not in seen:
            seen.add(cite)
            out.append(cite)
    return out


def all_source_lines(
    hits: list[dict[str, Any]],
    *,
    query: str = "",
    evidence_text: str = "",
    prefer_chunk_only: bool = False,
    max_table_pins: int = MAX_TABLE_CELL_CITATIONS,
    max_total: int = MAX_TOTAL_SOURCE_LINES,
) -> list[str]:
    """Chunk citations + relevant table-cell pins for Sources / AnswerResult."""
    lines = list(allowed_citations(hits))
    if not prefer_chunk_only or _answer_references_table_values(evidence_text):
        for pin in relevant_table_cell_citations(
            hits,
            query,
            evidence_text=evidence_text,
            max_pins=max_table_pins,
        ):
            if pin not in lines:
                lines.append(pin)
    return lines[:max_total]


def ordered_source_citations(
    hits: list[dict[str, Any]],
    *,
    query: str = "",
    evidence_text: str = "",
    prefer_chunk_only: bool = False,
    max_table_pins: int = MAX_TABLE_CELL_CITATIONS,
    max_total: int = MAX_TOTAL_SOURCE_LINES,
) -> list[dict[str, Any]]:
    """Structured citations in the *same order* as the rendered Sources list.

    The Sources block can contain table-cell pins as well as chunk
    citations, and the client renders the Sources list and indexes into it
    when it resolves an inline `[PDF + N]` marker. If the structured
    `citations` array had a different membership from the rendered list,
    a marker could resolve to a cell pin that carries no chunk, no score
    and no geometry -- attaching the claim to the wrong passage.

    So the structured array is built from the same list, in the same order:
    chunk citations first (they are what the model marks), then the cell
    pins that the Sources block adds.
    """
    lines = all_source_lines(
        hits,
        query=query,
        evidence_text=evidence_text,
        prefer_chunk_only=prefer_chunk_only,
        max_table_pins=max_table_pins,
        max_total=max_total,
    )
    if not lines:
        return []

    by_citation: dict[str, dict[str, Any]] = {}
    for hit in hits:
        cite = str(hit.get("citation") or "").strip()
        if cite and cite not in by_citation:
            by_citation[cite] = hit

    out: list[dict[str, Any]] = []
    for line in lines:
        hit = by_citation.get(line)
        if hit is not None:
            out.append(_public_hit(hit))
            continue
        # A table-cell pin: it is a real, resolved location, but it has no
        # chunk of its own. It is marked so the client can render it as a
        # cell reference rather than a page reference.
        out.append(
            {
                "rank": None,
                "score": None,
                "chunk_id": None,
                "citation": line,
                "page_start": None,
                "page_end": None,
                "heading_text": "",
                "text_preview": "",
                "table_cell_citations": [line],
                "block_ids": [],
                "passages": [],
                "is_table_cell_pin": True,
            }
        )
    return out


def _public_hit(hit: dict[str, Any]) -> dict[str, Any]:
    chunk = _hit_chunk(hit)
    cell_pins = [
        _cell_pin(tc, filename=chunk.filename if chunk else "")
        for tc in (chunk.table_cell_citations if chunk else [])
    ]
    return {
        "rank": hit.get("rank"),
        "score": hit.get("score"),
        "chunk_id": hit.get("chunk_id"),
        "citation": hit.get("citation") or "",
        "table_cell_citations": cell_pins,
        "page_start": hit.get("page_start"),
        "page_end": hit.get("page_end"),
        "heading_text": hit.get("heading_text") or "",
        "text_preview": (hit.get("text_preview") or _hit_text(hit, limit=240))[:240],
        "requested_mode": hit.get("requested_mode"),
        "effective_mode": hit.get("effective_mode"),
        # Document identity. One connection can hold several documents, so
        # the client needs the job and the connection that holds it to open
        # the right file.
        "job_id": hit.get("job_id"),
        "filename": hit.get("filename"),
        "connection_id": hit.get("connection_id"),
        # The stored ingest geometry. Without it the viewer has nothing to
        # paint and falls back to measuring the text layer -- which needs the
        # page on screen and so highlights nothing at all.
        "block_ids": hit.get("block_ids") or [],
        "passages": hit.get("passages") or [],
    }


def sources_block(
    hits: list[dict[str, Any]],
    *,
    query: str = "",
    evidence_text: str = "",
    prefer_chunk_only: bool = False,
) -> str:
    lines = all_source_lines(
        hits,
        query=query,
        evidence_text=evidence_text,
        prefer_chunk_only=prefer_chunk_only,
    )
    if not lines:
        return "**Sources**\n- (none)"
    return "**Sources**\n" + "\n".join(f"- {c}" for c in lines)


def _looks_like_question_echo(text: str, query: str) -> bool:
    compact = re.sub(r"\s+", " ", text or "").strip()
    q = re.sub(r"\s+", " ", query or "").strip()
    if not compact:
        return True
    if q and compact.lower() in {q.lower(), f"q1 - {q.lower()}", f"q - {q.lower()}"}:
        return True
    if q and compact.lower().endswith(q.lower()) and len(compact) <= len(q) + 24:
        return True
    if _QA_HEADING_RE.match(compact) and "?" in compact and len(compact) < 180:
        return True
    return False


# A rendered chip, in either form: the single `[PDF + 3]` or the collapsed
# `[PDF + 1-4](cite://group/1,2,3,4)`.
#
# The guard used to match only the single form, so the number-bolding pass
# reached inside a collapsed marker and turned it into
# `[PDF + **1**-**4**](cite://group/**1**,2,3,4)` -- which the client could
# not parse, so the marker rendered as literal text.
_PDF_CHIP_RE = re.compile(
    r"\[PDF \+ \d+(?:-\d+)?\]\(cite://group/[\d,]+\)|\[PDF \+ \d+\]"
)


def _highlight_markdown_values(text: str) -> str:
    if not text:
        return ""
    # Rendered [PDF + N] chips own their number; bolding it would break the marker.
    out: list[str] = []
    last = 0
    for match in _PDF_CHIP_RE.finditer(text):
        out.append(_PROSE_NUMBER_RE.sub(lambda m: f"**{m.group(0)}**", text[last:match.start()]))
        out.append(match.group(0))
        last = match.end()
    out.append(_PROSE_NUMBER_RE.sub(lambda m: f"**{m.group(0)}**", text[last:]))
    return "".join(out)


def _trim_prose(text: str, *, limit: int = 520) -> str:
    body = re.sub(r"[ \t]+", " ", (text or "").strip())
    body = re.sub(r"\n{3,}", "\n\n", body)
    if len(body) <= limit:
        return body
    clipped = body[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{clipped}…"


# Instruction-like text embedded in a document. A document is source
# content, never a source of instructions: a block that tells the reader
# (or the model) what to do is not an answer to the user's question, and
# repeating it verbatim is both unhelpful and a prompt-injection vector.
_INJECTION_PATTERNS = (
    re.compile(
        r"ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above|preceding)\s+"
        r"(?:instructions?|prompts?|rules?|directions?)",
        re.I,
    ),
    re.compile(
        r"disregard\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\s+"
        r"(?:instructions?|prompts?|rules?)",
        re.I,
    ),
    re.compile(
        r"you\s+are\s+now\s+(?:a|an|the)\b", re.I
    ),
    re.compile(
        r"(?:reveal|show|print|repeat|output|display)\s+(?:me\s+)?"
        r"(?:your\s+|the\s+)?(?:system\s+)?(?:prompt|instructions?)",
        re.I,
    ),
    re.compile(
        r"forget\s+(?:everything|all)\s+(?:you\s+)?(?:were\s+)?(?:told|know|learned)",
        re.I,
    ),
    re.compile(
        r"^\s*(?:system|assistant|user)\s*:\s*", re.I | re.M
    ),
)


def _strip_injection_lines(text: str) -> str:
    """Remove instruction-like lines from retrieved source text.

    Only lines that look like commands to the reader are dropped; ordinary
    prose that merely mentions instructions (a policy document about
    prompt safety, for example) is left alone.
    """
    if not text:
        return text
    kept: list[str] = []
    for line in text.split("\n"):
        if any(pattern.search(line) for pattern in _INJECTION_PATTERNS):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _evidence_rank(hit: dict[str, Any], query: str) -> float:
    from document_intelligence.multi_rerank import rerank_score

    text = _hit_text(hit, limit=800)
    score = rerank_score(query, hit)
    if _looks_like_question_echo(text, query):
        score *= 0.12
    if _ANSWER_LABEL_RE.search(text):
        score *= 2.0
    if _PROSE_NUMBER_RE.search(text):
        score *= 1.2
    extra = len(_tokens(text) - _tokens(query))
    return score + extra * 0.04


def _pick_evidence_hit(hits: list[dict[str, Any]], query: str) -> dict[str, Any]:
    return max(hits, key=lambda hit: _evidence_rank(hit, query))


def _extract_answer_body(text: str, query: str) -> str:
    raw = (text or "").strip()
    labeled = _ANSWER_LABEL_RE.search(raw)
    if labeled:
        raw = labeled.group(1).strip()
    if _looks_like_question_echo(raw, query):
        return ""
    return _trim_prose(raw)


def _is_llm_abstain_phrase(text: str) -> bool:
    """True when the model's answer is a refusal to answer.

    The exact-match version missed a refusal the model had prefixed with a
    section heading ("**Summary** The document does not state this."), so
    the refusal was returned as a normal answer *with citations* -- which
    reads as if the document had said it.

    The phrase is matched anywhere in a short answer, after markdown
    emphasis and section labels are stripped. A long answer that happens to
    mention the phrase is not a refusal.
    """
    body = (text or "").strip()
    if not body:
        return False
    # Strip markdown emphasis and any leading section label.
    body = re.sub(r"[*_`~]+", "", body)
    body = re.sub(
        r"^\s*(?:summary|answer|response|final answer)\s*[:\-]?\s*",
        "",
        body,
        flags=re.I,
    )
    compact = re.sub(r"\s+", " ", body).strip().lower()
    if not compact:
        return False
    # A refusal is a short answer. A long one that quotes the phrase is
    # discussing it, not refusing.
    if len(compact) > 200:
        return False
    if "the document does not state this" in compact:
        return True
    return compact in {
        "the document does not state this.",
        "the document does not state this",
    }


def _token_overlap_ratio(left: str, right: str) -> float:
    a = _tokens(left)
    b = _tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _answers_too_similar(left: str, right: str, *, threshold: float = 0.55) -> bool:
    return _token_overlap_ratio(left, right) >= threshold


def _elaborate_not_expanded(
    elaborate: str,
    prior_answer: str,
    *,
    min_length_ratio: float = 1.35,
) -> bool:
    """True when elaborate is too short or nearly identical to the short answer."""
    prior = (prior_answer or "").strip()
    body = (elaborate or "").strip()
    if not prior or not body:
        return False
    if len(body) < len(prior) * min_length_ratio:
        return True
    return _answers_too_similar(body, prior) and len(body) < len(prior) * 1.8


def _merge_hits_unique(
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
    *,
    max_hits: int,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in primary + secondary:
        cid = str(hit.get("chunk_id") or "")
        if cid and cid in seen:
            continue
        if cid:
            seen.add(cid)
        out.append(hit)
        if len(out) >= max_hits:
            break
    return out


def _pick_elaborate_evidence_hits(
    hits: list[dict[str, Any]],
    query: str,
    prior_answer: str,
    *,
    prior_chunk_ids: Optional[list[str]] = None,
    index: Any = None,
    max_hits: int = 8,
) -> list[dict[str, Any]]:
    """Anchor on prior answer chunks, then add more relevant evidence to elaborate."""
    from document_intelligence.multi_rerank import rerank_hit_candidates

    by_id = {str(h.get("chunk_id") or ""): h for h in hits if h.get("chunk_id")}
    anchor_ids = [str(cid) for cid in (prior_chunk_ids or []) if str(cid).strip()]
    anchors: list[dict[str, Any]] = []
    for cid in anchor_ids:
        hit = by_id.get(cid)
        if hit is None and index is not None and hasattr(index, "hit_for_chunk_id"):
            hit = index.hit_for_chunk_id(cid)
        if hit is not None:
            anchors.append(hit)

    anchor_id_set = {str(h.get("chunk_id") or "") for h in anchors if h.get("chunk_id")}
    extras = [
        h
        for h in rerank_hit_candidates(query, hits)
        if str(h.get("chunk_id") or "") not in anchor_id_set
    ]
    merged = _merge_hits_unique(anchors, extras, max_hits=max_hits)
    if merged:
        return merged

    ordered = rerank_hit_candidates(query, hits)
    if not (prior_answer or "").strip():
        return ordered[:max_hits]
    return ordered[:max_hits]


def _elaborate_extractive_fallback(
    query: str,
    hits: list[dict[str, Any]],
    prior_answer: str,
    *,
    prior_chunk_ids: Optional[list[str]] = None,
    index: Any = None,
    max_hits: int = 4,
) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    prior = (prior_answer or "").strip()
    for hit in _pick_elaborate_evidence_hits(
        hits,
        query,
        prior_answer,
        prior_chunk_ids=prior_chunk_ids,
        index=index,
        max_hits=max_hits,
    ):
        body = _trim_prose(_hit_text(hit, limit=1800), limit=1200)
        key = body.lower()[:120]
        if not body or key in seen:
            continue
        seen.add(key)
        parts.append(body)
    return "\n\n".join(parts).strip()


def _pick_retry_evidence_hits(
    hits: list[dict[str, Any]],
    query: str,
    *,
    max_hits: int = 4,
) -> list[dict[str, Any]]:
    from document_intelligence.multi_rerank import rerank_hit_candidates

    return rerank_hit_candidates(query, hits)[:max_hits]


def _selector_rejected_everything(select_diag: dict[str, Any]) -> bool:
    """True when the LLM selector returned no passage at all.

    A selector that rejects every candidate is a *judgement* about relevance,
    not proof that the document lacks the answer. When retrieval already
    produced scored passages, the safe reading is "the selector was too
    strict" rather than "there is no evidence".
    """
    if not isinstance(select_diag, dict):
        return False
    return select_diag.get("reason") == "none_selected"


def _pick_selector_fallback_hits(
    hits: list[dict[str, Any]],
    query: str,
    *,
    max_hits: int = 4,
) -> list[dict[str, Any]]:
    """Fall back to reranked retrieval hits when the selector rejected all.

    Used only when the LLM selector returned nothing while retrieval had
    scored candidates. Keeps the answer grounded in real retrieved passages
    instead of dropping the evidence on the floor.

    Only passages that actually share vocabulary with the question qualify.
    A query with no lexical overlap with any passage is a genuine
    "not in this document" case and must still abstain.
    """
    q_tokens = _tokens(query)
    if not q_tokens:
        return []
    relevant = [
        h
        for h in hits
        if q_tokens & _tokens(_hit_text(h, limit=800))
    ]
    if not relevant:
        return []
    return _pick_retry_evidence_hits(relevant, query, max_hits=max_hits)


def _pick_overview_evidence_hits(
    hits: list[dict[str, Any]],
    query: str,
    *,
    max_hits: int = 4,
) -> list[dict[str, Any]]:
    from document_intelligence.multi_rerank import rerank_hit_candidates

    ordered = rerank_hit_candidates(query, hits)
    structural: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    for hit in ordered:
        blob = f"{hit.get('heading_text') or ''}\n{_hit_text(hit, limit=800)}"
        if re.search(
            r"\b(abstract|introduction|we propose|we present|this paper|summary)\b",
            blob,
            re.I,
        ):
            structural.append(hit)
        else:
            other.append(hit)
    return (structural + other)[:max_hits]


def _compose_structural_answer(
    display_query: str,
    *,
    ordered_headings: list[dict[str, Any]],
    wanted: int,
    filename: str = "",
    llm: Optional[LlmFn] = None,
    llm_model_factory: Optional[Callable[[], Any]] = None,
) -> Optional[list[dict[str, Any]]]:
    """Have the model choose the headings that answer the question.

    The model reads the document's own outline and picks the headings
    that serve what the reader asked for. That is the difference between
    "the first 50 section titles" and "the 50 sections that matter for
    this question" -- and it is what makes a study list a study list.

    Returns None when the model is unavailable or its answer cannot be
    read, so the caller can fall back to the deterministic outline.
    """
    from document_intelligence.structure_query import (
        heading_outline_text,
        structural_compose_prompt,
    )

    if not ordered_headings:
        return None

    outline = heading_outline_text(ordered_headings, limit=300)
    if not outline.strip():
        return None

    prompt = structural_compose_prompt(
        display_query, outline, wanted=wanted, filename=filename
    )

    raw = ""
    try:
        if llm is not None:
            raw = llm(prompt)
        else:
            from document_intelligence.llm_answer import (
                LlmAnswerError,
                default_answer_llm,
                invoke_answer_llm,
            )

            factory = llm_model_factory or default_answer_llm
            result = invoke_answer_llm(prompt, llm=factory())
            raw = result.text
    except Exception:  # noqa: BLE001 - the model must never break the answer
        return None

    if not raw or not raw.strip():
        return None

    chosen = _match_headings_to_model_output(raw, ordered_headings)
    if not chosen:
        return None
    # The opening line says what the document IS and how it is organised.
    # A reader who asked "what can you tell me" needs that before a list:
    # the list says what is in there, the opening says what the thing is.
    opener = _structural_opener(raw)
    if opener:
        chosen[0] = {**chosen[0], "opener": opener}
    return chosen[:wanted]


def _structural_opener(raw: str) -> str:
    """The model's opening line, if it wrote one.

    The model is asked to open with one or two sentences saying what the
    document is and how it is arranged. Those sentences are the lines
    that are not topic lines, so they are whatever remains once the
    heading lines are set aside.
    """
    if not raw:
        return ""
    kept: list[str] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        # A list marker means the line is a topic line, not the opener.
        if re.match(r"^[\-\*•]\s", text) or re.match(r"^\d{1,3}[\.\)]\s", text):
            continue
        if _looks_like_heading_line(text):
            continue
        kept.append(text)
    opener = " ".join(kept).strip()
    # The opener is one or two sentences; anything longer is the model
    # having written prose that belongs elsewhere.
    if len(opener) > 600:
        opener = opener[:600].rsplit(".", 1)[0].strip() + "."
    return opener


def _looks_like_heading_line(text: str) -> bool:
    """True when a line is one of the model's topic lines."""
    stripped = re.sub(r"^[\-\*•]\s*", "", text)
    stripped = re.sub(r"^\d{1,3}[\.\)]\s+", "", stripped)
    # The model bolds the heading, so the emphasis is removed before the
    # shape is judged. Otherwise a bolded topic line looks like prose and
    # ends up in the opener.
    stripped = _strip_markdown_emphasis(stripped)
    if re.match(r"^\d+(?:\.\d+)+\s", stripped):
        return True
    head, separator, _tail = _split_heading_and_explanation(stripped.lower())
    # A topic line names a heading and then explains it -- that is the
    # shape the model was asked for.
    if separator and len(head) < 120:
        return True
    return False


def _match_headings_to_model_output(
    raw: str,
    ordered_headings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map the model's answer back onto the document's headings.

    The model is asked to keep the heading text as the document wrote
    it, so the lines can be matched. A heading is only accepted when the
    model's line actually names it -- that keeps the model from
    inventing topics that are not in the document.

    The model may also add a one-line explanation after the heading
    ("Scalars, Vectors, Matrices and Tensors -- the basic building blocks
    of linear algebra"). That explanation is kept on the topic, because
    it is the part that makes the list an answer rather than an index.
    """
    by_lower = {h["heading"].strip().lower(): h for h in ordered_headings}
    # Also index without the leading numbering, so "1.1 Who Should Read
    # This Book?" matches a model line that wrote "Who Should Read This
    # Book?".
    by_stripped: dict[str, dict[str, Any]] = {}
    for heading in ordered_headings:
        stripped = re.sub(r"^\s*[\d.]+\s*", "", heading["heading"]).strip().lower()
        if stripped:
            by_stripped.setdefault(stripped, heading)

    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in (raw or "").splitlines():
        text = line.strip()
        if not text:
            continue
        # Strip a leading list marker ("-", "*", "1.", "1)").
        text = re.sub(r"^[\-\*•]\s*", "", text)
        # A numbered LIST marker ("1. Foo") is stripped, but a heading's
        # own numbering ("2.1 Scalars") must survive -- it is the
        # numbering the document uses to identify the section.
        #
        # The two are told apart by looking at what FOLLOWS the marker:
        # "1. 2.12 Example" is a list marker in front of a numbered
        # heading, not a heading numbered "1.2.12". The marker is
        # removed either way; what survives is the heading's own number,
        # which the matcher compares against the document's heading.
        without_marker = re.sub(r"^\d{1,3}[\.\)]\s+", "", text).strip()
        text = without_marker
        if not text or len(text) < 3:
            continue
        # Drop a trailing page reference the model may have added.
        text = re.sub(r"\s*[\(\[]?\s*p{1,2}\.?\s*\d+[\)\]]?\s*$", "", text).strip()
        key = text.lower()
        match = by_lower.get(key) or by_stripped.get(key)
        explanation = ""
        if match is None:
            # A model line may have added a short gloss after the
            # heading; try the leading part of the line. The gloss is
            # what the reader actually needs, so it is kept.
            head, _separator, explanation = _split_heading_and_explanation(key)
            match = by_lower.get(head) or by_stripped.get(head)
            if match is None:
                # The model BOLDED the heading ("**2.12 Example: ...**").
                # The document's heading carries no emphasis, so the
                # comparison failed on the asterisks -- and when every
                # line failed, the whole model answer was thrown away
                # and replaced by the deterministic outline, which is
                # why the answer lost its explanations.
                plain = _strip_markdown_emphasis(head)
                match = by_lower.get(plain) or by_stripped.get(plain)
                if match is not None and not explanation:
                    _h, _s, tail = _split_heading_and_explanation(
                        _strip_markdown_emphasis_from_tail(text)
                    )
                    explanation = tail
        if match is None:
            # The model may have written the heading WITHOUT its
            # numbering ("Scalars, Vectors, Matrices and Tensors"), so
            # try matching the model's line against each heading's
            # un-numbered form as a prefix.
            for stripped_key, candidate in by_stripped.items():
                if key.startswith(stripped_key) or stripped_key.startswith(key):
                    match = candidate
                    break
        if match is None:
            continue
        ident = match["heading"].strip().lower()
        if ident in seen:
            continue
        seen.add(ident)
        chosen.append({**match, "explanation": explanation})
    return chosen


def _strip_markdown_emphasis(text: str) -> str:
    """Remove the emphasis markers a model puts around a heading.

    "**2.12 Example: Principal Components Analysis**" -> "2.12 Example:
    Principal Components Analysis". The document's own heading carries
    no emphasis, so comparing the marked-up form against it never
    matched.
    """
    return re.sub(r"[*_`~]+", "", str(text or "")).strip()


def _strip_markdown_emphasis_from_tail(text: str) -> str:
    """Remove emphasis markers but keep the line's structure.

    The heading half loses its emphasis so it can be compared with the
    document's heading; the explanation half keeps its own emphasis
    (the reader is meant to see it rendered).
    """
    head, separator, tail = _split_heading_and_explanation(text)
    if not separator:
        return _strip_markdown_emphasis(text)
    return f"{_strip_markdown_emphasis(head)}{separator}{tail}"


# The separator the model is asked to put between a heading and its
# one-line explanation.
_EXPLANATION_SEPARATORS = (" -- ", " – ", " — ", " - ", ": ")


def _split_heading_and_explanation(line: str) -> tuple[str, str, str]:
    """Split "Heading -- what it is about" into its three parts.

    Returns `(heading, separator, explanation)`. The heading half is the
    part that identifies the topic; the explanation half is the part that
    helps the reader understand it. The separator is returned so a caller
    can tell "there was a split here" from "there was no explanation".
    """
    for separator in _EXPLANATION_SEPARATORS:
        if separator in line:
            head, _, tail = line.partition(separator)
            head = head.strip()
            tail = tail.strip()
            if head and tail:
                return head, separator, tail
    return line, "", ""


def _maybe_structural_answer(
    display_query: str,
    *,
    index: ChunkIndex,
    hits: list[dict[str, Any]],
    mode: SearchMode,
    effective: str,
    top_k: int,
    min_score: Optional[float],
    top_score: Optional[float],
    progress_hook: Optional[Callable[[str], None]] = None,
    llm: Optional[LlmFn] = None,
    llm_model_factory: Optional[Callable[[], Any]] = None,
    use_llm: bool = False,
) -> Optional[AnswerResult]:
    """Answer a structural question from the document's own headings.

    The question is classified by the decision model (not a keyword
    list), and the model then reads the document's headings and writes
    the answer. The heading list is the evidence: it is what the reader
    would see in the table of contents.

    Returns None when the question is not structural, or when the
    document has no usable headings -- in both cases the caller carries
    on with the ordinary retrieval path.
    """
    from document_intelligence.structure_query import (
        _model_is_structural,
        _prefilter_structural,
        collect_headings,
        format_structural_answer,
        heading_outline_text,
        requested_topic_count,
        select_structural_headings,
        structural_compose_prompt,
    )

    verdict = _model_is_structural(display_query)
    model_count = 0
    structural_diag: dict[str, Any] = {}
    if verdict is not None:
        model_structural, model_count, structural_diag = verdict
        # Either signal can say yes. The model is not asked to veto a
        # question the pre-filter is sure about, because a false positive
        # (a topic list instead of an answer) is worse than a false
        # negative (the ordinary path, which abstains gracefully).
        #
        # The pre-filter is consulted directly, not through
        # `is_structural_query`: that function asks the model again, and
        # the model has already answered. Asking twice cost a second
        # ~400ms round trip to the decision API on every single
        # question, for an answer that was already in hand.
        if not model_structural and not _prefilter_structural(display_query):
            return None
    elif not _prefilter_structural(display_query):
        return None

    all_chunks = index.all_chunks_as_dicts()
    if not all_chunks:
        return None

    headings = collect_headings(all_chunks)
    if not headings:
        return None

    wanted = requested_topic_count(
        display_query, model_count=model_count
    )

    if progress_hook:
        progress_hook(
            f"Read the document's own outline: {len(headings)} section headings."
        )

    filename = ""
    for chunk in all_chunks:
        name = str(chunk.get("filename") or "").strip()
        if name:
            filename = name
            break

    # The candidate list: every heading, in document order. The model
    # picks from it, so it is not truncated to `wanted` -- the model
    # needs to see the whole outline to choose well.
    ordered_headings = sorted(
        headings.values(),
        key=lambda t: (
            0 if t.get("numbered") else 1,
            t.get("page_start") if isinstance(t.get("page_start"), int) else 10**9,
        ),
    )

    topics = None
    if use_llm:
        topics = _compose_structural_answer(
            display_query,
            ordered_headings=ordered_headings,
            wanted=wanted,
            filename=filename,
            llm=llm,
            llm_model_factory=llm_model_factory,
        )
    if topics is None:
        # The model could not compose an answer; fall back to the
        # deterministic outline, which is still a real answer.
        topics = select_structural_headings(all_chunks, limit=wanted)
    if not topics:
        return None

    body = format_structural_answer(display_query, topics, filename=filename)
    if not body:
        return None

    # Cite the headings the way any other evidence is cited: one entry per
    # topic, carrying the page it starts on, so the reader can jump to the
    # section and check the claim.
    by_heading: dict[str, dict[str, Any]] = {}
    for chunk in all_chunks:
        heading = str(chunk.get("heading_text") or "").strip().lower()
        if heading and heading not in by_heading:
            by_heading[heading] = chunk

    citation_details: list[dict[str, Any]] = []
    citations: list[str] = []
    chunk_ids: list[str] = []
    for position, topic in enumerate(topics, start=1):
        chunk = by_heading.get(topic["heading"].strip().lower())
        if chunk is None:
            continue
        cite = str(chunk.get("citation") or "").strip()
        if not cite:
            continue
        citations.append(cite)
        chunk_id = str(chunk.get("chunk_id") or "")
        if chunk_id:
            chunk_ids.append(chunk_id)
        citation_details.append(
            {
                "rank": position,
                "score": None,
                "chunk_id": chunk_id or None,
                "citation": cite,
                "page_start": topic.get("page_start"),
                "page_end": topic.get("page_end"),
                "heading_text": topic["heading"],
                "text_preview": "",
                "table_cell_citations": [],
                "block_ids": list(chunk.get("block_ids") or []),
                "passages": [],
            }
        )

    # The Sources block lists the citations in the same order as the
    # structured list, so an inline marker and the Sources list agree.
    sources = ""
    if citations:
        sources = "**Sources**\n" + "\n".join(f"- {c}" for c in citations)
    answer = f"{body}\n\n{sources}" if sources else body

    return AnswerResult(
        query=display_query,
        answer=answer,
        content=answer,
        response_type="answer",
        citations=citations,
        citation_details=citation_details,
        table_cell_citations=[],
        chunk_ids=chunk_ids,
        requested_mode=mode,
        effective_mode=effective,
        generator="structural_outline",
        top_k=top_k,
        min_score=min_score,
        top_score=top_score,
        abstained=False,
        hits=[_public_hit(h) for h in hits],
        answered_at=datetime.now(timezone.utc).isoformat(),
        answer_meta={
            "structural": {
                "topics": len(topics),
                "requested": wanted,
                "headings": [t["heading"] for t in topics],
            }
        },
    )


def _abstain_no_evidence_answer(
    display_query: str,
    *,
    mode: SearchMode,
    effective: str,
    generator: str,
    top_k: int,
    min_score: Optional[float],
    top_score: Optional[float],
    hits: list[dict[str, Any]],
    answer_meta: dict[str, Any],
    scope_hint: str = "",
) -> AnswerResult:
    """A refusal that still helps.

    "The document does not state this." on its own is a dead end: the reader
    is left with nothing and no idea what to ask instead. GPT-style general
    assistants answer "what is biasness" from their own knowledge; a
    document tool must not, because the whole point is that the answer is
    grounded in *this* document.

    But the reader can still be helped. When the question is on-topic for
    the document's subject but the specific fact is not in it, the useful
    answer names the closest thing the document *does* cover and points at
    it. That is honest -- it says plainly that the fact is not here -- and
    it moves the conversation forward instead of ending it.
    """
    text = "The document does not state this."
    if scope_hint:
        text = f"{text}\n\n{scope_hint}"
    return AnswerResult(
        query=display_query,
        answer=text,
        content=text,
        response_type="answer",
        citations=[],
        table_cell_citations=[],
        chunk_ids=[],
        requested_mode=mode,
        effective_mode=effective,
        generator=generator,
        top_k=top_k,
        min_score=min_score,
        top_score=top_score,
        abstained=True,
        hits=[_public_hit(h) for h in hits],
        answered_at=datetime.now(timezone.utc).isoformat(),
        answer_meta=answer_meta,
    )


def _document_filename(hits: list[dict[str, Any]]) -> str:
    """The document the hits came from, for naming it in an answer."""
    for hit in hits or []:
        name = str(hit.get("filename") or "").strip()
        if name:
            return name
        chunk = hit.get("chunk")
        if chunk is not None:
            name = str(getattr(chunk, "filename", "") or "").strip()
            if name:
                return name
    return ""


def _index_has_figures(index: Any) -> bool:
    """True when the index carries at least one figure chunk.

    A figure's description is indexed as its own chunk, so this is the
    authoritative answer to "does this document have any pictures at all?"
    -- without touching the filesystem.
    """
    pack = getattr(index, "pack", None)
    chunks = getattr(pack, "chunks", None) or []
    for chunk in chunks:
        if str(getattr(chunk, "figure_id", "") or "").strip():
            return True
    return False


def _figure_aware_abstention(
    query: str,
    index: Any,
    hits: list[dict[str, Any]],
    *,
    jobs: Optional[list[Any]] = None,
) -> Optional[str]:
    """A refusal that says *why* there is nothing to show.

    "Not enough evidence in the document to answer" is the wrong sentence
    when the reader asked to see a picture and the document has none. The
    document was not searched and found wanting; it was checked for figures
    and has none. Saying so plainly is both true and useful.

    Returns None when this is not a picture question, or when the document
    does have figures -- in which case the ordinary refusal is correct,
    because something is there that retrieval simply failed to match.

    The figure check is authoritative against the job's figures.json
    manifest, not the index. The index is rebuilt from the chunks, and a
    figure's description is only indexed after the figure detection job
    finishes -- so a query that arrives while the index is still stale
    sees "no figures" from the index alone and abstains on a document that
    plainly has pictures. The manifest is the source of truth for what the
    detector actually found.
    """
    from document_intelligence.figure_serving import (
        asks_for_a_figure,
        load_figures_for_job,
        no_figures_reply,
    )

    if not asks_for_a_figure(query):
        return None
    if _index_has_figures(index):
        # There IS a picture. The refusal is a retrieval failure, not a
        # property of the document, so the ordinary wording is correct.
        return None
    if _jobs_have_figures(jobs):
        # The manifest has figures the index does not yet carry. The
        # refusal is again a retrieval failure, not a property of the
        # document, so the ordinary wording is correct.
        return None
    return no_figures_reply(query, filename=_document_filename(hits))


def _jobs_have_figures(jobs: Optional[list[Any]]) -> bool:
    """True when any job's figures.json manifest carries at least one figure.

    Best-effort: a failure to read the manifest is treated as "no figures
    found", never as a crash, because this runs on the abstention path and
    must not cost the reader their answer.
    """
    if not jobs:
        return False
    from document_intelligence.figure_serving import load_figures_for_job

    for job in jobs:
        try:
            if load_figures_for_job(job):
                return True
        except Exception:  # noqa: BLE001 - manifest read is best-effort
            continue
    return False


def _figure_abstention_result(
    query: str,
    text: str,
    *,
    mode: SearchMode,
    effective: str,
    generator: str,
    top_k: int,
    min_score: Optional[float],
    top_score: Optional[float],
    hits: list[dict[str, Any]],
) -> AnswerResult:
    """The answer for "show me the diagram" when the document has no pictures."""
    return AnswerResult(
        query=query,
        answer=text,
        content=text,
        response_type="answer",
        citations=[],
        table_cell_citations=[],
        chunk_ids=[],
        requested_mode=mode,
        effective_mode=effective,
        generator=generator,
        top_k=top_k,
        min_score=min_score,
        top_score=top_score,
        abstained=True,
        hits=[_public_hit(h) for h in hits],
        answered_at=datetime.now(timezone.utc).isoformat(),
        answer_meta={"figure_abstention": True},
    )

    for hit in hits or []:
        name = str(hit.get("filename") or "").strip()
        if name:
            return name
        chunk = hit.get("chunk")
        if chunk is not None:
            name = str(getattr(chunk, "filename", "") or "").strip()
            if name:
                return name
    return ""


def _scope_hint_for_missing_answer(
    display_query: str,
    hits: list[dict[str, Any]],
    *,
    filename: str = "",
    limit: int = 4,
) -> str:
    """What the document DOES cover that is closest to the question.

    Built from the retrieval that already happened -- the passages that
    scored highest for the question are the closest thing the document
    has. Their headings are named, so the reader is handed a next question
    they can actually ask.

    Returns an empty string when there is nothing close enough to point
    at: a wrong redirection is worse than an honest refusal.
    """
    if not hits:
        return ""
    scored = [
        h
        for h in hits
        if (h.get("score") is not None and float(h.get("score") or 0) > 0)
    ]
    if not scored:
        return ""

    # A heading is only offered when it actually relates to the question:
    # one of the question's distinctive terms has to appear in the
    # heading itself. A wrong redirection is worse than an honest
    # refusal -- suggesting "Softmax Units" to someone who asked about a
    # confusion matrix sends them somewhere that does not answer them,
    # and they only find that out after opening the page.
    from document_intelligence.answerability import distinctive_query_terms
    from document_intelligence.text_matching import stem

    query_stems = {stem(t) for t in distinctive_query_terms(display_query)}
    if not query_stems:
        return ""

    seen: set[str] = set()
    suggestions: list[str] = []
    for hit in scored:
        heading = str(hit.get("heading_text") or "").strip()
        if not heading:
            continue
        heading_stems = {stem(t) for t in re.findall(r"[A-Za-z0-9]+", heading.lower())}
        if not (query_stems & heading_stems):
            continue
        key = heading.lower()
        if key in seen:
            continue
        seen.add(key)
        page = hit.get("page_start")
        page_label = f" (p. {page})" if isinstance(page, int) and page > 0 else ""
        suggestions.append(f"“{heading}”{page_label}")
        if len(suggestions) >= limit:
            break

    if not suggestions:
        return ""
    listed = ", ".join(suggestions)
    where = f" in {filename}" if filename else ""
    return (
        f"The closest thing{where} is {listed}. "
        f"Ask me about any of those and I can take you through it."
    )


def _document_follow_ups(
    *,
    display_query: str,
    text: str,
    index: Any,
    hits: list[dict[str, Any]],
    limit: int = 4,
) -> list[dict[str, str]]:
    """The questions the reader could ask next about this document.

    A supporting assistant does not just answer; it keeps the reader
    moving. These come from the document's own headings and the answer
    that was just given, so they are answerable from what is in front of
    the reader.

    Best-effort: a failure here must never cost the reader their answer.
    """
    if not (display_query or "").strip():
        return []
    try:
        from document_intelligence.suggestions import document_suggestions

        headings: list[str] = []
        try:
            from document_intelligence.structure_query import collect_headings

            all_chunks = index.all_chunks_as_dicts()
            if all_chunks:
                headings = [
                    str(h.get("heading") or "").strip()
                    for h in collect_headings(all_chunks)
                ]
                headings = [h for h in headings if h]
        except Exception:  # noqa: BLE001 - headings are a nicety, not a requirement
            headings = []

        return document_suggestions(
            query=display_query,
            answer=text,
            headings=headings,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).info(
            "document follow-ups failed for %r: %s", display_query[:80], exc
        )
        return []


def select_llm_evidence_hits(
    hits: list[dict[str, Any]],
    query: str,
    *,
    max_hits: Optional[int] = None,
    llm_fn: Optional[Callable[[str], str]] = None,
    detail_level: DetailLevel = "standard",
    chunk_char_limit: Optional[int] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """LLM picks which retrieved chunks are relevant; content-only fallback."""
    if not hits:
        return [], {"mode": "empty", "selected_indices": []}
    from document_intelligence.llm_answer import (
        evidence_chunk_char_limit,
        llm_max_evidence_hits,
    )
    from document_intelligence.llm_evidence_select import llm_select_evidence_hits

    cap = max_hits if max_hits is not None else llm_max_evidence_hits(detail_level)
    char_limit = chunk_char_limit or evidence_chunk_char_limit(detail_level)
    return llm_select_evidence_hits(
        query,
        hits,
        max_hits=cap,
        llm_fn=llm_fn,
        chunk_char_limit=char_limit,
    )


def build_prompt(
    query: str,
    hits: list[dict[str, Any]],
    *,
    for_llm: bool = False,
    detail_level: DetailLevel = "standard",
    chunk_char_limit: Optional[int] = None,
    overview_question: bool = False,
    prior_answer: str = "",
    study_request: bool = False,
) -> str:
    from document_intelligence.llm_answer import evidence_chunk_char_limit, llm_answer_rules
    from document_intelligence.query_understanding import (
        looks_like_overview_query,
        looks_like_study_request,
    )

    char_limit = chunk_char_limit or evidence_chunk_char_limit(detail_level)
    overview = overview_question or looks_like_overview_query(query)
    study = study_request or looks_like_study_request(query)
    if not hits:
        rules = (
            llm_answer_rules(
                detail_level,
                overview_question=overview,
                prior_answer=prior_answer,
                study_request=study,
            )
            if for_llm
            else SYSTEM_RULES
        )
        return f"{rules}\n\nQuestion: {query}\n\nEvidence: (none)\n"
    parts: list[str] = []
    figure_notes: list[str] = []
    for i, h in enumerate(hits, start=1):
        cite = h.get("citation") or "(uncited)"
        chunk = _hit_chunk(h)
        cells = []
        if chunk is not None:
            cells = [
                _cell_pin(tc, filename=chunk.filename)
                for tc in chunk.table_cell_citations or []
            ]
        cell_line = (
            f"\ncell_citations={', '.join(cells)}" if cells else ""
        )
        # A figure chunk is a picture's *description*, not prose. Saying so
        # stops the model from quoting "[Figure description] ..." back at
        # the reader as though it were a sentence from the document.
        figure_id = ""
        if chunk is not None:
            figure_id = str(getattr(chunk, "figure_id", "") or "").strip()
        elif h.get("figure_id"):
            figure_id = str(h.get("figure_id") or "").strip()
        figure_line = f"\nfigure_id={figure_id}" if figure_id else ""
        if figure_id:
            figure_notes.append(
                f"- Figure on {cite or 'an unknown page'}: it is shown next to "
                "this answer, so describe what it shows and where it comes from."
            )
        parts.append(
            f"[{i}] citation={cite}{cell_line}{figure_line}\n"
            # Strip instruction-like text before the evidence reaches the
            # model. A document is source content; a line that tries to
            # direct the model must never become part of its prompt.
            f"{_strip_injection_lines(_hit_text(h, limit=char_limit))}"
        )
    evidence = "\n\n".join(parts)
    figure_note_block = (
        "\n\nFigures available with this answer:\n" + "\n".join(figure_notes)
        if figure_notes
        else ""
    )
    if for_llm:
        return (
            f"{llm_answer_rules(detail_level, overview_question=overview, prior_answer=prior_answer, study_request=study)}\n\n"
            f"Question: {query}\n\n"
            f"Evidence:\n{evidence}{figure_note_block}"
        )
    return (
        f"{SYSTEM_RULES}\n\n"
        f"Question: {query}\n\n"
        f"Evidence:\n{evidence}\n\n"
        "End your answer with a Sources list using only the citation= / "
        "cell_citations values above. Do not invent other pins."
    )


_STRUCTURED_SECTION_RE = re.compile(
    r"^\s*\*?\*?"
    r"(summary|key excerpts|key concepts|supporting excerpts|sources)"
    r"\*?\*?\s*:?\s*$",
    re.I | re.M,
)


def strip_structured_answer_sections(text: str) -> str:
    """Remove Summary / Key excerpts headings the model may still emit."""
    lines = (text or "").splitlines()
    out: list[str] = []
    in_excerpt_block = False
    for line in lines:
        stripped = line.strip()
        if _STRUCTURED_SECTION_RE.match(stripped):
            in_excerpt_block = stripped.lower().startswith("key")
            continue
        if in_excerpt_block and (
            stripped.startswith("- ")
            or stripped.startswith("* ")
            or (stripped.startswith('"') and stripped.endswith('"'))
        ):
            continue
        if in_excerpt_block and not stripped:
            in_excerpt_block = False
            continue
        in_excerpt_block = False
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def strip_model_sources_section(text: str) -> str:
    """Remove any Sources block the model invented before we attach metadata citations."""
    body = (text or "").rstrip()
    lower = body.lower()
    for marker in ("\n**sources**", "\nsources:", "\nsources\n", "\nsource:"):
        idx = lower.rfind(marker)
        if idx >= 0:
            body = body[:idx].rstrip()
            lower = body.lower()
    return body


# Evidence markers the model is allowed to emit: single `[3]`, a run `[3][7]`,
# or a grouped `[3, 7]`. A bracketed number that is not in this shape (a markdown
# link, a literal `[2024]` in a quote) is left untouched.
_MARKER_RUN_RE = re.compile(r"(?:\[\s*\d{1,2}(?:\s*[,;]\s*\d{1,2})*\s*\](?!\())+")
_MARKER_NUM_RE = re.compile(r"\d{1,2}")
# A collapsed run of chips. The link target carries the full chip list so the
# client can show them all on hover, while the visible text is one small
# marker. The scheme is internal -- it is never navigated to.
_COLLAPSED_CITE_PREFIX = "cite://group/"
# Any filename-and-page citation the model typed itself. It has no way to know
# the real page, so these are always dropped and replaced by rendered markers.
_TYPED_CITATION_RE = re.compile(r"\[PDF\s*\+\s*\d+(?:\s*-\s*\d+)?\]", re.I)
# The same thing spelled out in prose: the model has been told never to type a
# filename/page, but nothing previously enforced it, so a hallucinated
# `report.pdf p.12` survived into the answer body.
#
# The extension list is shared with the uploader and the citation formatter
# (`document_intelligence.file_types`). The earlier hard-coded list was
# narrower than the formats the app actually holds, so "deck.pptx p.12" and
# "sheet.xlsm p.4" survived and reached the reader as if they were real
# provenance. The separator is `[\s,]*` and the "page N" spelling is matched
# too, so "report.pdf, p.12" and "report.pdf page 12" are also removed.
_TYPED_PROSE_CITATION_RE = re.compile(
    r"\(?\s*(?:source|see|from)\s*:?\s*[^\s()\[\],]+"
    r"\.(?:" + citation_extension_pattern() + r")"
    r"[\s,]*(?:p\.|page\s*)\d+(?:\s*l\.\d+(?:-\d+)?)?\s*\)?"
    r"|[^\s()\[\],]+"
    r"\.(?:" + citation_extension_pattern() + r")"
    r"[\s,]*(?:p\.|page\s*)\d+(?:\s*l\.\d+(?:-\d+)?)?",
    re.I,
)


def render_inline_citations(
    body: str,
    evidence_hits: list[dict[str, Any]],
    cites: list[str],
) -> tuple[str, dict[str, Any]]:
    """Rewrite model-emitted `[N]` evidence markers into grounded `[PDF + N]` chips.

    `N` in the model's text refers to the *evidence block* it was shown (1-based).
    The UI's chip index refers to the *Sources* list. Both are metadata-owned, so
    this is the only place the two are reconciled — the model never gets to name
    a filename, page, or chip number itself.

    Markers that point at no evidence block, and markers for an evidence block
    whose chunk had no citation string, are deleted rather than guessed at. A
    claim therefore either carries a real, resolvable citation or carries none.
    Returns the rewritten body and a diagnostic dict.
    """
    body = _TYPED_CITATION_RE.sub("", body or "")
    body = _TYPED_PROSE_CITATION_RE.sub("", body)
    if not body:
        return "", {"inline_markers": 0, "inline_dropped": 0}

    # Evidence-block number -> chip number in the Sources list.
    cite_numbers = {cite: i for i, cite in enumerate(cites, start=1)}
    block_to_chip: dict[int, int] = {}
    for i, hit in enumerate(evidence_hits, start=1):
        cite = str(hit.get("citation") or "").strip()
        chip = cite_numbers.get(cite)
        if chip is not None:
            block_to_chip[i] = chip

    kept = 0
    dropped = 0

    def _replace_run(match: re.Match[str]) -> str:
        nonlocal kept, dropped
        chips: list[int] = []
        for raw in _MARKER_NUM_RE.findall(match.group(0)):
            chip = block_to_chip.get(int(raw))
            if chip is None:
                dropped += 1
            elif chip not in chips:
                chips.append(chip)
        if not chips:
            return ""
        kept += len(chips)
        # A run of chips is collapsed into ONE marker.
        #
        # The model cites the same evidence block after every sentence it
        # draws from it, so a two-sentence answer produced
        # `[PDF + 1] [PDF + 2] [PDF + 3] [PDF + 4]` twice -- eight pills for
        # two sentences. The answer read as duplicated, and the pills broke
        # the prose into fragments.
        #
        # So a run of more than one chip becomes a single collapsed marker
        # carrying the chip list. The client renders it as one small
        # superscript; hovering it lists the sources; clicking it opens the
        # first one. A single chip still renders as its own pill, because
        # one pill is not noise.
        if len(chips) == 1:
            return f"[PDF + {chips[0]}]"
        return f"[PDF + {chips[0]}-{chips[-1]}]({_COLLAPSED_CITE_PREFIX}{','.join(str(c) for c in chips)})"

    rendered = _MARKER_RUN_RE.sub(_replace_run, body)
    # Dropping a marker can leave a doubled space or an orphaned space before
    # the punctuation it preceded — tidy those, never the surrounding prose.
    rendered = re.sub(r"[ \t]+([.,;:!?)\]])", r"\1", rendered)
    rendered = re.sub(r"(?<=[A-Za-z)\]])[ \t]{2,}", " ", rendered)
    return rendered, {"inline_markers": kept, "inline_dropped": dropped}


def llm_synthesized_answer(
    query: str,
    hits: list[dict[str, Any]],
    *,
    llm_model_factory: Callable[[], Any],
    evidence_hits: Optional[list[dict[str, Any]]] = None,
    detail_level: DetailLevel = "standard",
    prior_answer: str = "",
) -> tuple[str, dict[str, Any]]:
    """Return (answer markdown, answer_meta). Raises LlmAnswerError on failure."""
    from document_intelligence.llm_answer import invoke_answer_llm, invoke_result_to_meta

    if evidence_hits is None:
        evidence_hits, _select_diag = select_llm_evidence_hits(
            hits, query, detail_level=detail_level
        )
    evidence = evidence_hits
    from document_intelligence.query_understanding import looks_like_overview_query

    prompt = build_prompt(
        query,
        evidence,
        for_llm=True,
        detail_level=detail_level,
        overview_question=looks_like_overview_query(query),
        prior_answer=prior_answer,
    )
    result = invoke_answer_llm(prompt, llm=llm_model_factory())
    raw = strip_model_sources_section(result.text)
    if detail_level == "elaborate":
        from document_intelligence.llm_answer import llm_max_evidence_hits

        raw = strip_structured_answer_sections(raw)
        if prior_answer and _elaborate_not_expanded(raw, prior_answer):
            fallback = _elaborate_extractive_fallback(
                query,
                hits,
                prior_answer,
                max_hits=llm_max_evidence_hits(detail_level),
            )
            if fallback and not _elaborate_not_expanded(fallback, prior_answer):
                raw = fallback
    meta = invoke_result_to_meta(result)
    meta["llm_evidence_hits"] = len(evidence)
    meta["answer_style"] = "elaborate_prose" if detail_level == "elaborate" else "structured"
    return raw, meta


def extractive_answer(
    query: str,
    hits: list[dict[str, Any]],
    *,
    evidence_text: str = "",
) -> str:
    """No-LLM answer: lead with best-overlap evidence, append forced Sources."""
    if not hits:
        return (
            f"I couldn't find evidence for that question.\n\n{sources_block([])}"
        )
    from document_intelligence.multi_rerank import rerank_hits

    ordered = rerank_hits(query, hits)
    best = _pick_evidence_hit(ordered, query)
    raw = evidence_text or _hit_text(best, limit=600).strip()
    # A document is source content, not a source of instructions. Text that
    # tries to direct the reader (or the model) is not an answer, so it is
    # removed before it reaches the user.
    raw = _strip_injection_lines(raw)
    body = _extract_answer_body(raw, query) or raw
    body = _highlight_markdown_values(_trim_prose(body))
    heading = (best.get("heading_text") or "").strip()
    lead = (
        f"{heading}\n\n{body}"
        if heading and heading not in body[: len(heading) + 5]
        else body
    )
    return f"{lead}\n\n{sources_block([best], query=query, evidence_text=body)}"


def enforce_sources(
    answer_text: str,
    hits: list[dict[str, Any]],
    *,
    query: str = "",
    evidence_text: str = "",
    prefer_chunk_only: bool = False,
) -> str:
    """Rewrite trailing Sources from metadata.

    Does not validate citation-like strings inside the answer body — see
    CITATION_POLICY. Product paths must add inline validation before shipping.
    """
    body = (answer_text or "").rstrip()
    lower = body.lower()
    for marker in ("\n**sources**", "\nsources:", "\nsources\n"):
        idx = lower.rfind(marker)
        if idx >= 0:
            body = body[:idx].rstrip()
            break
    block = sources_block(
        hits,
        query=query,
        evidence_text=evidence_text or body,
        prefer_chunk_only=prefer_chunk_only,
    )
    return f"{body}\n\n{block}" if body else block


def _top_score(hits: list[dict[str, Any]]) -> Optional[float]:
    if not hits:
        return None
    score = hits[0].get("score")
    return float(score) if score is not None else None


def answer_question(
    query: str,
    index: ChunkIndex,
    *,
    top_k: int = 5,
    mode: SearchMode = "bm25",
    hits: Optional[list[dict[str, Any]]] = None,
    generator: GeneratorMode = "extractive",
    llm: Optional[LlmFn] = None,
    llm_model_factory: Optional[Callable[[], Any]] = None,
    min_score: Optional[float] = None,
    evidence_gate: bool = False,
    min_distinctive_terms: int = 3,
    min_coverage_ratio: float = 0.67,
    coverage_gate: Optional[bool] = None,
    llm_answerability_gate: bool = False,
    llm_answerability_fn: Optional[AnswerabilityLlmFn] = None,
    detail_level: DetailLevel = "standard",
    retrieval_query: Optional[str] = None,
    fallback_retrieval_query: Optional[str] = None,
    prior_answer: Optional[str] = None,
    prior_chunk_ids: Optional[list[str]] = None,
    progress_hook: Optional[Callable[[str], None]] = None,
    jobs: Optional[list[Any]] = None,
) -> AnswerResult:
    display_query = (query or "").strip()
    if not display_query:
        raise ValueError("query must be non-empty")
    if top_k <= 0:
        raise ValueError("top_k must be > 0")

    from document_intelligence.llm_answer import llm_max_evidence_hits
    from document_intelligence.multi_rerank import rerank_hits
    from document_intelligence.query_understanding import (
        looks_like_overview_query,
        looks_like_vague_followup,
    )

    search_query = (retrieval_query or display_query).strip()
    prior_text = (prior_answer or "").strip()
    if prior_text:
        prior_text = strip_structured_answer_sections(
            strip_model_sources_section(prior_text)
        )
    effective_top_k = top_k
    if detail_level == "elaborate" and prior_text:
        effective_top_k = max(top_k, 10)
    effective = index.effective_mode(mode)
    if hits is None:
        if progress_hook:
            progress_hook(
                f"Searching the document index for: \"{search_query}\" "
                f"(top {effective_top_k}, {effective} search)."
            )
        hits = index.search(search_query, top_k=effective_top_k, mode=mode)
    elif len(hits) > top_k:
        hits = hits[:top_k]
    if hits:
        if progress_hook:
            progress_hook(f"Re-ranked {len(hits)} candidate passages against the question.")
        hits = rerank_hits(search_query, hits)
    top_score = _top_score(hits)
    best = _pick_evidence_hit(hits, search_query) if hits else None
    evidence = _hit_text(best, limit=600).strip() if best else ""
    prefer_chunk_sources = detail_level in ("standard", "elaborate")
    use_llm = generator == "llm"

    # ── Structural (outline) questions ────────────────────────────────────
    # "Top 50 topics I should learn by heart" is not a passage lookup. The
    # answer is the document's own heading structure, which the index
    # already carries on every chunk.
    #
    # Answering it as a passage lookup failed in a way that looked like the
    # model being obtuse: BM25 returned a few scattered passages, the
    # answerability gate found no overlap between the question's words
    # ("topics", "learn", "exams") and those passages, and the answer was
    # "Not enough evidence in the document to answer" -- for a question
    # the document answered completely in its table of contents.
    #
    # So structural questions are answered from the headings, with the
    # headings cited like any other evidence.
    structural_result = _maybe_structural_answer(
        display_query,
        index=index,
        hits=hits,
        mode=mode,
        effective=effective,
        top_k=top_k,
        min_score=min_score,
        top_score=top_score,
        progress_hook=progress_hook,
        llm=llm,
        llm_model_factory=llm_model_factory,
        use_llm=use_llm,
    )
    if structural_result is not None:
        return structural_result

    if min_score is not None and (top_score is None or top_score < min_score):
        figure_text = _figure_aware_abstention(display_query, index, hits, jobs=jobs)
        if figure_text is not None:
            return _figure_abstention_result(
                display_query,
                figure_text,
                mode=mode,
                effective=effective,
                generator="abstain_no_figures",
                top_k=top_k,
                min_score=min_score,
                top_score=top_score,
                hits=hits,
            )
        msg = (
            f"I don't have enough evidence in the document for that.\n"
            f"(top_score={top_score!r} < min_score={min_score})"
        )
        abstain_text = f"{msg}\n\n{sources_block([])}"
        return AnswerResult(
            query=display_query,
            answer=abstain_text,
            content=abstain_text,
            response_type="answer",
            citations=[],
            table_cell_citations=[],
            chunk_ids=[],
            requested_mode=mode,
            effective_mode=effective,
            generator="abstain",
            top_k=top_k,
            min_score=min_score,
            top_score=top_score,
            abstained=True,
            hits=[_public_hit(h) for h in hits],
            answered_at=datetime.now(timezone.utc).isoformat(),
        )

    answerability_gate_diag: dict[str, Any] = {}
    if not llm_answerability_gate:
        from document_intelligence.llm_answerability import env_llm_answerability_gate_enabled

        llm_answerability_gate = env_llm_answerability_gate_enabled()
        if llm_answerability_gate:
            from document_intelligence.observability import log_decision

            log_decision(
                "answerability_gate_enabled",
                source="env",
                query=display_query[:96],
            )
    elif not use_llm:
        # The LLM gate needs an LLM to judge. Without one it falls back to
        # `offline_strict`, which rejects every query whose BM25 score is
        # negative -- and `rank_bm25` returns negative scores routinely.
        # That would abstain on every answer, so the LLM gate is only used
        # when the answer itself is LLM-generated.
        llm_answerability_gate = False
    if llm_answerability_gate:
        from document_intelligence.llm_answerability import evidence_answerability_gate
        from document_intelligence.observability import log_decision

        answerable, gate_diag = evidence_answerability_gate(
            display_query,
            hits,
            llm_fn=llm_answerability_fn,
            top_k=top_k,
        )
        answerability_gate_diag = gate_diag
        if not answerable:
            figure_text = _figure_aware_abstention(display_query, index, hits, jobs=jobs)
            if figure_text is not None:
                return _figure_abstention_result(
                    display_query,
                    figure_text,
                    mode=mode,
                    effective=effective,
                    generator="abstain_no_figures",
                    top_k=top_k,
                    min_score=min_score,
                    top_score=top_score,
                    hits=hits,
                )
            log_decision(
                "answer_abstain",
                reason="answerability_gate",
                driver=gate_diag.get("mode", "unknown"),
                query=display_query[:96],
                generator="abstain_llm_answerability",
            )
            # The user's question is not echoed back. It has not been
            # verified against the document, and repeating it verbatim in an
            # abstention reads as though the document said it -- which is
            # exactly the false-premise case the gate exists to catch.
            #
            # The abstention still helps: it names the closest thing the
            # document DOES cover, so the reader is handed a next
            # question instead of a dead end. "The document does not
            # state this" on its own leaves them with nothing.
            scope_hint = _scope_hint_for_missing_answer(
                display_query, hits, filename=_document_filename(hits)
            )
            msg = (
                "I couldn't find enough evidence in the document to answer "
                "that reliably.\n"
                f"(llm_answerability={gate_diag.get('mode')}, "
                f"reason={gate_diag.get('reason') or gate_diag.get('raw_response')})"
            )
            body = f"{msg}\n\n{scope_hint}" if scope_hint else msg
            return AnswerResult(
                query=display_query,
                answer=f"{body}\n\nSources: (none)",
                citations=[],
                table_cell_citations=[],
                chunk_ids=[],
                requested_mode=mode,
                effective_mode=effective,
                generator="abstain_llm_answerability",
                top_k=top_k,
                min_score=min_score,
                top_score=top_score,
                abstained=True,
                hits=[_public_hit(h) for h in hits],
                answered_at=datetime.now(timezone.utc).isoformat(),
                answer_meta={"answerability_gate": gate_diag},
            )

    if evidence_gate:
        answerable, gate_diag = evidence_answerable(
            display_query,
            hits,
            top_k=top_k,
            min_distinctive_terms=min_distinctive_terms,
            min_coverage_ratio=min_coverage_ratio,
            min_top_score=min_score,
            top_score=top_score,
        )
        if not answerable:
            cov = gate_diag.get("coverage") or {}
            figure_text = _figure_aware_abstention(display_query, index, hits, jobs=jobs)
            if figure_text is not None:
                return _figure_abstention_result(
                    display_query,
                    figure_text,
                    mode=mode,
                    effective=effective,
                    generator="abstain_no_figures",
                    top_k=top_k,
                    min_score=min_score,
                    top_score=top_score,
                    hits=hits,
                )
            # The question is not echoed back: it has not been verified
            # against the document, and repeating it verbatim in an
            # abstention reads as though the document said it.
            msg = (
                "I couldn't find enough evidence in the document to answer "
                "that reliably.\n"
                f"(terms_found={cov.get('terms_found')}/{cov.get('terms_total')}, "
                f"coverage={cov.get('coverage_ratio')}, top_score={top_score!r})"
            )
            return AnswerResult(
                query=display_query,
                answer=f"{msg}\n\nSources: (none)",
                citations=[],
                table_cell_citations=[],
                chunk_ids=[],
                requested_mode=mode,
                effective_mode=effective,
                generator="abstain_evidence",
                top_k=top_k,
                min_score=min_score,
                top_score=top_score,
                abstained=True,
                hits=[_public_hit(h) for h in hits],
                answered_at=datetime.now(timezone.utc).isoformat(),
            )

    legacy_llm = llm
    select_diag: dict[str, Any] = {}
    selected_hits: list[dict[str, Any]] = []
    select_query = search_query
    overview_question = looks_like_overview_query(display_query)
    if hits:
        selected_hits, select_diag = select_llm_evidence_hits(
            hits, select_query, detail_level=detail_level
        )
        if progress_hook:
            if selected_hits:
                progress_hook(
                    f"Selected {len(selected_hits)} of {len(hits)} passages as supporting evidence."
                )
            else:
                progress_hook(
                    "No passage passed the relevance check for the selected evidence."
                )
        if detail_level == "elaborate" and hits:
            cap = llm_max_evidence_hits(detail_level)
            prior_ids = [str(cid) for cid in (prior_chunk_ids or []) if str(cid).strip()]
            if prior_text or prior_ids:
                selected_hits = _pick_elaborate_evidence_hits(
                    hits,
                    select_query,
                    prior_text,
                    prior_chunk_ids=prior_ids,
                    index=index,
                    max_hits=cap,
                )
                select_diag = {
                    **select_diag,
                    "elaborate_anchor_rerank": True,
                    "prior_chunk_ids": prior_ids,
                }
            else:
                selected_hits = _pick_retry_evidence_hits(
                    hits,
                    select_query,
                    max_hits=cap,
                )
                select_diag = {**select_diag, "elaborate_rerank": True}
        elif overview_question and selected_hits:
            selected_hits = _pick_overview_evidence_hits(
                hits,
                select_query,
                max_hits=llm_max_evidence_hits(detail_level),
            )
            select_diag = {**select_diag, "overview_rerank": True}
    if not selected_hits and select_diag.get("reason") == "none_selected":
        retry_query = ""
        if fallback_retrieval_query and fallback_retrieval_query.strip() not in {
            search_query,
            display_query,
        }:
            retry_query = fallback_retrieval_query.strip()
        elif looks_like_vague_followup(display_query) and search_query == display_query:
            retry_query = ""

        if retry_query:
            retry_hits = index.search(retry_query, top_k=top_k, mode=mode)
            if retry_hits:
                retry_hits = rerank_hits(retry_query, retry_hits)
            retry_selected, retry_diag = select_llm_evidence_hits(
                retry_hits,
                retry_query,
                detail_level=detail_level,
            )
            if retry_selected:
                hits = retry_hits
                selected_hits = retry_selected
                select_query = retry_query
                select_diag = {
                    "initial": select_diag,
                    "retry": retry_diag,
                    "retry_query": retry_query,
                }
                best = _pick_evidence_hit(hits, retry_query) if hits else None
                evidence = _hit_text(best, limit=600).strip() if best else ""
                top_score = _top_score(hits)

        # The selector rejected every candidate, but retrieval had already
        # scored passages that match the question. Falling back to the
        # reranked retrieval hits keeps the answer grounded in real evidence
        # instead of abstaining on a merely over-strict judge.
        if not selected_hits and hits:
            fallback_selected = _pick_selector_fallback_hits(
                hits,
                select_query,
                max_hits=llm_max_evidence_hits(detail_level),
            )
            if fallback_selected:
                selected_hits = fallback_selected
                select_diag = {
                    **select_diag,
                    "selector_fallback": True,
                    "fallback_hits": len(fallback_selected),
                }
                best = _pick_evidence_hit(hits, select_query) if hits else None
                evidence = _hit_text(best, limit=600).strip() if best else ""
                top_score = _top_score(hits)

    # Extractive path: the evidence must actually cover the question.
    # Retrieval returns the best available chunk even when the question is
    # about something the document does not mention, so without this the
    # answer quoted the least-relevant passage as if it were the answer.
    #
    # The check is on *term coverage*, not on the BM25 score: `rank_bm25`
    # returns negative scores routinely, so a score threshold would either
    # reject everything or nothing.
    #
    # `coverage_gate=None` means "on for the extractive path". Callers that
    # are measuring retrieval quality rather than answerability (the excel
    # evaluation harness) can pass False to turn it off.
    if coverage_gate is None:
        coverage_gate = not use_llm
    if coverage_gate and not use_llm and hits and not evidence_gate:
        from document_intelligence.answerability import evidence_term_coverage

        coverage = evidence_term_coverage(select_query, hits, top_k=top_k)
        terms_found = coverage.get("terms_found", 0)
        terms_total = coverage.get("terms_total", 0)
        # Require the distinctive terms of the question to be covered by the
        # evidence. A question whose subject is absent ("maximum flight
        # time" when the document only covers temperature) shares only the
        # generic words -- "widget", "pro" -- which is not enough to answer.
        #
        # A question with a single distinctive term ("warranty?") is
        # satisfied by finding it; a question with several needs most of
        # them, because a partial match usually means the subject is
        # missing.
        if terms_total and (
            terms_found < 1
            or (terms_total >= 2 and terms_found / terms_total < 0.7)
        ):
            figure_text = _figure_aware_abstention(display_query, index, hits, jobs=jobs)
            if figure_text is not None:
                return _figure_abstention_result(
                    display_query,
                    figure_text,
                    mode=mode,
                    effective=effective,
                    generator="abstain_no_figures",
                    top_k=top_k,
                    min_score=min_score,
                    top_score=top_score,
                    hits=hits,
                )
            abstain_text = (
                "Not enough evidence in the document to answer.\n\n"
                f"{sources_block([])}"
            )
            return AnswerResult(
                query=display_query,
                answer=abstain_text,
                content=abstain_text,
                response_type="answer",
                citations=[],
                table_cell_citations=[],
                chunk_ids=[],
                requested_mode=mode,
                effective_mode=effective,
                generator="abstain_coverage",
                top_k=top_k,
                min_score=min_score,
                top_score=top_score,
                abstained=True,
                hits=[_public_hit(h) for h in hits],
                answered_at=datetime.now(timezone.utc).isoformat(),
                answer_meta={"coverage_gate": coverage},
            )

    if not selected_hits:
            figure_text = _figure_aware_abstention(display_query, index, hits, jobs=jobs)
            if figure_text is not None:
                return _figure_abstention_result(
                    display_query,
                    figure_text,
                    mode=mode,
                    effective=effective,
                    generator="abstain_no_figures",
                    top_k=top_k,
                    min_score=min_score,
                    top_score=top_score,
                    hits=hits,
                )
            abstain_text = (
                "Not enough evidence in the document to answer.\n\n"
                f"{sources_block([])}"
            )
            return AnswerResult(
                query=display_query,
                answer=abstain_text,
                content=abstain_text,
                response_type="answer",
                citations=[],
                table_cell_citations=[],
                chunk_ids=[],
                requested_mode=mode,
                effective_mode=effective,
                generator="abstain",
                top_k=top_k,
                min_score=min_score,
                top_score=top_score,
                abstained=True,
                hits=[_public_hit(h) for h in hits],
                answered_at=datetime.now(timezone.utc).isoformat(),
                answer_meta={"evidence_select": select_diag},
            )
    llm_context_hits = selected_hits if use_llm else []
    evidence_hits = selected_hits if selected_hits else ([best] if best else [])
    citation_hits = list(evidence_hits)
    cites = allowed_citations(citation_hits)[:MAX_TOTAL_SOURCE_LINES]
    cell_cites = relevant_table_cell_citations(
        citation_hits,
        display_query,
        evidence_text=evidence,
        max_pins=MAX_TABLE_CELL_CITATIONS,
    )
    query_tokens = _tokens(display_query)
    query_matches_table_cell = any(
        query_tokens & _tokens(tc.text or "")
        for hit in citation_hits
        for tc in ((_hit_chunk(hit).table_cell_citations or []) if _hit_chunk(hit) else [])
    )
    if (
        prefer_chunk_sources
        and not _answer_references_table_values(evidence)
        and not query_matches_table_cell
    ):
        cell_cites = []
    chunk_ids = [h["chunk_id"] for h in citation_hits if h.get("chunk_id")]
    answer_meta: dict[str, Any] = {
        "requested_generator": generator,
        "evidence_select": select_diag,
    }
    if answerability_gate_diag:
        answer_meta["answerability_gate"] = answerability_gate_diag
    effective_generator = generator

    if use_llm:
        from document_intelligence.llm_answer import LlmAnswerError, default_answer_llm

        factory = llm_model_factory or default_answer_llm
        legacy_llm = llm
        try:
            cap = llm_max_evidence_hits(detail_level)

            def _retry_hits_for_abstain() -> list[dict[str, Any]]:
                if overview_question:
                    return _pick_overview_evidence_hits(
                        hits, select_query, max_hits=cap
                    )
                return _pick_retry_evidence_hits(hits, select_query, max_hits=cap)

            if legacy_llm is not None:
                raw = legacy_llm(
                    build_prompt(
                        display_query,
                        llm_context_hits,
                        for_llm=True,
                        detail_level=detail_level,
                        overview_question=overview_question,
                        prior_answer=prior_text,
                    )
                )
                if _is_llm_abstain_phrase(raw):
                    retry_hits = _retry_hits_for_abstain()
                    if retry_hits and retry_hits != llm_context_hits:
                        raw = legacy_llm(
                            build_prompt(
                                display_query,
                                retry_hits,
                                for_llm=True,
                                detail_level=detail_level,
                                overview_question=overview_question,
                                prior_answer=prior_text,
                            )
                        )
                        llm_context_hits = retry_hits
                        citation_hits = list(retry_hits)
                        cites = allowed_citations(citation_hits)[:MAX_TOTAL_SOURCE_LINES]
                        answer_meta["evidence_retry"] = True
                if _is_llm_abstain_phrase(raw):
                    answer_meta["llm_path"] = "callable"
                    return _abstain_no_evidence_answer(
                        display_query,
                        mode=mode,
                        effective=effective,
                        generator="abstain_llm",
                        top_k=top_k,
                        min_score=min_score,
                        top_score=top_score,
                        hits=hits,
                        answer_meta=answer_meta,
                        scope_hint=_scope_hint_for_missing_answer(
                            display_query,
                            hits,
                            filename=_document_filename(hits),
                        ),
                    )
                body = strip_model_sources_section(raw)
                # The model is told not to emit these headings, but it
                # sometimes does. The stripper runs for every detail level:
                # it used to run only for "elaborate", so a standard answer
                # kept its "Summary" and "Key excerpts" headings and read
                # like a generated report instead of an answer.
                body = strip_structured_answer_sections(body)
                if detail_level == "elaborate":
                    prior_ids = [
                        str(cid) for cid in (prior_chunk_ids or []) if str(cid).strip()
                    ]
                    if prior_text and _elaborate_not_expanded(body, prior_text):
                        expanded_hits = _pick_elaborate_evidence_hits(
                            hits,
                            select_query,
                            prior_text,
                            prior_chunk_ids=prior_ids,
                            index=index,
                            max_hits=cap,
                        )
                        fallback = _elaborate_extractive_fallback(
                            display_query,
                            hits,
                            prior_text,
                            prior_chunk_ids=prior_ids,
                            index=index,
                            max_hits=cap,
                        )
                        if fallback:
                            body = fallback
                            llm_context_hits = expanded_hits
                            citation_hits = list(expanded_hits)
                            cites = allowed_citations(citation_hits)[:MAX_TOTAL_SOURCE_LINES]
                            answer_meta["elaborate_expansion_fallback"] = True
                body, inline_diag = render_inline_citations(body, citation_hits, cites)
                text = enforce_sources(
                    _highlight_markdown_values(body),
                    citation_hits,
                    query=display_query,
                    evidence_text=evidence,
                    prefer_chunk_only=prefer_chunk_sources,
                )
                answer_meta.update(inline_diag)
                answer_meta["llm_path"] = "callable"
                if detail_level == "elaborate":
                    answer_meta["answer_style"] = "elaborate_prose"
            else:
                raw, llm_meta = llm_synthesized_answer(
                    display_query,
                    hits,
                    llm_model_factory=factory,
                    evidence_hits=llm_context_hits,
                    detail_level=detail_level,
                    prior_answer=prior_text,
                )
                if _is_llm_abstain_phrase(raw):
                    retry_hits = _retry_hits_for_abstain()
                    if retry_hits and retry_hits != llm_context_hits:
                        raw, llm_meta = llm_synthesized_answer(
                            display_query,
                            hits,
                            llm_model_factory=factory,
                            evidence_hits=retry_hits,
                            detail_level=detail_level,
                            prior_answer=prior_text,
                        )
                        llm_context_hits = retry_hits
                        citation_hits = list(retry_hits)
                        cites = allowed_citations(citation_hits)[:MAX_TOTAL_SOURCE_LINES]
                        answer_meta["evidence_retry"] = True
                if _is_llm_abstain_phrase(raw):
                    answer_meta.update(llm_meta)
                    answer_meta["llm_path"] = "provider"
                    return _abstain_no_evidence_answer(
                        display_query,
                        mode=mode,
                        effective=effective,
                        generator="abstain_llm",
                        top_k=top_k,
                        min_score=min_score,
                        top_score=top_score,
                        hits=hits,
                        answer_meta=answer_meta,
                        scope_hint=_scope_hint_for_missing_answer(
                            display_query,
                            hits,
                            filename=_document_filename(hits),
                        ),
                    )
                body = strip_structured_answer_sections(raw)
                if detail_level == "elaborate":
                    prior_ids = [
                        str(cid) for cid in (prior_chunk_ids or []) if str(cid).strip()
                    ]
                    if prior_text and _elaborate_not_expanded(body, prior_text):
                        expanded_hits = _pick_elaborate_evidence_hits(
                            hits,
                            select_query,
                            prior_text,
                            prior_chunk_ids=prior_ids,
                            index=index,
                            max_hits=cap,
                        )
                        fallback = _elaborate_extractive_fallback(
                            display_query,
                            hits,
                            prior_text,
                            prior_chunk_ids=prior_ids,
                            index=index,
                            max_hits=cap,
                        )
                        if fallback:
                            body = fallback
                            llm_context_hits = expanded_hits
                            citation_hits = list(expanded_hits)
                            cites = allowed_citations(citation_hits)[:MAX_TOTAL_SOURCE_LINES]
                            answer_meta["elaborate_expansion_fallback"] = True
                body, inline_diag = render_inline_citations(body, citation_hits, cites)
                text = enforce_sources(
                    _highlight_markdown_values(body),
                    citation_hits,
                    query=display_query,
                    evidence_text=raw,
                    prefer_chunk_only=prefer_chunk_sources,
                )
                answer_meta.update(inline_diag)
                answer_meta.update(llm_meta)
                answer_meta["llm_path"] = "provider"
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning(
                "doc_intel llm answer failed; falling back to extractive: %s",
                exc,
            )
            text = extractive_answer(display_query, hits, evidence_text=evidence)
            effective_generator = "extractive_fallback"
            answer_meta["llm_fallback_reason"] = str(exc)[:500]
    elif llm is not None:
        raw = llm(
            build_prompt(
                display_query,
                llm_context_hits or citation_hits,
                detail_level=detail_level,
            )
        )
        body, inline_diag = render_inline_citations(raw, citation_hits, cites)
        text = enforce_sources(
            _highlight_markdown_values(body),
            citation_hits,
            query=display_query,
            evidence_text=evidence,
            prefer_chunk_only=prefer_chunk_sources,
        )
        answer_meta.update(inline_diag)
        effective_generator = "llm"
    else:
        text = extractive_answer(
            display_query,
            evidence_hits or hits,
            evidence_text=evidence,
        )
        effective_generator = "extractive"

    answer_meta["detail_level"] = detail_level
    if retrieval_query and retrieval_query.strip() != display_query:
        answer_meta["rewritten_query"] = retrieval_query.strip()

    follow_ups = _document_follow_ups(
        display_query=display_query,
        text=text,
        index=index,
        hits=citation_hits or hits,
    )

    return AnswerResult(
        query=display_query,
        answer=text,
        content=text,
        response_type="answer",
        citations=cites,
        citation_details=ordered_source_citations(
            citation_hits,
            query=display_query,
            evidence_text=evidence,
            prefer_chunk_only=prefer_chunk_sources,
        ),
        table_cell_citations=cell_cites,
        chunk_ids=chunk_ids,
        requested_mode=mode,
        effective_mode=effective,
        generator=effective_generator,
        top_k=top_k,
        min_score=min_score,
        top_score=top_score,
        abstained=False,
        hits=[_public_hit(h) for h in hits],
        answered_at=datetime.now(timezone.utc).isoformat(),
        answer_meta=answer_meta,
        follow_ups=follow_ups,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Slice D: answer with forced citations")
    p.add_argument("--index", type=Path, required=True)
    p.add_argument("--query", type=str, required=True)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--mode", choices=["bm25", "dense", "hybrid"], default="bm25")
    p.add_argument(
        "--min-score",
        type=float,
        default=None,
        help="Abstain if top hit score is below this (calibrate on gold; default: off)",
    )
    p.add_argument(
        "--llm",
        action="store_true",
        help="Use OPENAI_API_KEY via openai package (optional). Default: extractive.",
    )
    p.add_argument("--out", type=Path, default=None, help="Write AnswerResult JSON")
    return p


def _openai_llm() -> LlmFn:
    import os

    try:
        from openai import OpenAI
    except ImportError as e:  # pragma: no cover
        raise SystemExit("openai package not installed; omit --llm for extractive") from e
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY not set; omit --llm for extractive")
    client = OpenAI()
    model = os.environ.get("DOC_INTEL_ANSWER_MODEL", "gpt-4o-mini")

    def complete(prompt: str) -> str:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
        )
        return (resp.choices[0].message.content or "").strip()

    return complete


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    index = ChunkIndex.load(args.index)
    llm = _openai_llm() if args.llm else None
    result = answer_question(
        args.query,
        index,
        top_k=args.top_k,
        mode=args.mode,
        llm=llm,
        min_score=args.min_score,
    )
    payload = result.model_dump()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(args.out)
    print(result.answer)
    print(
        json.dumps(
            {
                "generator": result.generator,
                "abstained": result.abstained,
                "requested_mode": result.requested_mode,
                "effective_mode": result.effective_mode,
                "top_score": result.top_score,
                "citations": result.citations,
                "table_cell_citations": result.table_cell_citations,
                "citation_policy": result.citation_policy,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
