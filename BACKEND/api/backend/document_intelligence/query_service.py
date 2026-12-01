"""Phase-3 Turn 2: company-scoped retrieve + answer over completed ingest indexes.

Loads on-disk ChunkIndex from the canonical artifact path only (never trusts
arbitrary DB paths). Reuses Phase-2 ChunkIndex.search / answer_question.
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from models import DocIntelIngestJob

from document_intelligence.answer import answer_question
from document_intelligence.index import ChunkIndex
from document_intelligence.ingest import STATUS_COMPLETED

SearchModeName = Literal["bm25", "dense", "hybrid"]


class JobNotReadyError(Exception):
    def __init__(self, job_id: str, status: str):
        self.job_id = job_id
        self.status = status
        super().__init__(f"job {job_id} is not ready (status={status})")


class JobIndexMissingError(Exception):
    def __init__(self, job_id: str):
        self.job_id = job_id
        super().__init__(f"job {job_id} index artifacts missing")


def canonical_index_dir(job: DocIntelIngestJob) -> Path:
    """Always derive index path from company/job/attempt — ignore DB absolute paths."""
    from document_intelligence.ingest import resolve_contained

    attempt = int(getattr(job, "attempt", 0) or 0)
    return resolve_contained(job.company_code, job.id, f"a{attempt}", "index")


# Loading an index is expensive and was done on every request.
#
# `ChunkIndex.load` reads the whole chunks.json and rebuilds BM25 from
# scratch -- tokenizing and stemming every chunk. On the 680-chunk Deep
# Learning book that is ~20s of a ~27s answer, while the search it enables
# takes 6ms. Nothing about the index depends on the request, so it is loaded
# once per (file, mtime, size) and reused.
#
# The key carries mtime and size rather than just the path because a
# re-ingest can rewrite chunks.json in place. A changed file therefore gets
# a new key and is read again, while the stale entry ages out.
_INDEX_CACHE: "OrderedDict[tuple, ChunkIndex]" = OrderedDict()
_INDEX_CACHE_MAX = 4


def _index_cache_key(index_dir: Path) -> Optional[tuple]:
    """Identity of the on-disk index, or None if it is not there."""
    chunks = index_dir / "chunks.json"
    try:
        stat = chunks.stat()
    except OSError:
        return None
    return (str(index_dir), stat.st_mtime_ns, stat.st_size)


def load_index_for_job(job: DocIntelIngestJob) -> ChunkIndex:
    if job.status != STATUS_COMPLETED:
        raise JobNotReadyError(job.id, job.status or "")
    index_dir = canonical_index_dir(job)
    if not index_dir.is_dir() or not (index_dir / "chunks.json").exists():
        raise JobIndexMissingError(job.id)

    key = _index_cache_key(index_dir)
    if key is not None:
        cached = _INDEX_CACHE.get(key)
        if cached is not None:
            _INDEX_CACHE.move_to_end(key)
            return cached

    index = ChunkIndex.load(index_dir)
    if key is not None:
        _INDEX_CACHE[key] = index
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > _INDEX_CACHE_MAX:
            _INDEX_CACHE.popitem(last=False)
    return index


def _chunk_lookup_for_indexes(
    loaded: list[tuple[DocIntelIngestJob, ChunkIndex]],
) -> Any:
    """Resolve a hit's chunk across every index in a multi-document answer.

    Multi-document chunk ids are namespaced `job_id::chunk_id`, and bare chunk
    ids repeat across documents (`chunk-0` exists in every pack), so the job
    prefix must pick the index — never a first-match scan over all of them.
    """
    by_job = {str(job.id): index for job, index in loaded}

    def lookup(chunk_id: Any) -> Any:
        key = str(chunk_id or "")
        if not key:
            return None
        if "::" in key:
            job_id, bare_id = key.split("::", 1)
            index = by_job.get(job_id)
            if index is None:
                return None
            chunk = index.chunk_by_id(bare_id)
            if chunk is None:
                return None
            return chunk.model_copy(update={"document_id": job_id})
        if len(by_job) == 1:
            return next(iter(by_job.values())).chunk_by_id(key)
        return None

    return lookup


def _attach_geometry_to_payload(
    payload: dict[str, Any],
    index: ChunkIndex,
    job: DocIntelIngestJob,
) -> None:
    """Give the answer's hits the same stored bboxes the retrieve path returns.

    The geometry is attached to `hits` AND to `citation_details`. The client
    renders the citation list, not the raw hit list, so geometry that only
    reaches `hits` never reaches the viewer: the drawer had nothing to paint
    and fell back to text matching, which needs the page on screen.
    """
    from document_intelligence.geometry import attach_geometry

    jobs_by_id = {str(job.id): job}
    hits = payload.get("hits")
    if isinstance(hits, list):
        attach_geometry(hits, index.chunk_by_id, jobs_by_id)
    citations = payload.get("citation_details")
    if isinstance(citations, list):
        # The citation list also needs the document identity, so the client
        # opens the document the passage came from rather than the chat's
        # connection.
        _stamp_document_identity(citations, job)
        attach_geometry(citations, index.chunk_by_id, jobs_by_id)


def _public_hit(hit: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank": hit.get("rank"),
        "score": hit.get("score"),
        "score_is_probability": bool(hit.get("score_is_probability")),
        "chunk_id": hit.get("chunk_id"),
        # Document identity. One connection can hold several documents, so
        # the client needs the job and the connection that holds it to open
        # the right file. These were dropped here, so every citation in a
        # multi-document answer resolved to the chat's connection.
        "job_id": hit.get("job_id"),
        "filename": hit.get("filename"),
        "connection_id": hit.get("connection_id"),
        "citation": hit.get("citation") or "",
        "page_start": hit.get("page_start"),
        "page_end": hit.get("page_end"),
        "heading_text": hit.get("heading_text") or "",
        "text_preview": hit.get("text_preview") or "",
        "requested_mode": hit.get("requested_mode"),
        "effective_mode": hit.get("effective_mode"),
        "table_cell_citations": hit.get("table_cell_citations") or [],
        "block_ids": hit.get("block_ids") or [],
        "passages": hit.get("passages") or [],
    }


def _stamp_document_identity(
    hits: Any,
    job: DocIntelIngestJob,
) -> None:
    """Set job_id / filename / connection_id on each public hit, in place.

    A connection may hold several documents, so the client needs to know
    which document a passage came from -- not just which connection the
    chat is bound to.
    """
    if not isinstance(hits, list):
        return
    connection_id = getattr(job, "connection_id", None)
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        hit["job_id"] = str(job.id)
        if not hit.get("filename"):
            hit["filename"] = job.filename
        if connection_id is not None and hit.get("connection_id") is None:
            hit["connection_id"] = int(connection_id)


def _public_hits_with_geometry(
    hits: list[dict[str, Any]],
    index: ChunkIndex,
    job: DocIntelIngestJob,
) -> list[dict[str, Any]]:
    """Public hits + stored bboxes, so the client can highlight the real passage."""
    from document_intelligence.geometry import attach_geometry

    public = [_public_hit(h) for h in hits]
    return attach_geometry(public, index.chunk_by_id, {str(job.id): job})


def retrieve_for_job(
    job: DocIntelIngestJob,
    query: str,
    *,
    top_k: int = 5,
    mode: SearchModeName = "bm25",
) -> dict[str, Any]:
    import logging
    import time

    from document_intelligence.observability import log_phase

    logger = logging.getLogger(__name__)
    timing = getattr(job, "timing_json", None)
    timing = timing if isinstance(timing, dict) else {}
    request_id = timing.get("request_id")
    t0 = time.perf_counter()
    log_phase(
        logger,
        "retrieve_start",
        request_id=request_id,
        job_id=job.id,
        company=job.company_code,
        attempt=int(getattr(job, "attempt", 0) or 0),
        mode=mode,
        top_k=top_k,
        query_len=len(query or ""),
    )
    index = load_index_for_job(job)
    hits = index.search(query, top_k=top_k, mode=mode)  # type: ignore[arg-type]
    seconds = round(time.perf_counter() - t0, 3)
    effective = index.effective_mode(mode)  # type: ignore[arg-type]
    log_phase(
        logger,
        "retrieve_done",
        request_id=request_id,
        job_id=job.id,
        company=job.company_code,
        attempt=int(getattr(job, "attempt", 0) or 0),
        hits=len(hits),
        effective_mode=effective,
        seconds=seconds,
    )
    return {
        "job_id": job.id,
        "filename": job.filename,
        "ingest_status": job.status,
        "query": query,
        "top_k": top_k,
        "requested_mode": mode,
        "effective_mode": effective,
        "hits": _public_hits_with_geometry(hits, index, job),
        "request_id": request_id,
    }


def answer_for_job(
    job: DocIntelIngestJob,
    query: str,
    *,
    top_k: int = 5,
    mode: SearchModeName = "bm25",
    min_score: Optional[float] = None,
    generator: str = "extractive",
    detail_level: str = "standard",
    retrieval_query: Optional[str] = None,
    fallback_retrieval_query: Optional[str] = None,
    answer_meta_extra: Optional[dict[str, Any]] = None,
    prior_answer: Optional[str] = None,
    prior_chunk_ids: Optional[list[str]] = None,
    progress_hook: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    import logging
    import time

    from document_intelligence.observability import log_phase

    logger = logging.getLogger(__name__)
    timing = getattr(job, "timing_json", None)
    timing = timing if isinstance(timing, dict) else {}
    request_id = timing.get("request_id")
    t0 = time.perf_counter()
    effective_top_k = top_k
    if detail_level == "elaborate" and (
        (prior_answer or "").strip() or (prior_chunk_ids or [])
    ):
        effective_top_k = max(top_k, 10)
    log_phase(
        logger,
        "answer_start",
        request_id=request_id,
        job_id=job.id,
        company=job.company_code,
        attempt=int(getattr(job, "attempt", 0) or 0),
        mode=mode,
        top_k=effective_top_k,
        min_score=min_score,
        generator=generator,
        query_len=len(query or ""),
    )
    index = load_index_for_job(job)
    search_q = (retrieval_query or query).strip()
    result = answer_question(
        query,
        index,
        top_k=effective_top_k,
        mode=mode,  # type: ignore[arg-type]
        min_score=min_score,
        generator=generator,  # type: ignore[arg-type]
        detail_level=detail_level,  # type: ignore[arg-type]
        retrieval_query=search_q,
        fallback_retrieval_query=fallback_retrieval_query,
        prior_answer=prior_answer,
        prior_chunk_ids=prior_chunk_ids,
        progress_hook=progress_hook,
        jobs=[job],
    )
    payload = result.model_dump()
    if answer_meta_extra:
        merged = dict(payload.get("answer_meta") or {})
        merged.update(answer_meta_extra)
        payload["answer_meta"] = merged
    # Stamp the document identity onto every hit so the client can open the
    # right document. One connection can hold several documents, so the
    # chat's connection id is not enough to identify the source passage.
    _stamp_document_identity(payload.get("hits"), job)
    _attach_geometry_to_payload(payload, index, job)
    # The figures that belong with this answer. A question that asks to see
    # a diagram gets the diagram; an answer that happens to be about one
    # gets it too.
    try:
        from document_intelligence.figure_serving import select_figures_for_answer

        payload["figures"] = select_figures_for_answer(
            query=query,
            jobs=[job],
            hits=payload.get("hits"),
        )
    except Exception as exc:  # noqa: BLE001 - figures are an enhancement
        logger.warning("figure selection failed for job %s: %s", job.id, exc)
        payload["figures"] = []
    seconds = round(time.perf_counter() - t0, 3)
    log_phase(
        logger,
        "answer_done",
        request_id=request_id,
        job_id=job.id,
        company=job.company_code,
        attempt=int(getattr(job, "attempt", 0) or 0),
        citations=len(payload.get("citations") or []),
        generator=payload.get("generator"),
        effective_mode=payload.get("effective_mode"),
        llm_latency_s=(payload.get("answer_meta") or {}).get("llm_latency_s"),
        seconds=seconds,
    )
    return {
        "job_id": job.id,
        "filename": job.filename,
        "ingest_status": job.status,
        "query": payload["query"],
        "answer": payload["answer"],
        "content": payload.get("content") or payload["answer"],
        "response_type": payload.get("response_type") or "answer",
        "citations": payload["citations"],
        "citation_details": payload.get("citation_details") or [],
        "table_cell_citations": payload["table_cell_citations"],
        "chunk_ids": payload["chunk_ids"],
        "requested_mode": payload["requested_mode"],
        "effective_mode": payload["effective_mode"],
        "generator": payload["generator"],
        "top_k": payload["top_k"],
        "min_score": payload["min_score"],
        "top_score": payload["top_score"],
        "abstained": payload["abstained"],
        "citation_policy": payload["citation_policy"],
        "hits": payload["hits"],
        "answered_at": payload["answered_at"],
        "answer_meta": payload.get("answer_meta") or {},
        "request_id": request_id,
        "figures": payload.get("figures") or [],
        "follow_ups": payload.get("follow_ups") or [],
    }


def retrieve_for_jobs(
    jobs: list[DocIntelIngestJob],
    query: str,
    *,
    top_k: int = 5,
    top_k_per_doc: Optional[int] = None,
    mode: SearchModeName = "bm25",
) -> dict[str, Any]:
    import logging
    import time

    from document_intelligence.multi_query import (
        load_ready_job_indexes,
        resolve_top_k_per_doc,
        retrieve_merged_hits,
    )
    from document_intelligence.observability import log_phase

    logger = logging.getLogger(__name__)
    t0 = time.perf_counter()
    job_ids = [j.id for j in jobs]
    log_phase(
        logger,
        "multi_retrieve_start",
        job_ids=",".join(job_ids[:5]),
        job_count=len(jobs),
        mode=mode,
        top_k=top_k,
        query_len=len(query or ""),
    )
    per_doc = resolve_top_k_per_doc(top_k_per_doc)
    loaded = load_ready_job_indexes(jobs)
    hits, effective = retrieve_merged_hits(
        loaded,
        query,
        top_k=top_k,
        top_k_per_doc=per_doc,
        mode=mode,  # type: ignore[arg-type]
    )
    public_hits = []
    for h in hits:
        row = _public_hit(h)
        row["job_id"] = h.get("job_id")
        row["filename"] = h.get("filename")
        public_hits.append(row)
    from document_intelligence.geometry import attach_geometry

    attach_geometry(public_hits, _chunk_lookup_for_indexes(loaded), {str(j.id): j for j, _ in loaded})
    seconds = round(time.perf_counter() - t0, 3)
    log_phase(
        logger,
        "multi_retrieve_done",
        job_count=len(jobs),
        hits=len(public_hits),
        effective_mode=effective,
        seconds=seconds,
    )
    return {
        "job_ids": job_ids,
        "documents": [
            {
                "job_id": j.id,
                "filename": j.filename,
                "ingest_status": j.status,
            }
            for j in jobs
        ],
        "query": query,
        "top_k": top_k,
        "requested_mode": mode,
        "effective_mode": effective,
        "hits": public_hits,
    }


def answer_for_jobs(
    jobs: list[DocIntelIngestJob],
    query: str,
    *,
    top_k: int = 5,
    top_k_per_doc: Optional[int] = None,
    mode: SearchModeName = "bm25",
    min_score: Optional[float] = None,
    generator: str = "extractive",
    detail_level: str = "standard",
    retrieval_query: Optional[str] = None,
    fallback_retrieval_query: Optional[str] = None,
    answer_meta_extra: Optional[dict[str, Any]] = None,
    prior_answer: Optional[str] = None,
    prior_chunk_ids: Optional[list[str]] = None,
    progress_hook: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    import logging
    import time

    from document_intelligence.multi_query import (
        candidate_pool_index,
        collect_per_job_hits,
        enrich_public_hits,
        load_ready_job_indexes,
        resolve_top_k_per_doc,
        retrieve_merged_hits,
    )
    from document_intelligence.observability import log_phase

    logger = logging.getLogger(__name__)
    t0 = time.perf_counter()
    effective_top_k = top_k
    if detail_level == "elaborate" and (
        (prior_answer or "").strip() or (prior_chunk_ids or [])
    ):
        effective_top_k = max(top_k, 10)
    job_ids = [j.id for j in jobs]
    log_phase(
        logger,
        "multi_answer_start",
        job_ids=",".join(job_ids[:5]),
        job_count=len(jobs),
        mode=mode,
        top_k=effective_top_k,
        min_score=min_score,
        generator=generator,
        query_len=len(query or ""),
    )
    per_doc = resolve_top_k_per_doc(top_k_per_doc)
    loaded = load_ready_job_indexes(jobs)
    search_q = (retrieval_query or query).strip()
    if progress_hook:
        names = [j.filename for j in jobs if getattr(j, "filename", None)]
        doc_note = f" across {len(names)} document(s)" if names else ""
        progress_hook(
            f"Searching the document index{doc_note} for: \"{search_q}\" (top {effective_top_k})."
        )
    hits, effective = retrieve_merged_hits(
        loaded,
        search_q,
        top_k=effective_top_k,
        top_k_per_doc=per_doc,
        mode=mode,  # type: ignore[arg-type]
    )
    candidates = collect_per_job_hits(
        loaded,
        search_q,
        top_k_per_doc=per_doc,
        mode=mode,  # type: ignore[arg-type]
    )
    index = candidate_pool_index(candidates)
    result = answer_question(
        query,
        index,
        top_k=effective_top_k,
        mode=mode,  # type: ignore[arg-type]
        hits=hits,
        min_score=min_score,
        generator=generator,  # type: ignore[arg-type]
        detail_level=detail_level,  # type: ignore[arg-type]
        retrieval_query=search_q,
        fallback_retrieval_query=fallback_retrieval_query,
        prior_answer=prior_answer,
        prior_chunk_ids=prior_chunk_ids,
        progress_hook=progress_hook,
    )
    jobs_by_id = {job.id: job for job, _ in loaded}
    payload = result.model_dump()
    if answer_meta_extra:
        merged = dict(payload.get("answer_meta") or {})
        merged.update(answer_meta_extra)
        payload["answer_meta"] = merged
    payload["hits"] = enrich_public_hits(payload.get("hits") or [], jobs_by_id=jobs_by_id)
    from document_intelligence.geometry import attach_geometry

    chunk_lookup = _chunk_lookup_for_indexes(loaded)
    attach_geometry(
        payload["hits"],
        chunk_lookup,
        jobs_by_id,
    )
    # The citation list is what the client renders. Geometry that only reaches
    # `hits` never reaches the viewer, so the drawer had nothing to paint.
    citation_details = payload.get("citation_details")
    if isinstance(citation_details, list):
        citation_details = enrich_public_hits(
            citation_details, jobs_by_id=jobs_by_id
        )
        attach_geometry(citation_details, chunk_lookup, jobs_by_id)
        payload["citation_details"] = citation_details
    seconds = round(time.perf_counter() - t0, 3)
    log_phase(
        logger,
        "multi_answer_done",
        job_count=len(jobs),
        citations=len(payload.get("citations") or []),
        generator=payload.get("generator"),
        seconds=seconds,
    )
    try:
        from document_intelligence.figure_serving import select_figures_for_answer

        payload["figures"] = select_figures_for_answer(
            query=query,
            jobs=list(jobs),
            hits=payload.get("hits"),
        )
    except Exception as exc:  # noqa: BLE001 - figures are an enhancement
        logger.warning("figure selection failed for %s document(s): %s", len(jobs), exc)
        payload["figures"] = []
    return {
        "job_ids": job_ids,
        "documents": [
            {
                "job_id": j.id,
                "filename": j.filename,
                "ingest_status": j.status,
            }
            for j in jobs
        ],
        "query": payload["query"],
        "answer": payload["answer"],
        "citations": payload["citations"],
        "citation_details": payload.get("citation_details") or [],
        "table_cell_citations": payload["table_cell_citations"],
        "chunk_ids": payload["chunk_ids"],
        "requested_mode": payload["requested_mode"],
        "effective_mode": payload["effective_mode"],
        "generator": payload["generator"],
        "top_k": payload["top_k"],
        "min_score": payload["min_score"],
        "top_score": payload["top_score"],
        "abstained": payload["abstained"],
        "citation_policy": payload["citation_policy"],
        "hits": payload["hits"],
        "answered_at": payload["answered_at"],
        "answer_meta": payload.get("answer_meta") or {},
        "figures": payload.get("figures") or [],
        "follow_ups": payload.get("follow_ups") or [],
    }
