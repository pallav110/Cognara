"""Multi-document retrieve/answer: per-job retrieval pools merged for one query."""
from __future__ import annotations

import os
from typing import Any, Optional

from models import DocIntelIngestJob

from document_intelligence.index import ChunkIndex, SearchMode
from document_intelligence.models import ChunkPack, DocumentChunk
from document_intelligence.multi_rerank import rerank_hit_candidates

DEFAULT_MAX_JOBS_PER_QUERY = 20
DEFAULT_TOP_K_PER_DOC = 3


class JobsNotFoundError(Exception):
    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__(f"jobs not found: {', '.join(missing)}")


class JobsNotReadyError(Exception):
    def __init__(self, jobs: list[tuple[str, str]]):
        """(job_id, status) pairs that are not completed."""
        self.jobs = jobs
        super().__init__(f"jobs not ready: {jobs}")


def max_jobs_per_query() -> int:
    raw = os.environ.get("DOC_INTEL_MAX_JOBS_PER_QUERY", "").strip()
    try:
        return int(raw) if raw else DEFAULT_MAX_JOBS_PER_QUERY
    except ValueError:
        return DEFAULT_MAX_JOBS_PER_QUERY


def resolve_top_k_per_doc(
    override: Optional[int] = None,
    *,
    default: int = DEFAULT_TOP_K_PER_DOC,
) -> int:
    if override is not None:
        return override
    raw = os.environ.get("DOC_INTEL_TOP_K_PER_DOC", "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def namespace_chunk(job: DocIntelIngestJob, chunk: DocumentChunk) -> DocumentChunk:
    """Attach job identity and real upload filename to a chunk.

    The chunk's own citation already starts with the filename
    (`format_citation` builds it that way). The old code partitioned it on
    the first space to re-attach the job filename -- which, for a filename
    containing a space, cut *inside* the name and produced
    "My Report.pdf Report.pdf p.1 l.1". The citation is only rebuilt when
    it does not already carry the filename.
    """
    cite = chunk.citation
    filename = job.filename or ""
    if filename:
        if not cite:
            cite = f"{filename} p.{chunk.page_start or '?'}"
        elif not cite.startswith(filename):
            # The citation names a different document (or has no filename);
            # prefix it so the reader sees which file the passage is from.
            cite = f"{filename} {cite}"
    return chunk.model_copy(
        update={
            "chunk_id": f"{job.id}::{chunk.chunk_id}",
            "document_id": job.id,
            "filename": job.filename or chunk.filename,
            "citation": cite,
        }
    )


def _hit_row(
    job: DocIntelIngestJob,
    raw_hit: dict[str, Any],
    *,
    namespaced: DocumentChunk,
) -> dict[str, Any]:
    cell_pins = [
        tc.format(filename=namespaced.filename)
        for tc in (namespaced.table_cell_citations or [])
    ]
    return {
        "score": raw_hit.get("score"),
        "chunk_id": namespaced.chunk_id,
        "citation": namespaced.citation,
        "page_start": namespaced.page_start,
        "page_end": namespaced.page_end,
        "heading_text": namespaced.heading_text,
        "table_id": namespaced.table_id,
        "table_cell_citations": cell_pins,
        "text_preview": (namespaced.text or "")[:240],
        "requested_mode": raw_hit.get("requested_mode"),
        "effective_mode": raw_hit.get("effective_mode"),
        "chunk": namespaced,
        "job_id": job.id,
        "filename": job.filename,
    }


def collect_per_job_hits(
    job_indexes: list[tuple[DocIntelIngestJob, ChunkIndex]],
    query: str,
    *,
    top_k_per_doc: int,
    mode: SearchMode,
) -> list[dict[str, Any]]:
    """Retrieve top_k_per_doc from each job index independently."""
    if top_k_per_doc <= 0:
        raise ValueError("top_k_per_doc must be > 0")
    candidates: list[dict[str, Any]] = []
    for job, index in job_indexes:
        for raw in index.search(query, top_k=top_k_per_doc, mode=mode):
            chunk = raw.get("chunk")
            if chunk is None:
                continue
            namespaced = namespace_chunk(job, chunk)
            candidates.append(_hit_row(job, raw, namespaced=namespaced))
    return candidates


def merge_ranked_hits(
    candidates: list[dict[str, Any]],
    *,
    top_k: int,
) -> list[dict[str, Any]]:
    """Global cap: sort by rerank_score (or BM25 score), dedupe, assign rank."""
    if top_k <= 0:
        raise ValueError("top_k must be > 0")
    ranked = sorted(
        candidates,
        key=lambda h: (
            float(h.get("rerank_score"))
            if h.get("rerank_score") is not None
            else float(h.get("score") or 0.0)
        ),
        reverse=True,
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for h in ranked:
        cid = str(h.get("chunk_id") or "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append(dict(h))
        if len(out) >= top_k:
            break
    for rank, h in enumerate(out, start=1):
        h["rank"] = rank
    return out


def candidate_pool_index(
    candidates: list[dict[str, Any]],
    *,
    policy: str = "per_job_pool",
) -> ChunkIndex:
    """BM25 index over the per-job candidate pool (for multi-doc answer)."""
    chunks: list[DocumentChunk] = []
    seen: set[str] = set()
    max_chars = 4000
    for h in candidates:
        chunk = h.get("chunk")
        if chunk is None:
            continue
        cid = chunk.chunk_id
        if cid in seen:
            continue
        seen.add(cid)
        chunks.append(chunk)
        max_chars = max(max_chars, chunk.max_chars_budget or 4000)
    pack = ChunkPack(
        document_id="multi",
        filename="multi",
        policy=policy,
        max_chars_budget=max_chars,
        chunk_count=len(chunks),
        chunks=chunks,
    )
    return ChunkIndex(pack)


def retrieve_merged_hits(
    job_indexes: list[tuple[DocIntelIngestJob, ChunkIndex]],
    query: str,
    *,
    top_k: int,
    top_k_per_doc: int,
    mode: SearchMode,
) -> tuple[list[dict[str, Any]], str]:
    """Per-job retrieval pool → globally ranked top_k hits."""
    candidates = collect_per_job_hits(
        job_indexes, query, top_k_per_doc=top_k_per_doc, mode=mode
    )
    candidates = rerank_hit_candidates(query, candidates)
    hits = merge_ranked_hits(candidates, top_k=top_k)
    effective = hits[0].get("effective_mode", mode) if hits else mode
    if job_indexes and not hits:
        effective = job_indexes[0][1].effective_mode(mode)
    return hits, str(effective)


def merge_job_indexes(
    job_indexes: list[tuple[DocIntelIngestJob, ChunkIndex]],
) -> ChunkIndex:
    """Single BM25 index over namespaced chunks from multiple completed jobs."""
    merged: list[DocumentChunk] = []
    max_chars = 4000
    for job, index in job_indexes:
        for chunk in index.pack.chunks:
            merged.append(namespace_chunk(job, chunk))
            max_chars = max(max_chars, chunk.max_chars_budget or 4000)

    if not merged:
        pack = ChunkPack(
            document_id="multi",
            filename="multi",
            policy="merged",
            max_chars_budget=max_chars,
            chunk_count=0,
            chunks=[],
        )
        return ChunkIndex(pack)

    pack = ChunkPack(
        document_id="multi",
        filename="multi",
        policy="merged",
        max_chars_budget=max_chars,
        chunk_count=len(merged),
        chunks=merged,
    )
    return ChunkIndex(pack)


def _job_lookup(job_indexes: list[tuple[DocIntelIngestJob, ChunkIndex]]) -> dict[str, DocIntelIngestJob]:
    return {job.id: job for job, _ in job_indexes}


def annotate_hits(
    hits: list[dict[str, Any]],
    *,
    jobs_by_id: dict[str, DocIntelIngestJob],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for h in hits:
        chunk = h.get("chunk")
        job_id = getattr(chunk, "document_id", None) if chunk is not None else None
        job = jobs_by_id.get(str(job_id)) if job_id else None
        row = dict(h)
        row.pop("chunk", None)
        row["job_id"] = job.id if job else job_id
        row["filename"] = (job.filename if job else None) or row.get("citation", "").split()[0]
        out.append(row)
    return out


def enrich_public_hits(
    hits: list[dict[str, Any]],
    *,
    jobs_by_id: dict[str, DocIntelIngestJob],
) -> list[dict[str, Any]]:
    """Add job_id/filename/connection_id to public hits using namespaced chunk_id.

    `connection_id` is what lets a citation resolve to the document the
    passage actually came from. One connection can hold several documents,
    so the chat's own connection id is not enough -- without this every
    citation in a multi-document answer pointed at the same document.
    """
    out: list[dict[str, Any]] = []
    for h in hits:
        row = dict(h)
        cid = str(row.get("chunk_id") or "")
        if "::" in cid:
            job_id, _ = cid.split("::", 1)
            row["job_id"] = job_id
            job = jobs_by_id.get(job_id)
            if job:
                row["filename"] = job.filename
                if getattr(job, "connection_id", None) is not None:
                    row["connection_id"] = int(job.connection_id)
        out.append(row)
    return out


def load_ready_job_indexes(
    jobs: list[DocIntelIngestJob],
) -> list[tuple[DocIntelIngestJob, ChunkIndex]]:
    from document_intelligence.query_service import JobIndexMissingError, JobNotReadyError, load_index_for_job

    not_ready: list[tuple[str, str]] = []
    loaded: list[tuple[DocIntelIngestJob, ChunkIndex]] = []
    for job in jobs:
        try:
            loaded.append((job, load_index_for_job(job)))
        except JobNotReadyError as exc:
            not_ready.append((exc.job_id, exc.status))
        except JobIndexMissingError:
            not_ready.append((job.id, "index_missing"))
    if not loaded:
        raise JobsNotReadyError(not_ready or [(j.id, getattr(j, "status", "") or "unknown") for j in jobs])
    return loaded
