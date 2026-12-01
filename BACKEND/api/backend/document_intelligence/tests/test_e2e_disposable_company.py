"""Disposable-company E2E against the configured DB.

Flow: upload → async completion → retrieve → answer/citations →
cross-company 404 → incomplete-job 409 → failed/stale retry.

Uses a throwaway company_code; cleans up DB rows + local artifacts.
Mocks S3 and Docling parse (Docling may be absent); real claim/attempt/
index/query path is exercised end-to-end.
"""
from __future__ import annotations

import io
import os
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, update

from config.database import db_manager
from document_intelligence import ingest as ingest_mod
from document_intelligence import query_service
from document_intelligence import router as router_mod
from document_intelligence.models import DocumentBlock, ParsedDocument
from models import DocIntelIngestJob


pytestmark = pytest.mark.skipif(
    os.environ.get("DOC_INTEL_RUN_DB_E2E") != "1",
    reason="requires the configured document-intelligence MySQL database",
)


def _parsed(doc_id: str, filename: str = "tiny.pdf") -> ParsedDocument:
    return ParsedDocument(
        document_id=doc_id,
        filename=filename,
        pages_count=1,
        parser_name="docling",
        blocks=[
            DocumentBlock(
                block_id="p1",
                content_type="paragraph",
                text="Scaled dot-product attention divides scores by the square root of d_k.",
                page_start=1,
                line_start=3,
                line_end=5,
            )
        ],
    )


def _upload(filename: str = "tiny.pdf", content: bytes = b"%PDF-1.4 fake") -> MagicMock:
    upload = MagicMock()
    upload.filename = filename
    upload.file = io.BytesIO(content)
    return upload


async def _to_thread(fn, *args, **kwargs):
    doc_id = str(kwargs.get("document_id") or "doc")
    return _parsed(doc_id), {"raw": True}, {"parse_isolation": False}


async def _cleanup_company(company_code: str, data_dir: Path) -> None:
    async with db_manager.SessionLocal() as db:
        await db.execute(
            delete(DocIntelIngestJob).where(
                DocIntelIngestJob.company_code == company_code
            )
        )
        await db.commit()
    root = data_dir / company_code
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)


@pytest_asyncio.fixture
async def e2e_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DOC_INTEL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DOC_INTEL_STALE_PROCESSING_SECONDS", "60")
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    company = f"di_e2e_{uuid.uuid4().hex[:12]}"
    other = f"di_e2e_x_{uuid.uuid4().hex[:12]}"
    yield SimpleNamespace(company=company, other=other, data_dir=tmp_path)
    await _cleanup_company(company, tmp_path)
    await _cleanup_company(other, tmp_path)


@pytest.mark.skipif(
    not os.environ.get("DOC_INTEL_RUN_DB_E2E"),
    reason="MySQL E2E requires DOC_INTEL_RUN_DB_E2E=1 and database access",
)
@pytest.mark.asyncio
async def test_disposable_company_upload_to_answer_e2e(e2e_env):
    company = e2e_env.company
    other = e2e_env.other
    owner = SimpleNamespace(id=9001, company_id=company)
    stranger = SimpleNamespace(id=9002, company_id=other)

    async def run_worker_inline(job_id: str, request_id: str | None = None):
        return await ingest_mod.run_doc_intel_ingest_job(job_id)

    patches = [
        patch(
            "services.s3_storage.upload_company_document_to_s3_with_key",
            new=AsyncMock(
                return_value=(
                    "https://example.test/obj",
                    f"companies/{company}/docs/doc_intel_tiny.pdf",
                )
            ),
        ),
        patch(
            "services.s3_storage.download_company_document_from_s3",
            new=AsyncMock(return_value=b"%PDF-1.4 fake"),
        ),
        patch(
            "document_intelligence.ingest.asyncio.to_thread",
            new=AsyncMock(side_effect=_to_thread),
        ),
        patch(
            "services.job_dispatcher.dispatch_doc_intel_ingest",
            new=AsyncMock(side_effect=run_worker_inline),
        ),
    ]

    async with db_manager.SessionLocal() as db:
        with patches[0], patches[1], patches[2], patches[3]:
            # --- 1) Upload + async completion ---
            enq = await router_mod.enqueue_document_ingest(
                file=_upload(), current_user=owner, db=db
            )
            assert enq.status == "queued"
            job_id = enq.job_id
            # End the READ snapshot opened by enqueue's refresh so we see
            # the worker's commit (MySQL REPEATABLE READ).
            await db.commit()
            db.expire_all()

            status = await router_mod.get_ingest_status(
                job_id=job_id, current_user=owner, db=db
            )
            assert status.status == "completed"
            assert status.chunk_count and status.chunk_count >= 1
            assert status.company_code == company

            job_row = await ingest_mod.get_job_for_company(db, job_id, company)
            assert job_row is not None
            as_dict = ingest_mod.job_to_dict(job_row)
            assert "/home/" not in str(as_dict)
            assert "index_dir" not in as_dict  # API status schema omits paths

            # --- 2) Retrieve + answer/citations ---
            retrieved = await router_mod.retrieve_from_ingest(
                job_id=job_id,
                body=router_mod.RetrieveRequest(
                    query="scaled dot-product attention", top_k=3
                ),
                current_user=owner,
                db=db,
            )
            assert retrieved["hits"]
            assert retrieved["hits"][0]["citation"]

            answered = await router_mod.answer_from_ingest(
                job_id=job_id,
                body=router_mod.AnswerRequest(
                    query="What is scaled dot-product attention?"
                ),
                current_user=owner,
                db=db,
            )
            assert answered["citations"]
            assert any("p." in c for c in answered["citations"])
            assert "index_dir" not in answered
            assert "artifact_dir" not in answered

            attempt = int(job_row.attempt or 0)
            index_dir = query_service.canonical_index_dir(job_row)
            assert index_dir == (
                e2e_env.data_dir / company / job_id / f"a{attempt}" / "index"
            ).resolve()
            assert (index_dir / "chunks.json").exists()

            # --- 3) Cross-company 404 ---
            with pytest.raises(Exception) as exc_status:
                await router_mod.get_ingest_status(
                    job_id=job_id, current_user=stranger, db=db
                )
            assert getattr(exc_status.value, "status_code", None) == 404

            with pytest.raises(Exception) as exc_ans:
                await router_mod.answer_from_ingest(
                    job_id=job_id,
                    body=router_mod.AnswerRequest(query="hi"),
                    current_user=stranger,
                    db=db,
                )
            assert getattr(exc_ans.value, "status_code", None) == 404

            # --- 4) Incomplete-job 409 ---
            incomplete_id = str(uuid.uuid4())
            db.add(
                DocIntelIngestJob(
                    id=incomplete_id,
                    company_code=company,
                    created_by_user_id=owner.id,
                    filename="pending.pdf",
                    s3_key=f"companies/{company}/docs/pending.pdf",
                    status=ingest_mod.STATUS_QUEUED,
                    percent=0,
                    step="queued",
                    attempt=0,
                )
            )
            await db.commit()

            with pytest.raises(Exception) as exc_409:
                await router_mod.answer_from_ingest(
                    job_id=incomplete_id,
                    body=router_mod.AnswerRequest(query="hi"),
                    current_user=owner,
                    db=db,
                )
            assert getattr(exc_409.value, "status_code", None) == 409

            # --- 5) Failed-job retry ---
            failed_id = str(uuid.uuid4())
            db.add(
                DocIntelIngestJob(
                    id=failed_id,
                    company_code=company,
                    created_by_user_id=owner.id,
                    filename="retry_me.pdf",
                    s3_key=f"companies/{company}/docs/retry_me.pdf",
                    status=ingest_mod.STATUS_FAILED,
                    percent=40,
                    step="failed",
                    error="boom",
                    attempt=1,
                )
            )
            await db.commit()
            art = e2e_env.data_dir / company / failed_id / "a1" / "junk.txt"
            art.parent.mkdir(parents=True, exist_ok=True)
            art.write_text("stale", encoding="utf-8")

            retry_out = await router_mod.retry_ingest_job(
                job_id=failed_id, current_user=owner, db=db
            )
            assert retry_out.status == "queued"
            assert not art.exists()
            await db.commit()
            db.expire_all()

            failed_status = await router_mod.get_ingest_status(
                job_id=failed_id, current_user=owner, db=db
            )
            assert failed_status.status == "completed"
            retried = await ingest_mod.get_job_for_company(db, failed_id, company)
            assert retried is not None
            assert int(retried.attempt) >= 2

            # --- 6) Stale-processing retry ---
            stale_id = str(uuid.uuid4())
            stale_ts = datetime.utcnow() - timedelta(seconds=3600)
            db.add(
                DocIntelIngestJob(
                    id=stale_id,
                    company_code=company,
                    created_by_user_id=owner.id,
                    filename="stale.pdf",
                    s3_key=f"companies/{company}/docs/stale.pdf",
                    status=ingest_mod.STATUS_PROCESSING,
                    percent=30,
                    step="parsing",
                    attempt=1,
                )
            )
            await db.commit()
            await db.execute(
                update(DocIntelIngestJob)
                .where(DocIntelIngestJob.id == stale_id)
                .values(updated_at=stale_ts)
            )
            await db.commit()

            stale_retry = await router_mod.retry_ingest_job(
                job_id=stale_id, current_user=owner, db=db
            )
            assert stale_retry.status == "queued"
            await db.commit()
            db.expire_all()
            stale_done = await router_mod.get_ingest_status(
                job_id=stale_id, current_user=owner, db=db
            )
            assert stale_done.status == "completed"

            listed = await router_mod.list_ingest_jobs(
                current_user=owner, db=db, limit=50
            )
            assert all(j.company_code == company for j in listed.jobs)
            assert {j.job_id for j in listed.jobs} >= {job_id, failed_id, stale_id}
