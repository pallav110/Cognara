"""Lifecycle retention helpers (unit, no live S3)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from document_intelligence import lifecycle as life


@pytest.mark.asyncio
async def test_expire_old_jobs_wipes_artifacts(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    company, job_id = "acme", "old-job"
    root = tmp_path / company / job_id / "a1"
    root.mkdir(parents=True)
    (root / "x.txt").write_text("x", encoding="utf-8")

    job = MagicMock()
    job.company_code = company
    job.id = job_id
    job.status = "completed"
    job.updated_at = datetime.utcnow() - timedelta(days=30)

    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [job]
    db.execute = AsyncMock(return_value=result)

    out = await life.expire_old_jobs(db, older_than_days=7)
    assert out["wiped"] == 1
    assert not (tmp_path / company / job_id).exists()


@pytest.mark.asyncio
async def test_apply_retention_tiers_source_and_parsed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DOC_INTEL_RETENTION_SOURCE_DAYS", "7")
    monkeypatch.setenv("DOC_INTEL_RETENTION_PARSED_DAYS", "30")
    monkeypatch.setenv("DOC_INTEL_RETENTION_FAILED_DAYS", "7")

    company, job_id = "acme", "old-complete"
    attempt = tmp_path / company / job_id / "a1"
    attempt.mkdir(parents=True)
    (attempt / "source.pdf").write_bytes(b"%PDF")
    (attempt / "parsed.json").write_text("{}", encoding="utf-8")
    (attempt / "index").mkdir()
    (attempt / "index" / "chunks.json").write_text("[]", encoding="utf-8")

    job = MagicMock()
    job.company_code = company
    job.id = job_id
    job.status = "completed"
    job.updated_at = datetime.utcnow() - timedelta(days=40)
    job.created_at = job.updated_at

    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [job]
    db.execute = AsyncMock(return_value=result)

    out = await life.apply_retention_tiers(db)
    assert out["source_purged"] >= 1
    assert out["parsed_purged"] >= 1
    assert not (attempt / "source.pdf").exists()
    assert not (attempt / "parsed.json").exists()
    assert (attempt / "index" / "chunks.json").exists()  # index kept


@pytest.mark.asyncio
async def test_apply_retention_tiers_failed_full_wipe(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DOC_INTEL_RETENTION_FAILED_DAYS", "7")

    company, job_id = "acme", "old-fail"
    attempt = tmp_path / company / job_id / "a1"
    attempt.mkdir(parents=True)
    (attempt / "source.pdf").write_bytes(b"%PDF")

    job = MagicMock()
    job.company_code = company
    job.id = job_id
    job.status = "failed"
    job.updated_at = datetime.utcnow() - timedelta(days=10)
    job.created_at = job.updated_at

    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [job]
    db.execute = AsyncMock(return_value=result)

    out = await life.apply_retention_tiers(db)
    assert out["failed_wiped"] == 1
    assert not (tmp_path / company / job_id).exists()


@pytest.mark.asyncio
async def test_mark_stale_processing_failed():
    job = MagicMock()
    job.status = "processing"
    job.error = None
    job.company_code = "acme"
    job.id = "stale-1"

    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [job]
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()

    out = await life.mark_stale_processing_failed(db, stale_seconds=60)
    assert out["marked_failed"] == 1
    assert job.status == "failed"
    assert job.step == "stale_expired"
    db.commit.assert_awaited()
