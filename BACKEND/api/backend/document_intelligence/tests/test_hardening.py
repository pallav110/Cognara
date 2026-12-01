"""Hardening: path containment, wipe, orphan cleanup, stale reclaim, retry."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from document_intelligence import ingest as ingest_mod
from document_intelligence import router as router_mod


_USER = SimpleNamespace(id=7, company_id="acme_co")


def test_artifact_log_key_has_no_absolute_path():
    key = ingest_mod.artifact_log_key("acme", "job-1", "index")
    assert key == "acme/job-1/index"
    assert not key.startswith("/")


def test_resolve_contained_allows_job_paths(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    p = ingest_mod.resolve_contained("acme", "job-1", "index", "chunks.json")
    assert p == (tmp_path / "acme" / "job-1" / "index" / "chunks.json").resolve()


def test_resolve_contained_blocks_escape(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    with pytest.raises(ingest_mod.ArtifactPathError):
        ingest_mod.resolve_contained("acme", "job-1", "..", "..", "etc", "passwd")


def test_wipe_artifact_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    root = tmp_path / "acme" / "job-1"
    (root / "index").mkdir(parents=True)
    (root / "index" / "chunks.json").write_text("{}", encoding="utf-8")
    assert ingest_mod.wipe_artifact_dir("acme", "job-1") is True
    assert not root.exists()
    assert ingest_mod.wipe_artifact_dir("acme", "job-1") is False


def test_is_stale_processing(monkeypatch):
    monkeypatch.setenv("DOC_INTEL_STALE_PROCESSING_SECONDS", "60")
    now = datetime(2026, 1, 1, 12, 0, 0)
    fresh = SimpleNamespace(
        status="processing",
        updated_at=now - timedelta(seconds=10),
        created_at=now,
    )
    stale = SimpleNamespace(
        status="processing",
        updated_at=now - timedelta(seconds=120),
        created_at=now,
    )
    failed = SimpleNamespace(
        status="failed",
        updated_at=now - timedelta(seconds=9999),
        created_at=now,
    )
    null_updated = SimpleNamespace(
        status="processing",
        updated_at=None,
        created_at=None,
    )
    assert ingest_mod.is_stale_processing(fresh, now=now) is False
    assert ingest_mod.is_stale_processing(stale, now=now) is True
    assert ingest_mod.is_stale_processing(failed, now=now) is False
    assert ingest_mod.is_stale_processing(null_updated, now=now) is True

@pytest.mark.asyncio
async def test_enqueue_deletes_s3_when_db_commit_fails():
    upload = MagicMock()
    upload.filename = "paper.pdf"
    upload.file = MagicMock()
    upload.file.seek = MagicMock()
    upload.file.tell = MagicMock(return_value=10)

    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock(side_effect=RuntimeError("db down"))
    db.refresh = AsyncMock()

    with patch(
        "services.s3_storage.upload_company_document_to_s3_with_key",
        new=AsyncMock(return_value=("https://x", "s3/key")),
    ), patch.object(
        ingest_mod, "_delete_s3_best_effort", new=AsyncMock()
    ) as mock_del, patch.object(
        ingest_mod, "_validate_upload", return_value=(".pdf", 10)
    ), patch.object(
        ingest_mod, "count_active_jobs", new=AsyncMock(return_value=0)
    ):
        with pytest.raises(RuntimeError, match="db down"):
            await ingest_mod.enqueue_ingest(
                db, company_code="acme", user_id=1, upload=upload
            )
    mock_del.assert_awaited_once_with("s3/key")


@pytest.mark.asyncio
async def test_retry_wipes_and_requeues_failed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    job = MagicMock()
    job.id = "job-r"
    job.company_code = "acme"
    job.filename = "a.pdf"
    job.status = "failed"
    job.updated_at = datetime.utcnow()
    job.attempt = 1

    art = tmp_path / "acme" / "job-r"
    art.mkdir(parents=True)
    (art / "partial.txt").write_text("x", encoding="utf-8")

    db = AsyncMock()
    claim_ok = MagicMock()
    claim_ok.rowcount = 1
    db.execute = AsyncMock(return_value=claim_ok)
    db.commit = AsyncMock()

    with patch.object(
        ingest_mod, "get_job_for_company", new=AsyncMock(return_value=job)
    ), patch(
        "services.job_dispatcher.dispatch_doc_intel_ingest",
        new=AsyncMock(),
    ) as mock_dispatch:
        out = await ingest_mod.retry_ingest(
            db, job_id="job-r", company_code="acme"
        )

    assert out["status"] == "queued"
    assert not art.exists()
    mock_dispatch.assert_awaited_once()
    assert mock_dispatch.await_args.args[0] == "job-r"
    assert mock_dispatch.await_args.kwargs.get("request_id")
    db.execute.assert_awaited()
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_retry_dispatch_failure_marks_failed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    job = MagicMock()
    job.id = "job-d"
    job.company_code = "acme"
    job.filename = "a.pdf"
    job.status = "failed"
    job.updated_at = datetime.utcnow()
    job.attempt = 2

    db = AsyncMock()
    claim_ok = MagicMock()
    claim_ok.rowcount = 1
    db.execute = AsyncMock(return_value=claim_ok)
    db.commit = AsyncMock()

    with patch.object(
        ingest_mod, "get_job_for_company", new=AsyncMock(return_value=job)
    ), patch.object(
        ingest_mod, "_update_job", new=AsyncMock()
    ) as mock_upd, patch(
        "services.job_dispatcher.dispatch_doc_intel_ingest",
        new=AsyncMock(side_effect=RuntimeError("broker down")),
    ):
        with pytest.raises(RuntimeError, match="broker down"):
            await ingest_mod.retry_ingest(
                db, job_id="job-d", company_code="acme"
            )

    assert mock_upd.await_args.kwargs["status"] == "failed"
    assert mock_upd.await_args.kwargs["step"] == "dispatch_failed"


@pytest.mark.asyncio
async def test_update_job_if_attempt_requires_matching_attempt():
    db = AsyncMock()
    miss = MagicMock()
    miss.rowcount = 0
    db.execute = AsyncMock(return_value=miss)
    db.commit = AsyncMock()

    ok = await ingest_mod._update_job_if_attempt(
        db, "job-x", 1, status="completed", percent=100
    )
    assert ok is False
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_superseded_worker_aborts_before_complete(tmp_path: Path, monkeypatch):
    """Stale worker must not commit completed after attempt bump (retry race)."""
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    job = MagicMock()
    job.id = "job-race"
    job.company_code = "acme"
    job.filename = "paper.pdf"
    job.s3_key = "k"
    job.status = "queued"
    job.attempt = 1
    job.connection_id = None

    session = AsyncMock()
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = job
    claim_result = MagicMock()
    claim_result.rowcount = 1
    session.execute = AsyncMock(
        side_effect=[exec_result, claim_result, exec_result]
    )
    session.commit = AsyncMock()
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = session
    session_cm.__aexit__.return_value = None

    with patch("config.database.db_manager") as db_manager, patch(
        "services.s3_storage.download_company_document_from_s3",
        new=AsyncMock(return_value=b"%PDF"),
    ), patch(
        "document_intelligence.ingest._update_job_if_attempt",
        new=AsyncMock(return_value=False),
    ) as mock_upd:
        db_manager.SessionLocal.return_value = session_cm
        out = await ingest_mod.run_doc_intel_ingest_job("job-race")

    assert out["status"] == "superseded"
    assert out["attempt"] == 1
    assert not any(
        c.kwargs.get("status") == "completed" for c in mock_upd.await_args_list
    )


def test_claim_and_retry_sql_reclaim_null_updated_at():
    """Claim/retry WHERE must treat NULL updated_at as reclaimable (parity with is_stale)."""
    import inspect

    assert "updated_at.is_(None)" in inspect.getsource(ingest_mod._claim_job)
    assert "updated_at.is_(None)" in inspect.getsource(ingest_mod.retry_ingest)

@pytest.mark.asyncio
async def test_retry_rejects_completed():
    job = MagicMock()
    job.id = "job-c"
    job.company_code = "acme"
    job.status = "completed"
    job.updated_at = datetime.utcnow()
    with patch.object(
        ingest_mod, "get_job_for_company", new=AsyncMock(return_value=job)
    ):
        with pytest.raises(ingest_mod.RetryNotAllowedError):
            await ingest_mod.retry_ingest(
                AsyncMock(), job_id="job-c", company_code="acme"
            )


@pytest.mark.asyncio
async def test_retry_endpoint_409_when_not_allowed():
    with patch.object(
        router_mod.ingest_service,
        "retry_ingest",
        new=AsyncMock(side_effect=ingest_mod.RetryNotAllowedError("nope")),
    ):
        with pytest.raises(Exception) as exc:
            await router_mod.retry_ingest_job(
                job_id="job-1", current_user=_USER, db=AsyncMock()
            )
    assert getattr(exc.value, "status_code", None) == 409
