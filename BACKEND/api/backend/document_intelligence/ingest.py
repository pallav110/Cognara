"""Phase-3 document intelligence ingest (parse → chunk → index) + hardening.

Does not modify ParsedDocument or document_extractor.py.
Artifacts: DOC_INTEL_DATA_DIR / <company_code> / <job_id> / (local only; not KB Qdrant).

Hardening:
  - S3 orphan cleanup if DB commit fails after upload
  - Atomic claim of queued jobs; reclaim stale processing (incl. NULL updated_at)
  - Attempt token: claim/retry bumps attempt; workers commit only if attempt matches
  - Retry only for failed or stale-processing; bump attempt before wipe; dispatch-fail → failed
  - Attempt-scoped artifact dirs (a{N}/) so superseded workers cannot clobber the owner
  - Path containment for all local artifact IO
  - Ops logs use company/job_id/relative keys (no host paths in API)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import UploadFile
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models import Base, Connection, DocIntelIngestJob

try:
    from models import DocumentConnection
except ImportError:  # stale worker process imported models before sidecar class existed
    from sqlalchemy import DateTime, ForeignKey, Integer, String, Text  # noqa: F811

    from models import utcnow

    class DocumentConnection(Base):
        __tablename__ = "document_connections"
        connection_id = Column(Integer, ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True)
        ingest_job_id = Column(String(36), nullable=True, index=True)
        file_url = Column(String(1024), nullable=True)
        file_key = Column(String(512), nullable=True)
        filename = Column(String(255), nullable=True)
        ingest_status = Column(String(20), nullable=True)
        ingest_percent = Column(Integer, nullable=True)
        ingest_step = Column(String(50), nullable=True)
        chunk_count = Column(Integer, nullable=True)
        ingest_error = Column(Text, nullable=True)
        created_at = Column(DateTime, nullable=False, default=utcnow)
        updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)

logger = logging.getLogger(__name__)

STATUS_QUEUED = "queued"
STATUS_PROCESSING = "processing"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

TERMINAL = frozenset({STATUS_COMPLETED, STATUS_FAILED})
# The ingest layer's copy of the allow-list. It used to be a literal
# three-item set, which made it a FOURTH list to keep in sync -- and it
# was the one that rejected a Markdown file the uploader had already
# accepted. It now derives from the same tuple the uploader uses, so a
# format the door accepts is a format ingest can process.
from document_intelligence.file_types import DOCUMENT_UPLOAD_EXTENSIONS

ALLOWED_EXTENSIONS = DOCUMENT_UPLOAD_EXTENSIONS
DEFAULT_MAX_UPLOAD_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_ACTIVE_JOBS_PER_COMPANY = 5
DEFAULT_STALE_PROCESSING_SECONDS = 3600
DOCUMENT_CONNECTION_TYPE = "document"
DOCUMENT_PLACEHOLDER_USER = "__document__"

# --- Parse-stage progress -----------------------------------------------------
# Docling usually spends the whole ingest inside one convert() call, so the job
# would otherwise sit at percent=20/step="parsing" for minutes with no sign of
# life. A heartbeat keeps updated_at (and, when docling reports pages, percent)
# moving for the duration of the parse.
DEFAULT_PROGRESS_HEARTBEAT_SECONDS = 5
PARSE_PCT_START = 20  # matches the "parsing" checkpoint write below
PARSE_PCT_MAX = 50  # 55 belongs to the real chunking step; never overshoot it


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _progress_heartbeat_seconds() -> int:
    return max(1, _env_int("DOC_INTEL_PROGRESS_HEARTBEAT_SECONDS", DEFAULT_PROGRESS_HEARTBEAT_SECONDS))


def parse_percent(completed_pages: Any, total_pages: Any) -> Optional[int]:
    """Map docling page progress into the [PARSE_PCT_START, PARSE_PCT_MAX] band.

    Returns None when there is no usable page count, so callers can fall back to
    a plain heartbeat instead of inventing a percentage.
    """
    try:
        total = int(total_pages)
        done = int(completed_pages)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    done = max(0, min(done, total))
    span = PARSE_PCT_MAX - PARSE_PCT_START
    return PARSE_PCT_START + int(round(span * done / total))


def read_parse_progress(progress_path: Any) -> Optional[dict[str, Any]]:
    """Best-effort read of the parse worker's progress JSON. Never raises."""
    try:
        if progress_path is None:
            return None
        text = Path(progress_path).read_text(encoding="utf-8")
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _as_utc(value: Any) -> Optional[datetime]:
    """Normalize a datetime to aware UTC.

    Column defaults are aware (``models.utcnow``) but MySQL hands back naive
    DATETIME values, so both shapes reach here; assume naive means UTC.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def job_liveness(job: Any) -> dict[str, Any]:
    """Server-side elapsed/stall stamps for a job — never let the client own the clock.

    Non-processing jobs report nulls so the UI cannot render a running timer on a
    finished or queued job.
    """
    blank = {
        "updated_at": None,
        "step_started_at": None,
        "elapsed_seconds": None,
        "stall_seconds": None,
    }
    updated = getattr(job, "updated_at", None)
    created = getattr(job, "created_at", None)
    if isinstance(updated, datetime):
        blank["updated_at"] = updated.isoformat()
    if getattr(job, "status", None) != STATUS_PROCESSING:
        return blank
    now = datetime.now(timezone.utc)
    updated_utc = _as_utc(updated)
    created_utc = _as_utc(created)
    if updated_utc is not None:
        blank["step_started_at"] = updated.isoformat()
        blank["stall_seconds"] = max(0, int((now - updated_utc).total_seconds()))
    if created_utc is not None:
        blank["elapsed_seconds"] = max(0, int((now - created_utc).total_seconds()))
    return blank


_DOC_INTEL_S3_KEY_RE = re.compile(
    r"^doc_intel_(?P<stem>.+)_(?P<ts>\d+)\.(?P<ext>pdf|docx|xlsx)$",
    re.IGNORECASE,
)


def filename_from_doc_intel_s3_key(s3_key: str) -> Optional[str]:
    """Recover the upload stem from ``doc_intel_{stem}_{timestamp}.ext`` keys."""
    name = Path((s3_key or "").strip()).name
    match = _DOC_INTEL_S3_KEY_RE.match(name)
    if not match:
        return name or None
    return f"{match.group('stem')}.{match.group('ext').lower()}"


def resolve_document_ingest_filename(
    *,
    explicit: Optional[str] = None,
    file_locator: Optional[str] = None,
    s3_key: Optional[str] = None,
) -> str:
    """Pick a human filename for ingest jobs — never the connection display name."""
    candidate = (explicit or "").strip()
    if candidate and Path(candidate).suffix.lower() in ALLOWED_EXTENSIONS:
        return candidate

    key = (s3_key or "").strip()
    if not key and file_locator:
        locator = file_locator.strip()
        if locator.startswith(("http://", "https://")):
            from services.s3_storage import extract_s3_key_from_url

            key = extract_s3_key_from_url(locator)
        else:
            key = locator.lstrip("/")

    from_key = filename_from_doc_intel_s3_key(key) if key else None
    if from_key:
        return from_key

    if candidate:
        suffix = Path(key).suffix.lower() if key else ""
        if suffix in ALLOWED_EXTENSIONS and not Path(candidate).suffix:
            return f"{candidate}{suffix}"
        return candidate
    return "document.pdf"


class ArtifactPathError(ValueError):
    """Resolved path escapes the job artifact root."""


class RetryNotAllowedError(ValueError):
    """Job status does not allow wipe-and-rebuild retry."""


def data_root() -> Path:
    raw = os.environ.get("DOC_INTEL_DATA_DIR", "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "storage"


def artifact_dir_for(company_code: str, job_id: str) -> Path:
    return data_root() / company_code / job_id


def local_source_path(
    company_code: str,
    job_id: str,
    attempt: int,
    filename: str = "",
) -> Optional[Path]:
    """The ingested document's local copy, when the ingest left one behind.

    The ingest writes the bytes it downloaded to `<job>/a<N>/source<ext>` and
    that directory is a shared volume, so the API container can usually read
    the document without another S3 round trip.

    Serving a 15 MB textbook straight from S3 took 4-7 seconds; reading the
    same file from disk takes under 100 ms. The passage drawer waits for the
    whole document before it can render a page, so that difference is the
    difference between a usable drawer and a blank one.

    Returns None when there is no local copy, when the path escapes the
    artifact root, or when the file is empty -- the caller then falls back
    to S3.
    """
    suffix = Path(filename or "document.pdf").suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        suffix = ".pdf"
    try:
        candidate = resolve_contained(
            company_code, job_id, f"a{int(attempt or 0)}", f"source{suffix}"
        )
    except Exception:  # noqa: BLE001 - an unusable path is simply "no local copy"
        return None
    try:
        if not candidate.is_file():
            return None
        if candidate.stat().st_size <= 0:
            return None
    except OSError:
        return None
    return candidate


def artifact_log_key(company_code: str, job_id: str, relative: str = "") -> str:
    """Ops-safe key: company/job_id[/relative] — never an absolute host path."""
    base = f"{company_code}/{job_id}"
    rel = (relative or "").lstrip("/")
    return f"{base}/{rel}" if rel else base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _stale_seconds() -> int:
    raw = os.environ.get("DOC_INTEL_STALE_PROCESSING_SECONDS", "").strip()
    try:
        return int(raw) if raw else DEFAULT_STALE_PROCESSING_SECONDS
    except ValueError:
        return DEFAULT_STALE_PROCESSING_SECONDS


def _max_upload_bytes() -> int:
    raw = os.environ.get("DOC_INTEL_MAX_UPLOAD_BYTES", "").strip()
    try:
        return int(raw) if raw else DEFAULT_MAX_UPLOAD_BYTES
    except ValueError:
        return DEFAULT_MAX_UPLOAD_BYTES


def _max_active_jobs_per_company() -> int:
    raw = os.environ.get("DOC_INTEL_MAX_ACTIVE_JOBS_PER_COMPANY", "").strip()
    try:
        return int(raw) if raw else DEFAULT_MAX_ACTIVE_JOBS_PER_COMPANY
    except ValueError:
        return DEFAULT_MAX_ACTIVE_JOBS_PER_COMPANY


async def count_active_jobs(db: AsyncSession, company_code: str) -> int:
    """Queued or processing jobs for a company (upload quota)."""
    result = await db.execute(
        select(func.count())
        .select_from(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.company_code == company_code,
            DocIntelIngestJob.status.in_((STATUS_QUEUED, STATUS_PROCESSING)),
        )
    )
    return int(result.scalar() or 0)


def resolve_contained(company_code: str, job_id: str, *parts: str) -> Path:
    """Resolve a path under the job artifact root; raise if it escapes."""
    root = artifact_dir_for(company_code, job_id).resolve()
    candidate = root.joinpath(*parts).resolve() if parts else root
    if candidate != root and root not in candidate.parents:
        raise ArtifactPathError(
            f"path escapes artifact root for {artifact_log_key(company_code, job_id)}"
        )
    return candidate


def wipe_artifact_dir(company_code: str, job_id: str) -> bool:
    """Delete the job artifact directory if present (contained wipe only)."""
    root = resolve_contained(company_code, job_id)
    if not root.exists():
        return False
    shutil.rmtree(root)
    logger.info(
        "doc_intel wiped artifacts key=%s",
        artifact_log_key(company_code, job_id),
    )
    return True


def job_to_dict(job: DocIntelIngestJob) -> dict[str, Any]:
    from document_intelligence.observability import public_timing

    timing_raw = job.timing_json if isinstance(job.timing_json, dict) else None
    timing = public_timing(timing_raw)
    request_id = timing.get("request_id") if timing else None
    return {
        "job_id": job.id,
        "company_code": job.company_code,
        "filename": job.filename,
        "status": job.status,
        "percent": job.percent,
        "step": job.step,
        "error": job.error,
        "chunk_count": job.chunk_count,
        "pages_count": job.pages_count,
        "completed_pages": job.completed_pages,
        "timing": timing,
        "request_id": request_id,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "connection_id": getattr(job, "connection_id", None),
        **job_liveness(job),
    }


def apply_document_ingest_overlay(
    connection: Connection, sidecar: Optional[DocumentConnection]
) -> Connection:
    """Copy sidecar ingest fields onto the connection instance for response mapping."""
    connection.ingest_job_id = getattr(sidecar, "ingest_job_id", None) if sidecar else None
    connection.ingest_status = getattr(sidecar, "ingest_status", None) if sidecar else None
    connection.ingest_percent = getattr(sidecar, "ingest_percent", None) if sidecar else None
    connection.ingest_step = getattr(sidecar, "ingest_step", None) if sidecar else None
    connection.chunk_count = getattr(sidecar, "chunk_count", None) if sidecar else None
    connection.ingest_error = getattr(sidecar, "ingest_error", None) if sidecar else None
    return connection


async def get_document_connection_row(
    db: AsyncSession, connection_id: int
) -> Optional[DocumentConnection]:
    result = await db.execute(
        select(DocumentConnection).where(DocumentConnection.connection_id == connection_id)
    )
    return result.scalar_one_or_none()


async def attach_document_ingest_fields(
    db: AsyncSession, connections: list[Connection]
) -> None:
    ids = [
        int(c.id)
        for c in connections
        if c is not None
        and str(getattr(c, "type", "") or "").lower() == DOCUMENT_CONNECTION_TYPE
    ]
    if not ids:
        return
    result = await db.execute(
        select(DocumentConnection).where(DocumentConnection.connection_id.in_(ids))
    )
    by_id = {int(row.connection_id): row for row in result.scalars().all()}
    for connection in connections:
        if connection is None:
            continue
        apply_document_ingest_overlay(connection, by_id.get(int(connection.id)))


async def upsert_document_connection_row(
    db: AsyncSession,
    *,
    connection_id: int,
    ingest_job_id: Optional[str] = None,
    file_url: Optional[str] = None,
    file_key: Optional[str] = None,
    filename: Optional[str] = None,
    ingest_status: Optional[str] = None,
    ingest_percent: Optional[int] = None,
    ingest_step: Optional[str] = None,
    chunk_count: Optional[int] = None,
    ingest_error: Optional[str] = None,
) -> DocumentConnection:
    row = await get_document_connection_row(db, connection_id)
    if row is None:
        row = DocumentConnection(connection_id=connection_id)
        db.add(row)
    if ingest_job_id is not None:
        row.ingest_job_id = ingest_job_id
    if file_url is not None:
        row.file_url = file_url
    if file_key is not None:
        row.file_key = file_key
    if filename is not None:
        row.filename = filename
    if ingest_status is not None:
        row.ingest_status = ingest_status
    if ingest_percent is not None:
        row.ingest_percent = ingest_percent
    row.ingest_step = ingest_step
    row.chunk_count = chunk_count
    row.ingest_error = ingest_error
    row.updated_at = _utcnow()
    await db.flush()
    return row


def job_ingest_status_entry(job: DocIntelIngestJob) -> dict[str, Any]:
    """Per-file ingest status for multi-document connections."""
    base = job_to_dict(job)
    return {
        "filename": base.get("filename") or "document",
        "status": base["status"],
        "percent": base["percent"],
        "step": base.get("step"),
        "chunk_count": base.get("chunk_count"),
        "request_id": base.get("request_id"),
        "error": base.get("error"),
        "timing": base.get("timing"),
        "ingest_job_id": job.id,
        "pages_count": base.get("pages_count"),
        "completed_pages": base.get("completed_pages"),
        "created_at": base.get("created_at"),
        "completed_at": base.get("completed_at"),
        "updated_at": base.get("updated_at"),
        "step_started_at": base.get("step_started_at"),
        "elapsed_seconds": base.get("elapsed_seconds"),
        "stall_seconds": base.get("stall_seconds"),
    }


def aggregate_jobs_ingest_status(
    jobs: list[DocIntelIngestJob],
    *,
    connection_name: str = "",
) -> dict[str, Any]:
    """Roll up per-job ingest progress into one connection-level status."""
    if not jobs:
        return {
            "filename": connection_name or "document",
            "status": STATUS_QUEUED,
            "percent": 0,
            "step": "queued",
            "chunk_count": None,
            "request_id": None,
            "error": None,
            "timing": None,
            "ingest_job_id": None,
            "pages_count": None,
            "completed_pages": None,
            "created_at": None,
            "completed_at": None,
            "updated_at": None,
            "step_started_at": None,
            "elapsed_seconds": None,
            "stall_seconds": None,
        }

    statuses = [j.status or STATUS_QUEUED for j in jobs]
    if any(s == STATUS_PROCESSING for s in statuses):
        rollup_status = STATUS_PROCESSING
    elif any(s == STATUS_QUEUED for s in statuses):
        rollup_status = STATUS_QUEUED
    elif all(s == STATUS_COMPLETED for s in statuses):
        rollup_status = STATUS_COMPLETED
    elif any(s == STATUS_FAILED for s in statuses):
        rollup_status = STATUS_FAILED
    else:
        rollup_status = statuses[-1]

    percent = round(sum(int(j.percent or 0) for j in jobs) / len(jobs))
    chunk_total = sum(int(j.chunk_count or 0) for j in jobs if j.chunk_count is not None)
    if len(jobs) == 1:
        filename = jobs[0].filename or connection_name or "document"
    else:
        filename = f"{len(jobs)} documents"

    active_job = next(
        (j for j in jobs if j.status in {STATUS_PROCESSING, STATUS_QUEUED}),
        jobs[-1],
    )
    base = job_to_dict(active_job)
    errors = [j.error for j in jobs if j.error]
    error = errors[0] if errors and rollup_status == STATUS_FAILED else None
    completed_at = None
    if rollup_status == STATUS_COMPLETED:
        completed = [j.completed_at for j in jobs if j.completed_at]
        completed_at = max(completed).isoformat() if completed else None

    return {
        "filename": filename,
        "status": rollup_status,
        "percent": percent,
        "step": base.get("step"),
        "chunk_count": chunk_total or None,
        "request_id": base.get("request_id"),
        "error": error,
        "timing": base.get("timing"),
        "ingest_job_id": active_job.id,
        # The running job's own page count. Summing pages across files would be
        # meaningless beside `percent`, which is an average over those same files.
        "pages_count": base.get("pages_count"),
        "completed_pages": base.get("completed_pages"),
        "created_at": jobs[0].created_at.isoformat() if jobs[0].created_at else None,
        "completed_at": completed_at,
        # Roll liveness up from the job that is actually running.
        **job_liveness(active_job),
    }


def connection_ingest_status_dict(
    connection: Connection,
    job: Optional[DocIntelIngestJob] = None,
    sidecar: Optional[DocumentConnection] = None,
    jobs: Optional[list[DocIntelIngestJob]] = None,
) -> dict[str, Any]:
    """Connection-scoped status payload (aligns with job status field names)."""
    if jobs:
        agg = aggregate_jobs_ingest_status(
            jobs, connection_name=connection.connection_name or ""
        )
        payload = {
            "connection_id": connection.id,
            "files": [job_ingest_status_entry(j) for j in jobs],
            **agg,
        }
        return payload
    if job is not None:
        base = job_to_dict(job)
        return {
            "connection_id": connection.id,
            "files": [job_ingest_status_entry(job)],
            "filename": base.get("filename")
            or (sidecar.filename if sidecar else None)
            or connection.connection_name,
            "status": base["status"],
            "percent": base["percent"],
            "step": base.get("step"),
            "chunk_count": base.get("chunk_count"),
            "request_id": base.get("request_id"),
            "error": base.get("error"),
            "timing": base.get("timing"),
            "ingest_job_id": job.id,
            "pages_count": base.get("pages_count"),
        "completed_pages": base.get("completed_pages"),
            "created_at": base.get("created_at"),
            "completed_at": base.get("completed_at"),
            "updated_at": base.get("updated_at"),
            "step_started_at": base.get("step_started_at"),
            "elapsed_seconds": base.get("elapsed_seconds"),
            "stall_seconds": base.get("stall_seconds"),
        }
    return {
        "connection_id": connection.id,
        "files": [],
        "filename": (sidecar.filename if sidecar else None) or connection.connection_name,
        "status": (sidecar.ingest_status if sidecar else None)
        or getattr(connection, "ingest_status", None)
        or STATUS_QUEUED,
        "percent": (sidecar.ingest_percent if sidecar else None)
        or getattr(connection, "ingest_percent", None)
        or 0,
        "step": (sidecar.ingest_step if sidecar else None)
        or getattr(connection, "ingest_step", None),
        "chunk_count": (sidecar.chunk_count if sidecar else None)
        or getattr(connection, "chunk_count", None),
        "request_id": None,
        "error": (sidecar.ingest_error if sidecar else None)
        or getattr(connection, "ingest_error", None),
        "timing": None,
        "ingest_job_id": (sidecar.ingest_job_id if sidecar else None)
        or getattr(connection, "ingest_job_id", None),
        "pages_count": None,
        "completed_pages": None,
        "created_at": None,
        "completed_at": None,
        "updated_at": None,
        "step_started_at": None,
        "elapsed_seconds": None,
        "stall_seconds": None,
    }


async def sync_connection_sidecar_from_jobs(
    db: AsyncSession,
    connection_id: int,
    company_code: str,
) -> None:
    """Roll up all ingest jobs for a connection onto the document sidecar."""
    jobs = await get_jobs_for_connection(db, connection_id, company_code)
    if not jobs:
        return
    agg = aggregate_jobs_ingest_status(jobs)
    latest = jobs[-1]
    await upsert_document_connection_row(
        db,
        connection_id=connection_id,
        ingest_job_id=latest.id,
        file_url=latest.s3_url,
        file_key=latest.s3_key,
        filename=agg["filename"],
        ingest_status=agg["status"],
        ingest_percent=agg["percent"],
        ingest_step=agg["step"],
        chunk_count=agg["chunk_count"],
        ingest_error=agg["error"],
    )
    await db.execute(
        update(Connection)
        .where(Connection.id == connection_id)
        .values(isConnected=1 if agg["status"] == STATUS_COMPLETED else 0)
    )
    await db.commit()


async def mirror_job_to_connection(db: AsyncSession, job: DocIntelIngestJob) -> None:
    """Copy ingest progress onto the document sidecar (not the connections table)."""
    conn_id = getattr(job, "connection_id", None)
    if not conn_id:
        return
    await sync_connection_sidecar_from_jobs(
        db, int(conn_id), str(job.company_code or "")
    )


async def _load_job(db: AsyncSession, job_id: str) -> Optional[DocIntelIngestJob]:
    result = await db.execute(
        select(DocIntelIngestJob).where(DocIntelIngestJob.id == job_id)
    )
    return result.scalar_one_or_none()


def _validate_upload(upload: UploadFile) -> tuple[str, int]:
    filename = upload.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise ValueError(f"document type must be one of: {allowed}")

    stream = upload.file
    try:
        stream.seek(0, 2)
        size = stream.tell()
        stream.seek(0)
    except (AttributeError, OSError) as exc:
        raise ValueError("could not determine upload size") from exc
    if size > _max_upload_bytes():
        raise ValueError(f"document exceeds {_max_upload_bytes()} byte limit")
    return suffix, size


def is_stale_processing(job: DocIntelIngestJob, *, now: Optional[datetime] = None) -> bool:
    if job.status != STATUS_PROCESSING:
        return False
    ts = job.updated_at or job.created_at
    if ts is None:
        return True
    cutoff = (now or _utcnow()) - timedelta(seconds=_stale_seconds())
    return ts < cutoff


async def _delete_s3_best_effort(s3_key: str) -> None:
    if not s3_key:
        return
    try:
        from services.s3_storage import delete_company_document_from_s3

        await delete_company_document_from_s3(s3_key)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "doc_intel S3 orphan cleanup failed key=%s err=%s",
            s3_key,
            exc,
        )


async def _claim_job(db: AsyncSession, job_id: str) -> Optional[DocIntelIngestJob]:
    """Atomically claim queued or stale-processing jobs and bump attempt.

    Bumping attempt invalidates any prior worker so it cannot commit later.
    """
    cutoff = _utcnow() - timedelta(seconds=_stale_seconds())
    result = await db.execute(
        update(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.id == job_id,
            or_(
                DocIntelIngestJob.status == STATUS_QUEUED,
                and_(
                    DocIntelIngestJob.status == STATUS_PROCESSING,
                    or_(
                        DocIntelIngestJob.updated_at.is_(None),
                        DocIntelIngestJob.updated_at < cutoff,
                    ),
                ),
            ),
        )
        .values(
            status=STATUS_PROCESSING,
            attempt=DocIntelIngestJob.attempt + 1,
            percent=5,
            step="downloading",
            error=None,
            updated_at=_utcnow(),
        )
    )
    if result.rowcount != 1:
        return None
    await db.commit()
    loaded = await db.execute(
        select(DocIntelIngestJob).where(DocIntelIngestJob.id == job_id)
    )
    job = loaded.scalar_one_or_none()
    if job is not None:
        await mirror_job_to_connection(db, job)
    return job


async def _update_job(db: AsyncSession, job: DocIntelIngestJob, **fields: Any) -> None:
    """Unconditional update (enqueue/retry bookkeeping only)."""
    for k, v in fields.items():
        setattr(job, k, v)
    job.updated_at = _utcnow()
    await db.commit()
    await mirror_job_to_connection(db, job)


async def _update_job_if_attempt(
    db: AsyncSession,
    job_id: str,
    attempt: int,
    *,
    mirror: bool = True,
    **fields: Any,
) -> bool:
    """Worker update guarded by attempt ownership. False = superseded; stop writing.

    ``mirror=False`` skips the connection sidecar roll-up. The ingest-status endpoint
    reads the *jobs* rows directly, so the mirror is only needed when the connection's
    own summary can change — stage transitions and terminal states. The parse heartbeat
    ticks every few seconds and would otherwise re-query every job for the connection
    and re-stamp ``Connection.isConnected`` on each tick.
    """
    values = dict(fields)
    values["updated_at"] = _utcnow()
    result = await db.execute(
        update(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.id == job_id,
            DocIntelIngestJob.attempt == attempt,
        )
        .values(**values)
    )
    await db.commit()
    if result.rowcount != 1:
        return False
    if mirror:
        job = await _load_job(db, job_id)
        if job is not None:
            await mirror_job_to_connection(db, job)
    return True


async def _parse_heartbeat(
    owned_update: Any,
    *,
    progress_path: Path,
    interval_s: int = DEFAULT_PROGRESS_HEARTBEAT_SECONDS,
) -> None:
    """Keep a long parse from looking dead.

    Runs while the blocking Docling parse holds a worker thread (``asyncio.to_thread``
    leaves the loop free). Refreshes ``updated_at`` every tick — which is also what
    keeps the stale-processing reaper from reclaiming the job mid-parse — and folds in
    the worker's page counts when it has published them. Stops on its own if the job
    was superseded, so a replaced attempt cannot write over its successor.
    """
    try:
        while True:
            await asyncio.sleep(interval_s)
            data = read_parse_progress(progress_path) or {}
            fields: dict[str, Any] = {"step": "parsing"}
            total_pages = data.get("total_pages")
            if total_pages:
                fields["pages_count"] = int(total_pages)
            completed = data.get("completed_pages")
            if completed is not None:
                fields["completed_pages"] = int(completed)
            percent = parse_percent(data.get("completed_pages"), total_pages)
            if percent is not None:
                fields["percent"] = percent
            # Re-writing an unchanged percent is harmless: SQLAlchemy skips the
            # no-op UPDATE, but values["updated_at"] in _update_job_if_attempt still
            # bumps updated_at, which is the liveness signal.
            #
            # mirror=False: the status endpoint reads the job row, and the sidecar
            # roll-up (which re-queries every job for the connection) is only worth
            # its cost at stage transitions and terminal states.
            if not await owned_update(mirror=False, **fields):
                return
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — progress reporting must never fail the ingest
        logger.debug("parse heartbeat stopped", exc_info=True)


def _resolve_s3_locator(file_locator: str) -> tuple[str, Optional[str]]:
    """Return (s3_key, s3_url_or_none) from a URL or bare key."""
    locator = (file_locator or "").strip()
    if not locator:
        raise ValueError("document file locator is required")
    if locator.startswith(("http://", "https://")):
        from services.s3_storage import extract_s3_key_from_url

        return extract_s3_key_from_url(locator), locator
    return locator.lstrip("/"), None


async def enqueue_ingest_for_connection(
    db: AsyncSession,
    *,
    connection: Connection,
    company_code: str,
    user_id: Optional[int],
    file_locator: str,
    filename: Optional[str] = None,
) -> dict[str, Any]:
    """Create ingest job from an already-uploaded file URL/key and link to connection."""
    from document_intelligence.observability import log_phase, new_request_id

    if not company_code:
        raise ValueError("company_code is required")

    s3_key, s3_url = _resolve_s3_locator(file_locator)
    resolved_name = resolve_document_ingest_filename(
        explicit=filename,
        file_locator=file_locator,
        s3_key=s3_key,
    )
    suffix = Path(resolved_name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        suffix = Path(s3_key).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"document type must be one of: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
        )
    if not Path(resolved_name).suffix:
        resolved_name = f"{resolved_name}{suffix}"

    request_id = new_request_id()
    job_id = str(uuid.uuid4())
    job = DocIntelIngestJob(
        id=job_id,
        company_code=company_code,
        created_by_user_id=user_id,
        connection_id=connection.id,
        filename=resolved_name,
        s3_key=s3_key,
        s3_url=s3_url or file_locator,
        status=STATUS_QUEUED,
        percent=0,
        step="queued",
        timing_json={"request_id": request_id},
    )
    db.add(job)
    await db.flush()
    await sync_connection_sidecar_from_jobs(db, connection.id, company_code)
    sidecar = await get_document_connection_row(db, connection.id)
    connection.isConnected = 0
    apply_document_ingest_overlay(connection, sidecar)
    await db.commit()
    await db.refresh(job)

    log_phase(
        logger,
        "enqueue_connection_start",
        request_id=request_id,
        company=company_code,
        job_id=job_id,
        connection_id=connection.id,
        filename=resolved_name,
    )

    from services.job_dispatcher import dispatch_doc_intel_ingest

    try:
        await dispatch_doc_intel_ingest(job_id, request_id=request_id)
    except Exception as exc:  # noqa: BLE001
        await _update_job(
            db,
            job,
            status=STATUS_FAILED,
            step="dispatch_failed",
            error=f"dispatch failed: {type(exc).__name__}: {exc}"[:4000],
            completed_at=_utcnow(),
        )
        raise

    log_phase(
        logger,
        "enqueue_connection_queued",
        request_id=request_id,
        company=company_code,
        job_id=job_id,
        connection_id=connection.id,
        filename=resolved_name,
    )
    return {
        "job_id": job_id,
        "status": STATUS_QUEUED,
        "filename": resolved_name,
        "request_id": request_id,
        "connection_id": connection.id,
    }


async def get_job_for_connection(
    db: AsyncSession, connection_id: int, company_code: str
) -> Optional[DocIntelIngestJob]:
    result = await db.execute(
        select(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.connection_id == connection_id,
            DocIntelIngestJob.company_code == company_code,
        )
        .order_by(DocIntelIngestJob.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_jobs_for_connection(
    db: AsyncSession, connection_id: int, company_code: str
) -> list[DocIntelIngestJob]:
    """Return all jobs belonging to a document connection, oldest first."""
    result = await db.execute(
        select(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.connection_id == connection_id,
            DocIntelIngestJob.company_code == company_code,
        )
        .order_by(DocIntelIngestJob.created_at.asc())
    )
    return list(result.scalars().all())


async def cleanup_document_connection_artifacts(
    db: AsyncSession,
    *,
    connection: Connection,
    company_code: str,
) -> None:
    """Wipe local index artifacts + best-effort S3 object for a document connection."""
    sidecar = await get_document_connection_row(db, connection.id)
    jobs = await get_jobs_for_connection(db, connection.id, company_code)

    s3_keys: set[str] = set()
    for job in jobs:
        if job.s3_key:
            s3_keys.add(job.s3_key)
        wipe_artifact_dir(company_code, job.id)
    if sidecar is not None and sidecar.file_key:
        s3_keys.add(sidecar.file_key)

    file_locator = (
        (sidecar.file_url if sidecar else None)
        or (sidecar.file_key if sidecar else None)
        or str(getattr(connection, "host", "") or "").strip()
        or str(getattr(connection, "database", "") or "").strip()
    )
    if file_locator:
        try:
            key, _ = _resolve_s3_locator(file_locator)
            if key:
                s3_keys.add(key)
        except ValueError:
            pass

    for key in s3_keys:
        await _delete_s3_best_effort(key)


async def retry_ingest(
    db: AsyncSession,
    *,
    job_id: str,
    company_code: str,
) -> dict[str, Any]:
    """Invalidate prior workers, wipe artifacts, re-queue.

    Only failed or stale-processing jobs. Attempt is bumped *before* wipe so a
    still-running worker cannot commit over the new owner.
    """
    job = await get_job_for_company(db, job_id, company_code)
    if job is None:
        return None  # type: ignore[return-value]

    allowed = job.status == STATUS_FAILED or is_stale_processing(job)
    if not allowed:
        raise RetryNotAllowedError(
            f"retry not allowed for status={job.status} "
            f"(only failed or stale processing)"
        )

    cutoff = _utcnow() - timedelta(seconds=_stale_seconds())
    from document_intelligence.observability import new_request_id

    request_id = new_request_id()
    # Atomic invalidate + re-queue (same ownership rules as claim reclaim).
    result = await db.execute(
        update(DocIntelIngestJob)
        .where(
            DocIntelIngestJob.id == job_id,
            DocIntelIngestJob.company_code == company_code,
            or_(
                DocIntelIngestJob.status == STATUS_FAILED,
                and_(
                    DocIntelIngestJob.status == STATUS_PROCESSING,
                    or_(
                        DocIntelIngestJob.updated_at.is_(None),
                        DocIntelIngestJob.updated_at < cutoff,
                    ),
                ),
            ),
        )
        .values(
            status=STATUS_QUEUED,
            attempt=DocIntelIngestJob.attempt + 1,
            percent=0,
            step="queued",
            error=None,
            chunk_count=None,
            pages_count=None,
            timing_json={"request_id": request_id},
            artifact_dir=None,
            index_dir=None,
            completed_at=None,
            updated_at=_utcnow(),
        )
    )
    if result.rowcount != 1:
        raise RetryNotAllowedError(
            "retry lost ownership race; job is no longer failed/stale"
        )
    await db.commit()

    loaded = await get_job_for_company(db, job_id, company_code)
    if loaded is not None:
        await mirror_job_to_connection(db, loaded)

    # Safe to wipe only after attempt bump (old workers cannot complete).
    wipe_artifact_dir(company_code, job_id)

    from services.job_dispatcher import dispatch_doc_intel_ingest

    try:
        await dispatch_doc_intel_ingest(job_id, request_id=request_id)
    except Exception as exc:  # noqa: BLE001
        loaded = await get_job_for_company(db, job_id, company_code)
        if loaded is not None:
            await _update_job(
                db,
                loaded,
                status=STATUS_FAILED,
                step="dispatch_failed",
                error=f"dispatch failed: {type(exc).__name__}: {exc}"[:4000],
                completed_at=_utcnow(),
            )
        raise

    logger.info(
        "doc_intel retry queued job_id=%s company=%s request_id=%s",
        job_id,
        company_code,
        request_id,
    )
    return {
        "job_id": job_id,
        "status": STATUS_QUEUED,
        "filename": job.filename,
        "request_id": request_id,
    }


def _headings_by_page(parsed: Any) -> dict[int, str]:
    """The nearest heading above each page, keyed by page number.

    Used as retrieval context for a figure: "VGG-16 Architecture Overview"
    is a better handle for a reader asking about that picture than the
    page number alone.
    """
    headings: dict[int, str] = {}
    current = ""
    for block in sorted(
        getattr(parsed, "blocks", None) or [],
        key=lambda b: (
            int(getattr(b, "page_start", 0) or 0),
            int(getattr(b, "line_start", 0) or 0),
        ),
    ):
        page = int(getattr(block, "page_start", 0) or 0)
        if not page:
            continue
        if str(getattr(block, "content_type", "") or "") == "heading":
            current = (getattr(block, "text", "") or "").strip()
        headings.setdefault(page, current)
    return headings


def _extract_document_figures(
    *,
    parsed: Any,
    source_path: Path,
    company_code: str,
    job_id: str,
    work_rel: str,
    filename: str = "",
) -> list[dict[str, Any]]:
    """Detect, crop and describe the figures in a document.

    Writes one PNG per figure plus a `figures.json` manifest under the job's
    artifact directory, and returns the manifest's figure records so the
    chunker can index their descriptions.

    Returns an empty list for a document with no figures, or for a
    non-PDF source (the detector works on PDFs).
    """
    from document_intelligence import figures as figmod

    suffix = Path(source_path or "").suffix.lower()
    if suffix not in (".pdf", ""):
        return []
    if not Path(source_path).is_file():
        return []

    figures_dir = resolve_contained(company_code, job_id, work_rel, "figures")
    result = figmod.extract_figures(
        Path(source_path),
        document_id=job_id,
        out_dir=figures_dir,
        describe=True,
        headings_by_page=_headings_by_page(parsed),
        table_boxes_by_page=figmod.table_boxes_from_parsed(parsed),
    )
    manifest = figmod.figures_manifest(result)
    manifest_path = resolve_contained(company_code, job_id, work_rel, "figures.json")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    records: list[dict[str, Any]] = []
    for figure in result.figures:
        record = figure.to_dict()
        record["image_file"] = (
            figure.image_path.name if figure.image_path is not None else ""
        )
        record["retrieval_text"] = figmod.build_retrieval_text(
            figure.region,
            figure.description,
            filename=filename,
        )
        records.append(record)
    return records


async def run_doc_intel_ingest_job(job_id: str) -> dict[str, Any]:
    """Worker entry: download → isolated Docling parse → chunk → local ChunkIndex."""
    from config.database import db_manager
    from document_intelligence.chunking import chunk_document, write_chunks_json
    from document_intelligence.index import ChunkIndex
    from document_intelligence.isolated_parse import (
        ParseIsolationError,
        parse_document_isolated,
    )
    from document_intelligence.observability import log_event, log_phase
    from services.s3_storage import download_company_document_from_s3

    timing: dict[str, Any] = {}
    t_wall0 = time.perf_counter()
    log_phase(logger, "worker_start", job_id=job_id)

    async with db_manager.SessionLocal() as db:
        result = await db.execute(
            select(DocIntelIngestJob).where(DocIntelIngestJob.id == job_id)
        )
        existing = result.scalar_one_or_none()
        if existing is None:
            log_phase(logger, "worker_missing", job_id=job_id)
            return {"status": "missing", "job_id": job_id}
        if existing.status == STATUS_COMPLETED:
            log_phase(logger, "worker_skip_completed", job_id=job_id)
            return {"status": existing.status, "job_id": job_id, "skipped": True}
        if existing.status == STATUS_FAILED:
            log_phase(logger, "worker_skip_failed", job_id=job_id)
            return {"status": existing.status, "job_id": job_id, "skipped": True}

        queued_at = existing.created_at
        prior_timing = (
            existing.timing_json if isinstance(existing.timing_json, dict) else {}
        )
        request_id = prior_timing.get("request_id")

        job = await _claim_job(db, job_id)
        if job is None:
            log_phase(
                logger,
                "worker_claim_lost",
                request_id=request_id,
                job_id=job_id,
            )
            return {"status": STATUS_PROCESSING, "job_id": job_id, "skipped": True}

        attempt = int(job.attempt or 0)
        work_rel = f"a{attempt}"
        if request_id:
            timing["request_id"] = request_id
        if queued_at is not None:
            timing["queue_wait_seconds"] = round(
                (_utcnow() - queued_at).total_seconds(), 3
            )
        log_phase(
            logger,
            "claim",
            request_id=request_id,
            job_id=job_id,
            company=job.company_code,
            attempt=attempt,
            queue_wait_seconds=timing.get("queue_wait_seconds"),
            filename=job.filename,
        )

        wipe_artifact_dir(job.company_code, job.id)

        async def owned_update(**fields: Any) -> bool:
            ok = await _update_job_if_attempt(db, job.id, attempt, **fields)
            if not ok:
                log_event(
                    logger,
                    "worker_superseded",
                    request_id=request_id,
                    job_id=job_id,
                    company=job.company_code,
                    attempt=attempt,
                )
            return ok

        try:
            art = resolve_contained(job.company_code, job.id, work_rel)
            art.mkdir(parents=True, exist_ok=True)
            suffix = Path(job.filename or "document.pdf").suffix.lower()
            if suffix not in ALLOWED_EXTENSIONS:
                suffix = ".pdf"
            pdf_path = resolve_contained(
                job.company_code, job.id, work_rel, f"source{suffix}"
            )

            t0 = time.perf_counter()
            log_phase(
                logger,
                "download_start",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                s3_key=job.s3_key,
            )
            raw_bytes = await download_company_document_from_s3(job.s3_key)
            pdf_path.write_bytes(raw_bytes)
            timing["download_seconds"] = round(time.perf_counter() - t0, 3)
            log_phase(
                logger,
                "download_done",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                bytes=len(raw_bytes),
                seconds=timing["download_seconds"],
            )

            if not await owned_update(
                percent=20,
                step="parsing",
                artifact_dir=artifact_log_key(job.company_code, job.id, work_rel),
            ):
                return {"status": "superseded", "job_id": job_id, "attempt": attempt}

            t0 = time.perf_counter()
            log_phase(
                logger,
                "parse_start",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                isolation="subprocess",
            )
            progress_path = art / "parse_worker" / "progress.json"
            heartbeat = asyncio.create_task(
                _parse_heartbeat(
                    owned_update,
                    progress_path=progress_path,
                    interval_s=_progress_heartbeat_seconds(),
                )
            )
            try:
                parsed, raw, parse_meta = await asyncio.to_thread(
                    parse_document_isolated,
                    pdf_path,
                    document_id=job.id,
                    work_dir=art / "parse_worker",
                    keep_raw=True,
                    progress_path=progress_path,
                )
            except ParseIsolationError as exc:
                from document_intelligence.observability import normalize_failure_kind

                timing["parse_seconds"] = round(time.perf_counter() - t0, 3)
                for k, v in (exc.meta or {}).items():
                    if v is None or k.endswith("_path"):
                        continue
                    if isinstance(v, str) and len(v) > 1 and v[0] == "/":
                        continue
                    timing[k] = v
                timing["failure_kind"] = normalize_failure_kind(exc.kind) or exc.kind
                log_phase(
                    logger,
                    "parse_fail",
                    request_id=request_id,
                    job_id=job_id,
                    company=job.company_code,
                    attempt=attempt,
                    failure_kind=timing["failure_kind"],
                    seconds=timing["parse_seconds"],
                    error=str(exc)[:300],
                )
                raise RuntimeError(str(exc)) from exc
            finally:
                heartbeat.cancel()
                try:
                    await heartbeat
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 — teardown only
                    pass

            timing["parse_seconds"] = round(time.perf_counter() - t0, 3)
            for k, v in parse_meta.items():
                if v is not None and k not in timing:
                    timing[k] = v
            if getattr(parsed, "parser_version", None):
                timing["parser_version"] = parsed.parser_version
            timing["parser_name"] = getattr(parsed, "parser_name", "docling")
            # Provenance of the extracted text (OCR on/off, table mode). Recorded
            # only when the parser actually reported it — never filled in with a
            # guess, because a later reader must be able to trust it.
            pipeline_settings = getattr(parsed, "pipeline_settings", None)
            if isinstance(pipeline_settings, dict) and pipeline_settings:
                timing["pipeline_settings"] = pipeline_settings
            timing["attempt"] = attempt
            log_phase(
                logger,
                "parse_done",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                pages=parsed.pages_count,
                blocks=len(parsed.blocks or []),
                tables=len(parsed.tables or []),
                table_cells=sum(len(table.cells or []) for table in (parsed.tables or [])),
                source_kind=getattr(parsed, "source_kind", None),
                workbook_sheets=sorted(
                    {
                        table.sheet_name
                        for table in (parsed.tables or [])
                        if getattr(table, "sheet_name", None)
                    }
                ) or None,
                parser_warnings=len(parsed.errors or []),
                seconds=timing["parse_seconds"],
                peak_rss_mb=timing.get("peak_rss_mb"),
            )

            if parsed.errors:
                log_phase(
                    logger,
                    "parse_warnings",
                    request_id=request_id,
                    job_id=job_id,
                    company=job.company_code,
                    attempt=attempt,
                    source_kind=getattr(parsed, "source_kind", None),
                    warning_count=len(parsed.errors),
                    warnings=" | ".join(str(error)[:160] for error in parsed.errors[:8]),
                )

            if parsed.errors and not parsed.blocks:
                raise RuntimeError(
                    "; ".join(parsed.errors) or "parse produced no blocks"
                )

            display_name = (job.filename or "").strip()
            if display_name:
                parsed = parsed.model_copy(update={"filename": display_name})

            parsed_path = resolve_contained(
                job.company_code, job.id, work_rel, "parsed.json"
            )
            parsed_path.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")
            if raw is not None:
                raw_path = resolve_contained(
                    job.company_code, job.id, work_rel, "raw_docling.json"
                )
                raw_path.write_text(
                    json.dumps(raw, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            if not await owned_update(
                percent=55,
                step="chunking",
                pages_count=parsed.pages_count,
            ):
                return {"status": "superseded", "job_id": job_id, "attempt": attempt}

            # --- figures ----------------------------------------------------
            # The text pipeline cannot see a diagram. Docling drops picture
            # bytes and leaves an empty `figure` block; a vector diagram is
            # reduced to path objects no text reader can interpret. So the
            # figures are detected, cropped and described here, and their
            # descriptions are indexed like any other passage -- which is
            # what lets "show me the architecture diagram" find something.
            #
            # This is best-effort: a document with no figures, or a vision
            # model that is unavailable, must not fail the ingest.
            figure_records: list[dict[str, Any]] = []
            try:
                figure_records = await asyncio.to_thread(
                    _extract_document_figures,
                    parsed=parsed,
                    source_path=pdf_path,
                    company_code=job.company_code,
                    job_id=job.id,
                    work_rel=work_rel,
                    filename=job.filename or "",
                )
            except Exception as exc:  # noqa: BLE001 - figures are optional
                timing["figure_error"] = str(exc)[:200]
                logger.warning("doc_intel figure extraction failed job_id=%s: %s", job_id, exc)
            timing["figure_count"] = len(figure_records)
            log_phase(
                logger,
                "figures_done",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                figures=len(figure_records),
                described=sum(1 for f in figure_records if f.get("description")),
            )

            t0 = time.perf_counter()
            log_phase(
                logger,
                "chunk_start",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
            )
            pack = chunk_document(parsed, max_chars=4000, figures=figure_records)
            chunks_path = resolve_contained(
                job.company_code, job.id, work_rel, "chunks.json"
            )
            write_chunks_json(pack, chunks_path)
            # Compact bbox sidecar for exact passage highlighting. Read from the
            # index dir by the answer path, where parsed.json (tens of MB) would
            # be far too slow to load per turn.
            try:
                from document_intelligence.geometry import build_geometry_sidecar

                sidecar = resolve_contained(
                    job.company_code, job.id, work_rel, "index", "geometry.json"
                )
                build_geometry_sidecar(parsed, sidecar)
            except Exception as exc:  # noqa: BLE001 - highlighting is best-effort
                timing["geometry_error"] = str(exc)[:200]
                logger.warning(
                    "doc_intel geometry sidecar failed job_id=%s: %s", job_id, exc
                )
            timing["chunk_seconds"] = round(time.perf_counter() - t0, 3)
            log_phase(
                logger,
                "chunk_done",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                chunks=pack.chunk_count,
                seconds=timing["chunk_seconds"],
            )

            if not await owned_update(
                percent=75,
                step="indexing",
                chunk_count=pack.chunk_count,
            ):
                return {"status": "superseded", "job_id": job_id, "attempt": attempt}

            t0 = time.perf_counter()
            log_phase(
                logger,
                "index_start",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
            )
            index_dir = resolve_contained(
                job.company_code, job.id, work_rel, "index"
            )
            index = ChunkIndex.build(pack, with_dense=False)
            index.save(index_dir)
            timing["index_seconds"] = round(time.perf_counter() - t0, 3)
            timing["wall_seconds"] = round(time.perf_counter() - t_wall0, 3)
            timing["total_seconds"] = timing["wall_seconds"]
            log_phase(
                logger,
                "index_done",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                seconds=timing["index_seconds"],
                artifact_key=artifact_log_key(
                    job.company_code, job.id, f"{work_rel}/index"
                ),
            )

            from document_intelligence.enrichment import ENRICH_QUEUED, ENRICH_SKIPPED, deterministic_profile
            from proactive_engine.config import get_engine_settings

            engine_settings = get_engine_settings()
            profile = deterministic_profile(
                pack,
                pages_count=parsed.pages_count,
                max_chunks=engine_settings.doc_enrichment_max_chunks,
            )
            if not await owned_update(
                status=STATUS_COMPLETED,
                percent=100,
                step="completed",
                index_dir=artifact_log_key(
                    job.company_code, job.id, f"{work_rel}/index"
                ),
                chunk_count=pack.chunk_count,
                pages_count=parsed.pages_count,
                timing_json=timing,
                completed_at=_utcnow(),
                error=None,
                semantic_profile_json=profile,
                enrich_status=ENRICH_QUEUED if engine_settings.doc_enrichment_enabled else ENRICH_SKIPPED,
            ):
                return {"status": "superseded", "job_id": job_id, "attempt": attempt}
            if engine_settings.doc_enrichment_enabled:
                try:
                    from services.job_dispatcher import dispatch_doc_intel_enrich

                    await dispatch_doc_intel_enrich(job_id)
                except Exception as exc:  # noqa: BLE001
                    log_event(logger, "enrich_dispatch_failed", job_id=job_id, err=str(exc)[:300])

            log_phase(
                logger,
                "ingest_completed",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                artifact_key=artifact_log_key(
                    job.company_code, job.id, f"{work_rel}/index"
                ),
                chunks=pack.chunk_count,
                wall_seconds=timing.get("wall_seconds"),
                parse_seconds=timing.get("parse_seconds"),
                queue_wait_seconds=timing.get("queue_wait_seconds"),
                download_seconds=timing.get("download_seconds"),
                chunk_seconds=timing.get("chunk_seconds"),
                index_seconds=timing.get("index_seconds"),
            )
            return {
                "status": STATUS_COMPLETED,
                "job_id": job_id,
                "chunk_count": pack.chunk_count,
                "attempt": attempt,
                "request_id": request_id,
            }
        except Exception as exc:  # noqa: BLE001
            timing["wall_seconds"] = round(time.perf_counter() - t_wall0, 3)
            timing["total_seconds"] = timing["wall_seconds"]
            err = f"{type(exc).__name__}: {exc}"
            log_phase(
                logger,
                "ingest_failed",
                request_id=request_id,
                job_id=job_id,
                company=job.company_code,
                attempt=attempt,
                artifact_key=artifact_log_key(job.company_code, job.id, work_rel),
                err=err[:500],
                failure_kind=timing.get("failure_kind"),
                wall_seconds=timing.get("wall_seconds"),
            )
            if not await owned_update(
                status=STATUS_FAILED,
                step="failed",
                error=err[:4000],
                timing_json=timing,
                completed_at=_utcnow(),
            ):
                return {"status": "superseded", "job_id": job_id, "attempt": attempt}
            return {
                "status": STATUS_FAILED,
                "job_id": job_id,
                "error": err,
                "request_id": request_id,
            }


async def enqueue_ingest(
    db: AsyncSession,
    *,
    company_code: str,
    user_id: Optional[int],
    upload: UploadFile,
) -> dict[str, Any]:
    """Upload to S3, persist queued job, dispatch worker. Cleans S3 if DB commit fails."""
    from document_intelligence.observability import log_phase, new_request_id
    from services.s3_storage import upload_company_document_to_s3_with_key

    if not company_code:
        raise ValueError("company_code is required")
    filename = upload.filename or "document.pdf"
    _validate_upload(upload)

    max_active = _max_active_jobs_per_company()
    if max_active > 0:
        active = await count_active_jobs(db, company_code)
        if active >= max_active:
            raise ValueError(
                f"too many active ingest jobs ({active}); limit is {max_active}"
            )

    request_id = new_request_id()
    log_phase(
        logger,
        "enqueue_start",
        request_id=request_id,
        company=company_code,
        filename=filename,
    )

    url, key = await upload_company_document_to_s3_with_key(
        company_code, "doc_intel", upload
    )
    log_phase(
        logger,
        "enqueue_s3_done",
        request_id=request_id,
        company=company_code,
        s3_key=key,
    )

    job_id = str(uuid.uuid4())
    job = DocIntelIngestJob(
        id=job_id,
        company_code=company_code,
        created_by_user_id=user_id,
        filename=filename,
        s3_key=key,
        s3_url=url,
        status=STATUS_QUEUED,
        percent=0,
        step="queued",
        timing_json={"request_id": request_id},
    )
    try:
        db.add(job)
        await db.commit()
        await db.refresh(job)
    except Exception:
        await _delete_s3_best_effort(key)
        log_phase(
            logger,
            "enqueue_db_fail",
            request_id=request_id,
            company=company_code,
            job_id=job_id,
        )
        raise

    from services.job_dispatcher import dispatch_doc_intel_ingest

    try:
        await dispatch_doc_intel_ingest(job_id, request_id=request_id)
    except Exception as exc:  # noqa: BLE001
        # Row exists — keep S3 for retry; mark failed so status is truthful.
        await _update_job(
            db,
            job,
            status=STATUS_FAILED,
            step="dispatch_failed",
            error=f"dispatch failed: {type(exc).__name__}: {exc}"[:4000],
            completed_at=_utcnow(),
        )
        log_phase(
            logger,
            "enqueue_dispatch_fail",
            request_id=request_id,
            company=company_code,
            job_id=job_id,
            error=f"{type(exc).__name__}: {exc}"[:300],
        )
        raise

    log_phase(
        logger,
        "enqueue_queued",
        request_id=request_id,
        company=company_code,
        job_id=job_id,
        filename=filename,
    )
    return {
        "job_id": job_id,
        "status": STATUS_QUEUED,
        "filename": filename,
        "request_id": request_id,
    }


async def get_job_for_company(
    db: AsyncSession, job_id: str, company_code: str
) -> Optional[DocIntelIngestJob]:
    result = await db.execute(
        select(DocIntelIngestJob).where(
            DocIntelIngestJob.id == job_id,
            DocIntelIngestJob.company_code == company_code,
        )
    )
    return result.scalar_one_or_none()


async def list_jobs_for_company(
    db: AsyncSession, company_code: str, *, limit: int = 50
) -> list[DocIntelIngestJob]:
    result = await db.execute(
        select(DocIntelIngestJob)
        .where(DocIntelIngestJob.company_code == company_code)
        .order_by(DocIntelIngestJob.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_jobs_for_company(
    db: AsyncSession,
    job_ids: list[str],
    company_code: str,
) -> list[DocIntelIngestJob]:
    """Load jobs in request order. Raises ValueError if any id is missing."""
    if not job_ids:
        return []
    result = await db.execute(
        select(DocIntelIngestJob).where(
            DocIntelIngestJob.company_code == company_code,
            DocIntelIngestJob.id.in_(job_ids),
        )
    )
    by_id = {row.id: row for row in result.scalars()}
    missing = [jid for jid in job_ids if jid not in by_id]
    if missing:
        raise ValueError(f"ingest jobs not found: {', '.join(missing)}")
    return [by_id[jid] for jid in job_ids]
