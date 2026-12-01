"""Phase-3 API: async ingest + company-scoped retrieve/answer."""
from __future__ import annotations

import asyncio
import json
from typing import AsyncIterator, List, Literal, Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager, get_db
from core.dependencies import require_doc_intel_access
from document_intelligence import ingest as ingest_service
from document_intelligence import query_service
from models import User

router = APIRouter(prefix="/document-intelligence", tags=["Document Intelligence"])

SearchModeName = Literal["bm25", "dense", "hybrid"]


async def _sse_poll_job(job_id: str, company_code: str):
    """Short-lived session per SSE poll — do not hold a pool connection across sleeps."""
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as session:
        return await ingest_service.get_job_for_company(session, job_id, company_code)


class IngestEnqueueResponse(BaseModel):
    job_id: str
    status: str
    filename: str
    request_id: Optional[str] = None


class IngestStatusResponse(BaseModel):
    job_id: str
    company_code: str
    filename: str
    status: str
    percent: int
    step: Optional[str] = None
    error: Optional[str] = None
    chunk_count: Optional[int] = None
    pages_count: Optional[int] = None
    timing: Optional[dict] = None
    request_id: Optional[str] = None
    created_at: Optional[str] = None
    completed_at: Optional[str] = None


class IngestListResponse(BaseModel):
    jobs: List[IngestStatusResponse] = Field(default_factory=list)


class RetrieveRequest(BaseModel):
    query: str
    top_k: int = Field(default=5, ge=1, le=50)
    mode: SearchModeName = "bm25"


class AnswerRequest(BaseModel):
    query: str
    top_k: int = Field(default=5, ge=1, le=50)
    mode: SearchModeName = "bm25"
    min_score: Optional[float] = None
    generator: Literal["extractive", "llm"] = "extractive"


class RetrieveHit(BaseModel):
    rank: Optional[int] = None
    score: Optional[float] = None
    chunk_id: Optional[str] = None
    citation: str = ""
    page_start: Optional[int] = None
    page_end: Optional[int] = None
    heading_text: str = ""
    text_preview: str = ""
    requested_mode: Optional[str] = None
    effective_mode: Optional[str] = None
    table_cell_citations: List[str] = Field(default_factory=list)
    job_id: Optional[str] = None
    filename: Optional[str] = None


class RetrieveResponse(BaseModel):
    job_id: str
    filename: str
    ingest_status: str
    query: str
    top_k: int
    requested_mode: str
    effective_mode: str
    hits: List[RetrieveHit] = Field(default_factory=list)
    request_id: Optional[str] = None


class MultiQueryRequest(BaseModel):
    job_ids: List[str] = Field(..., min_length=1, max_length=20)
    query: str
    top_k: int = Field(default=5, ge=1, le=50)
    top_k_per_doc: Optional[int] = Field(default=None, ge=1, le=20)
    mode: SearchModeName = "bm25"
    min_score: Optional[float] = None
    generator: Literal["extractive", "llm"] = "extractive"


class MultiDocumentRef(BaseModel):
    job_id: str
    filename: str
    ingest_status: str


class MultiRetrieveResponse(BaseModel):
    job_ids: List[str] = Field(default_factory=list)
    documents: List[MultiDocumentRef] = Field(default_factory=list)
    query: str
    top_k: int
    requested_mode: str
    effective_mode: str
    hits: List[RetrieveHit] = Field(default_factory=list)


class MultiAnswerResponse(BaseModel):
    job_ids: List[str] = Field(default_factory=list)
    documents: List[MultiDocumentRef] = Field(default_factory=list)
    query: str
    answer: str
    citations: List[str] = Field(default_factory=list)
    table_cell_citations: List[str] = Field(default_factory=list)
    chunk_ids: List[str] = Field(default_factory=list)
    requested_mode: str
    effective_mode: str
    generator: str
    top_k: int
    min_score: Optional[float] = None
    top_score: Optional[float] = None
    abstained: bool = False
    citation_policy: Optional[str] = None
    hits: List[RetrieveHit] = Field(default_factory=list)
    answered_at: Optional[str] = None


class AnswerResponse(BaseModel):
    job_id: str
    filename: str
    ingest_status: str
    query: str
    answer: str
    content: Optional[str] = None
    response_type: str = "answer"
    citations: List[str] = Field(default_factory=list)
    table_cell_citations: List[str] = Field(default_factory=list)
    chunk_ids: List[str] = Field(default_factory=list)
    requested_mode: str
    effective_mode: str
    generator: str
    top_k: int
    min_score: Optional[float] = None
    top_score: Optional[float] = None
    abstained: bool = False
    citation_policy: Optional[str] = None
    hits: List[RetrieveHit] = Field(default_factory=list)
    answered_at: Optional[str] = None
    request_id: Optional[str] = None


def _company_code(user: User) -> str:
    code = getattr(user, "company_id", None) or ""
    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User has no company_id",
        )
    return str(code)


async def _completed_job_or_http(db: AsyncSession, job_id: str, company_code: str):
    job = await ingest_service.get_job_for_company(db, job_id, company_code)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ingest job not found"
        )
    if job.status != ingest_service.STATUS_COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Ingest job is not ready (status={job.status})",
        )
    return job


@router.post("/ingest", response_model=IngestEnqueueResponse)
async def enqueue_document_ingest(
    file: UploadFile = File(...),
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    company_code = _company_code(current_user)
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="filename required"
        )
    try:
        result = await ingest_service.enqueue_ingest(
            db,
            company_code=company_code,
            user_id=getattr(current_user, "id", None),
            upload=file,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return IngestEnqueueResponse(**result)


@router.get("/ingest/{job_id}", response_model=IngestStatusResponse)
async def get_ingest_status(
    job_id: str,
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    company_code = _company_code(current_user)
    job = await ingest_service.get_job_for_company(db, job_id, company_code)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ingest job not found"
        )
    return IngestStatusResponse(**ingest_service.job_to_dict(job))


@router.get("/ingest/{job_id}/events")
async def stream_ingest_status(
    job_id: str,
    current_user: User = Depends(require_doc_intel_access),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
):
    """Stream company-scoped ingest snapshots until the job reaches a terminal state.

    Caveats (intentional for this slice):
    - ``Last-Event-ID`` only seeds the next event id; it does **not** replay
      missed historical events. Clients get a fresh status snapshot, which is
      enough because job status is reconstructible from the DB row.
    - Each poll opens a short-lived DB session (see ``_sse_poll_job``) so a
      long-lived stream does not hold a pool connection across ``sleep``.
    """
    import logging
    import os
    import time as time_mod

    from document_intelligence.observability import log_phase

    log = logging.getLogger(__name__)
    company_code = _company_code(current_user)
    job = await _sse_poll_job(job_id, company_code)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ingest job not found"
        )

    try:
        event_id = max(0, int(last_event_id or "0"))
    except ValueError:
        event_id = 0

    try:
        max_seconds = int(os.environ.get("DOC_INTEL_SSE_MAX_SECONDS", "7800") or "7800")
    except ValueError:
        max_seconds = 1800

    timing0 = getattr(job, "timing_json", None)
    timing0 = timing0 if isinstance(timing0, dict) else {}
    request_id = timing0.get("request_id")
    log_phase(
        log,
        "sse_open",
        request_id=request_id,
        job_id=job_id,
        company=company_code,
        status=job.status,
        last_event_id=last_event_id,
        max_seconds=max_seconds,
    )

    async def events() -> AsyncIterator[str]:
        nonlocal event_id
        started = time_mod.monotonic()
        last_status = None
        try:
            while True:
                if time_mod.monotonic() - started > max_seconds:
                    event_id += 1
                    payload = json.dumps(
                        {
                            "job_id": job_id,
                            "status": "stream_timeout",
                            "detail": f"SSE exceeded {max_seconds}s",
                        },
                        separators=(",", ":"),
                    )
                    yield f"id: {event_id}\nevent: ingest_error\ndata: {payload}\n\n"
                    log_phase(
                        log,
                        "sse_timeout",
                        request_id=request_id,
                        job_id=job_id,
                        company=company_code,
                        max_seconds=max_seconds,
                    )
                    return

                current = await _sse_poll_job(job_id, company_code)
                if current is None:
                    event_id += 1
                    payload = json.dumps(
                        {"job_id": job_id, "status": "missing"},
                        separators=(",", ":"),
                    )
                    yield f"id: {event_id}\nevent: ingest_error\ndata: {payload}\n\n"
                    log_phase(
                        log,
                        "sse_missing",
                        request_id=request_id,
                        job_id=job_id,
                        company=company_code,
                    )
                    return

                event_id += 1
                snapshot = ingest_service.job_to_dict(current)
                payload = json.dumps(snapshot, separators=(",", ":"))
                yield f"id: {event_id}\nevent: ingest_status\ndata: {payload}\n\n"

                if current.status != last_status:
                    log_phase(
                        log,
                        "sse_status",
                        request_id=request_id,
                        job_id=job_id,
                        company=company_code,
                        status=current.status,
                        percent=current.percent,
                        step=current.step,
                        event_id=event_id,
                    )
                    last_status = current.status

                if current.status in ingest_service.TERMINAL:
                    log_phase(
                        log,
                        "sse_close",
                        request_id=request_id,
                        job_id=job_id,
                        company=company_code,
                        status=current.status,
                    )
                    return

                try:
                    await asyncio.sleep(1.5)
                    yield ": keep-alive\n\n"
                except asyncio.CancelledError:
                    log_phase(
                        log,
                        "sse_cancelled",
                        request_id=request_id,
                        job_id=job_id,
                        company=company_code,
                    )
                    return
        except Exception as exc:  # noqa: BLE001
            log_phase(
                log,
                "sse_error",
                request_id=request_id,
                job_id=job_id,
                company=company_code,
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
            raise

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/ingest", response_model=IngestListResponse)
async def list_ingest_jobs(
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
    limit: int = 50,
):
    company_code = _company_code(current_user)
    jobs = await ingest_service.list_jobs_for_company(
        db, company_code, limit=min(max(limit, 1), 200)
    )
    return IngestListResponse(
        jobs=[IngestStatusResponse(**ingest_service.job_to_dict(j)) for j in jobs]
    )


@router.post("/ingest/{job_id}/retrieve", response_model=RetrieveResponse)
async def retrieve_from_ingest(
    job_id: str,
    body: RetrieveRequest,
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    company_code = _company_code(current_user)
    job = await _completed_job_or_http(db, job_id, company_code)
    try:
        import logging

        from document_intelligence.observability import log_phase

        timing = getattr(job, "timing_json", None)
        timing = timing if isinstance(timing, dict) else {}
        log_phase(
            logging.getLogger(__name__),
            "api_retrieve",
            request_id=timing.get("request_id"),
            job_id=job_id,
            company=company_code,
            query_len=len(body.query or ""),
        )
        return query_service.retrieve_for_job(
            job, body.query, top_k=body.top_k, mode=body.mode
        )
    except query_service.JobIndexMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ingest index artifacts are missing",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.post("/ingest/{job_id}/answer", response_model=AnswerResponse)
async def answer_from_ingest(
    job_id: str,
    body: AnswerRequest,
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    company_code = _company_code(current_user)
    job = await _completed_job_or_http(db, job_id, company_code)
    try:
        import logging

        from document_intelligence.observability import log_phase

        timing = getattr(job, "timing_json", None)
        timing = timing if isinstance(timing, dict) else {}
        log_phase(
            logging.getLogger(__name__),
            "api_answer",
            request_id=timing.get("request_id"),
            job_id=job_id,
            company=company_code,
            query_len=len(body.query or ""),
        )
        return query_service.answer_for_job(
            job,
            body.query,
            top_k=body.top_k,
            mode=body.mode,
            min_score=body.min_score,
            generator=body.generator,
        )
    except query_service.JobIndexMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ingest index artifacts are missing",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


async def _load_multi_jobs(
    db: AsyncSession, body: MultiQueryRequest, company_code: str
) -> list:
    from document_intelligence.multi_query import max_jobs_per_query

    limit = max_jobs_per_query()
    if len(body.job_ids) > limit:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"at most {limit} job_ids per query",
        )
    try:
        return await ingest_service.get_jobs_for_company(
            db, body.job_ids, company_code
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post("/query/retrieve", response_model=MultiRetrieveResponse)
async def retrieve_across_jobs(
    body: MultiQueryRequest,
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    company_code = _company_code(current_user)
    jobs = await _load_multi_jobs(db, body, company_code)
    try:
        return query_service.retrieve_for_jobs(
            jobs,
            body.query,
            top_k=body.top_k,
            top_k_per_doc=body.top_k_per_doc,
            mode=body.mode,
        )
    except query_service.JobIndexMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ingest index artifacts are missing",
        ) from exc
    except Exception as exc:
        from document_intelligence.multi_query import JobsNotReadyError

        if isinstance(exc, JobsNotReadyError):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "one or more jobs are not ready", "jobs": exc.jobs},
            ) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        raise


@router.post("/query/answer", response_model=MultiAnswerResponse)
async def answer_across_jobs(
    body: MultiQueryRequest,
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    company_code = _company_code(current_user)
    jobs = await _load_multi_jobs(db, body, company_code)
    try:
        return query_service.answer_for_jobs(
            jobs,
            body.query,
            top_k=body.top_k,
            top_k_per_doc=body.top_k_per_doc,
            mode=body.mode,
            min_score=body.min_score,
            generator=body.generator,
        )
    except query_service.JobIndexMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ingest index artifacts are missing",
        ) from exc
    except Exception as exc:
        from document_intelligence.multi_query import JobsNotReadyError

        if isinstance(exc, JobsNotReadyError):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "one or more jobs are not ready", "jobs": exc.jobs},
            ) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        raise


@router.post("/ingest/{job_id}/retry", response_model=IngestEnqueueResponse)
async def retry_ingest_job(
    job_id: str,
    current_user: User = Depends(require_doc_intel_access),
    db: AsyncSession = Depends(get_db),
):
    """Wipe artifacts and re-queue. Allowed only for failed or stale-processing jobs."""
    company_code = _company_code(current_user)
    try:
        result = await ingest_service.retry_ingest(
            db, job_id=job_id, company_code=company_code
        )
    except ingest_service.RetryNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ingest job not found"
        )
    return IngestEnqueueResponse(**result)
