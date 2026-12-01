"""Phase-3 Turn 1 ingest API + worker tests (no Docling / S3 required)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from document_intelligence import ingest as ingest_mod
from document_intelligence import router as router_mod
from document_intelligence.models import DocumentBlock, ParsedDocument


_USER = SimpleNamespace(id=7, company_id="acme_co")
_OTHER = SimpleNamespace(id=8, company_id="other_co")


def _to_thread_returning(parsed):
    """A stand-in for `asyncio.to_thread` that only answers the parse call.

    The ingest job runs the Docling parse AND the figure extraction in a
    worker thread. A single mock that returned the parse tuple for *every*
    call handed that tuple to the figure extractor, which then failed and
    took the whole ingest down with it.

    So the stand-in dispatches on the function it is given: the parse gets
    the parsed document, the figure extraction gets no figures (there is no
    real PDF in this test).
    """

    async def _to_thread(fn, *args, **kwargs):
        if getattr(fn, "__name__", "") == "_extract_document_figures":
            return []
        return parsed, {"raw": True}, {"parse_isolation": False}

    return _to_thread


def test_filename_from_doc_intel_s3_key():
    key = "companies/DOCS22/docs/doc_intel_bert_pretraining_1790161312028461767.pdf"
    assert ingest_mod.filename_from_doc_intel_s3_key(key) == "bert_pretraining.pdf"


def test_resolve_document_ingest_filename_prefers_explicit_upload_name():
    resolved = ingest_mod.resolve_document_ingest_filename(
        explicit="bert.pdf",
        file_locator="https://bucket.s3.amazonaws.com/companies/x/docs/doc_intel_bert_pretraining_1.pdf",
    )
    assert resolved == "bert.pdf"


def test_resolve_document_ingest_filename_uses_s3_key_not_connection_name():
    resolved = ingest_mod.resolve_document_ingest_filename(
        explicit="pranay1",
        file_locator="https://bucket.s3.amazonaws.com/companies/DOCS22/docs/doc_intel_bert_pretraining_1790161312028461767.pdf",
    )
    assert resolved == "bert_pretraining.pdf"


def test_upload_validation_rejects_unsupported_type():
    upload = MagicMock()
    upload.filename = "payload.exe"
    with pytest.raises(ValueError, match="document type"):
        ingest_mod._validate_upload(upload)


def test_upload_validation_rejects_oversize(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_MAX_UPLOAD_BYTES", "3")
    upload = MagicMock()
    upload.filename = "paper.pdf"
    upload.file = (tmp_path / "paper.pdf").open("w+b")
    upload.file.write(b"1234")
    upload.file.flush()
    with pytest.raises(ValueError, match="exceeds"):
        ingest_mod._validate_upload(upload)
    upload.file.close()


@pytest.mark.asyncio
async def test_enqueue_returns_queued_job_id():
    upload = MagicMock()
    upload.filename = "paper.pdf"

    with patch.object(
        router_mod.ingest_service,
        "enqueue_ingest",
        new=AsyncMock(
            return_value={
                "job_id": "job-1",
                "status": "queued",
                "filename": "paper.pdf",
            }
        ),
    ) as mock_enq:
        resp = await router_mod.enqueue_document_ingest(
            file=upload, current_user=_USER, db=AsyncMock()
        )

    assert resp.job_id == "job-1"
    assert resp.status == "queued"
    mock_enq.assert_called_once()
    kwargs = mock_enq.call_args.kwargs
    assert kwargs["company_code"] == "acme_co"
    assert kwargs["user_id"] == 7


@pytest.mark.asyncio
async def test_status_404_when_other_company():
    with patch.object(
        router_mod.ingest_service,
        "get_job_for_company",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(Exception) as exc:
            await router_mod.get_ingest_status(
                job_id="job-1", current_user=_OTHER, db=AsyncMock()
            )
    assert getattr(exc.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_status_returns_job_for_owner_company():
    job = SimpleNamespace(
        id="job-1",
        company_code="acme_co",
        filename="paper.pdf",
        status="completed",
        percent=100,
        step="completed",
        error=None,
        chunk_count=12,
        pages_count=15,
        completed_pages=15,
        timing_json={"parse_seconds": 1.2},
        created_at=None,
        completed_at=None,
    )
    with patch.object(
        router_mod.ingest_service,
        "get_job_for_company",
        new=AsyncMock(return_value=job),
    ):
        resp = await router_mod.get_ingest_status(
            job_id="job-1", current_user=_USER, db=AsyncMock()
        )
    assert resp.status == "completed"
    assert resp.chunk_count == 12
    assert resp.company_code == "acme_co"


@pytest.mark.asyncio
async def test_run_ingest_job_builds_index(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))

    parsed = ParsedDocument(
        document_id="job-xyz",
        filename="paper.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="We use transformers for encoding.",
                page_start=1,
                line_start=1,
                line_end=1,
            )
        ],
    )

    job = MagicMock()
    job.id = "job-xyz"
    job.company_code = "acme_co"
    job.filename = "paper.pdf"
    job.s3_key = "companies/acme_co/docs/doc_intel_paper.pdf"
    job.status = "queued"
    job.attempt = 1
    job.connection_id = None

    session = AsyncMock()
    # select → scalar_one_or_none returns job
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = job
    session.execute = AsyncMock(return_value=exec_result)
    claim_result = MagicMock()
    claim_result.rowcount = 1
    session.execute.side_effect = [exec_result, claim_result, exec_result]
    session.commit = AsyncMock()

    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = session
    session_cm.__aexit__.return_value = None

    with patch("config.database.db_manager") as db_manager, patch(
        "services.s3_storage.download_company_document_from_s3",
        new=AsyncMock(return_value=b"%PDF-fake"),
    ), patch(
        "document_intelligence.ingest.asyncio.to_thread",
        new=AsyncMock(side_effect=_to_thread_returning(parsed)),
    ), patch(
        "document_intelligence.ingest._update_job_if_attempt",
        new=AsyncMock(return_value=True),
    ) as mock_update:
        db_manager.SessionLocal.return_value = session_cm
        out = await ingest_mod.run_doc_intel_ingest_job("job-xyz")

    assert out["status"] == "completed"
    assert out["chunk_count"] >= 1
    assert out["attempt"] == 1
    index_dir = tmp_path / "acme_co" / "job-xyz" / "a1" / "index"
    assert (index_dir / "chunks.json").exists()
    # Final update should mark completed under attempt ownership
    final_calls = [
        c.kwargs
        for c in mock_update.await_args_list
        if c.kwargs.get("status") == "completed"
    ]
    assert final_calls
    # DB stores relative log key, not host path
    assert final_calls[0]["index_dir"] == "acme_co/job-xyz/a1/index"
    # Ownership: (db, job_id, attempt, **fields)
    last = mock_update.await_args_list[-1]
    assert last.args[1] == "job-xyz"
    assert last.args[2] == 1

@pytest.mark.asyncio
async def test_run_ingest_job_marks_failed_on_parse_error(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    empty = ParsedDocument(
        document_id="job-bad",
        filename="bad.pdf",
        parser_name="docling",
        pages_count=0,
        blocks=[],
        errors=["boom"],
    )
    job = MagicMock()
    job.id = "job-bad"
    job.company_code = "acme_co"
    job.filename = "bad.pdf"
    job.s3_key = "k"
    job.status = "queued"
    job.attempt = 1
    job.connection_id = None

    session = AsyncMock()
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = job
    session.execute = AsyncMock(return_value=exec_result)
    claim_result = MagicMock()
    claim_result.rowcount = 1
    session.execute.side_effect = [exec_result, claim_result, exec_result]
    session.commit = AsyncMock()
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = session
    session_cm.__aexit__.return_value = None

    with patch("config.database.db_manager") as db_manager, patch(
        "services.s3_storage.download_company_document_from_s3",
        new=AsyncMock(return_value=b"x"),
    ), patch(
        "document_intelligence.ingest.asyncio.to_thread",
        new=AsyncMock(side_effect=_to_thread_returning(empty)),
    ), patch(
        "document_intelligence.ingest._update_job_if_attempt",
        new=AsyncMock(return_value=True),
    ) as mock_update:
        db_manager.SessionLocal.return_value = session_cm
        out = await ingest_mod.run_doc_intel_ingest_job("job-bad")

    assert out["status"] == "failed"
    failed = [
        c.kwargs
        for c in mock_update.await_args_list
        if c.kwargs.get("status") == "failed"
    ]
    assert failed


@pytest.mark.asyncio
async def test_enqueue_rejects_when_active_job_quota_exceeded(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_MAX_ACTIVE_JOBS_PER_COMPANY", "2")
    upload = MagicMock()
    upload.filename = "paper.pdf"
    upload.file = MagicMock()
    upload.file.seek = MagicMock()
    upload.file.tell = MagicMock(return_value=10)

    db = AsyncMock()
    with patch.object(
        ingest_mod,
        "count_active_jobs",
        new=AsyncMock(return_value=2),
    ):
        with pytest.raises(ValueError, match="too many active ingest jobs"):
            await ingest_mod.enqueue_ingest(
                db,
                company_code="acme_co",
                user_id=7,
                upload=upload,
            )


def _job(filename: str, status: str, percent: int = 0, **kwargs):
    return SimpleNamespace(
        id=kwargs.get("id", f"job-{filename}"),
        filename=filename,
        status=status,
        percent=percent,
        step=kwargs.get("step", status),
        chunk_count=kwargs.get("chunk_count"),
        pages_count=kwargs.get("pages_count"),
        completed_pages=kwargs.get("completed_pages"),
        error=kwargs.get("error"),
        timing_json=kwargs.get("timing_json"),
        created_at=kwargs.get("created_at"),
        completed_at=kwargs.get("completed_at"),
        company_code="acme_co",
        connection_id=42,
        s3_key=kwargs.get("s3_key"),
        s3_url=kwargs.get("s3_url"),
    )


def test_aggregate_jobs_ingest_status_all_completed():
    jobs = [
        _job("a.pdf", "completed", percent=100, chunk_count=10),
        _job("b.pdf", "completed", percent=100, chunk_count=20),
    ]
    agg = ingest_mod.aggregate_jobs_ingest_status(jobs, connection_name="pack")
    assert agg["status"] == "completed"
    assert agg["percent"] == 100
    assert agg["chunk_count"] == 30
    assert agg["filename"] == "2 documents"


def test_aggregate_jobs_ingest_status_processing_wins():
    jobs = [
        _job("a.pdf", "completed", percent=100),
        _job("b.pdf", "processing", percent=40, step="chunking"),
    ]
    agg = ingest_mod.aggregate_jobs_ingest_status(jobs)
    assert agg["status"] == "processing"
    assert agg["percent"] == 70
    assert agg["step"] == "chunking"


def test_connection_ingest_status_dict_includes_per_file_entries():
    conn = SimpleNamespace(id=99, connection_name="Research pack")
    jobs = [
        _job("a.pdf", "completed", percent=100),
        _job("b.pdf", "queued", percent=0),
    ]
    payload = ingest_mod.connection_ingest_status_dict(conn, jobs=jobs)
    assert payload["connection_id"] == 99
    assert payload["status"] == "queued"
    assert len(payload["files"]) == 2
    assert payload["files"][0]["filename"] == "a.pdf"
    assert payload["files"][1]["status"] == "queued"
def test_local_source_path_points_at_the_ingested_copy(tmp_path, monkeypatch):
    """The ingest writes the document next to its artifacts; the API reads it there."""
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))

    attempt_dir = tmp_path / "ACME" / "job-1" / "a0"
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "source.pdf").write_bytes(b"%PDF-1.7 fake")

    found = ingest_mod.local_source_path("ACME", "job-1", 0, filename="paper.pdf")
    assert found is not None
    assert found.read_bytes() == b"%PDF-1.7 fake"


def test_local_source_path_is_none_when_no_copy_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    assert ingest_mod.local_source_path("ACME", "job-1", 0, filename="paper.pdf") is None


def test_local_source_path_is_none_for_an_empty_file(tmp_path, monkeypatch):
    """An empty local copy is worse than none: the caller must fall back to S3."""
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    attempt_dir = tmp_path / "ACME" / "job-1" / "a0"
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "source.pdf").write_bytes(b"")

    assert ingest_mod.local_source_path("ACME", "job-1", 0, filename="paper.pdf") is None


def test_local_source_path_uses_the_attempt_directory(tmp_path, monkeypatch):
    """A re-upload keeps a new attempt; the copy must come from that attempt."""
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))

    for attempt in (0, 1):
        attempt_dir = tmp_path / "ACME" / "job-1" / f"a{attempt}"
        attempt_dir.mkdir(parents=True)
        (attempt_dir / "source.pdf").write_bytes(f"attempt {attempt}".encode())

    assert ingest_mod.local_source_path("ACME", "job-1", 0, filename="paper.pdf").read_bytes() == b"attempt 0"
    assert ingest_mod.local_source_path("ACME", "job-1", 1, filename="paper.pdf").read_bytes() == b"attempt 1"


def test_local_source_path_refuses_to_escape_the_artifact_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    # A job id that tries to climb out of the artifact root must not resolve.
    assert ingest_mod.local_source_path("ACME", "../../etc", 0, filename="passwd") is None
