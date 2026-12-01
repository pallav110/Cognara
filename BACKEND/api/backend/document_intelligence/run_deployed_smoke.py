"""Deployed document-intelligence smoke: real S3, Celery worker, Docling, retrieve, answer.

Modes:
  stack — enqueue via ingest service + poll DB (no HTTP auth; run inside api container)
  http  — full API: POST ingest, poll status, retrieve, answer

Usage:
  cd backend/backend
  PYTHONPATH=. python3 -m document_intelligence.run_deployed_smoke --mode stack \\
    --pdf document_intelligence/benchmark_docs/attention_is_all_you_need.pdf

  PYTHONPATH=. python3 -m document_intelligence.run_deployed_smoke --mode http \\
    --api-base http://localhost:8002 --email you@co.com --password secret \\
    --pdf document_intelligence/benchmark_docs/attention_is_all_you_need.pdf
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests

PACKAGE = Path(__file__).resolve().parent
DEFAULT_PDF = PACKAGE / "benchmark_docs" / "attention_is_all_you_need.pdf"
DEFAULT_XLSX = PACKAGE / "benchmark_docs" / "financials_qa.xlsx"
DEFAULT_OUT = PACKAGE / "reports" / "deployed_smoke_summary.json"
DEFAULT_QUERY = "What is scaled dot-product attention?"
DEFAULT_XLSX_QUERY = "What were Q1 sales revenue?"
TERMINAL = frozenset({"completed", "failed"})


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _login(api_base: str, email: str, password: str, subdomain: Optional[str]) -> str:
    body: dict[str, str] = {"email": email, "password": password}
    if subdomain:
        body["subdomain"] = subdomain
    resp = requests.post(f"{api_base.rstrip('/')}/auth/login", json=body, timeout=30)
    resp.raise_for_status()
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError("login response missing access_token")
    return str(token)


def _mime_for(path: Path) -> str:
    lower = path.name.lower()
    if lower.endswith(".xlsx"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if lower.endswith(".pdf"):
        return "application/pdf"
    return "application/octet-stream"


def _http_smoke(
    *,
    api_base: str,
    token: str,
    input_file: Path,
    query: str,
    poll_interval: float,
    max_wait_s: int,
) -> dict[str, Any]:
    base = api_base.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"}
    report: dict[str, Any] = {
        "mode": "http",
        "started_at": _utcnow(),
        "api_base": base,
        "input_file": str(input_file),
        "query": query,
        "steps": [],
    }

    with input_file.open("rb") as fh:
        files = {"file": (input_file.name, fh, _mime_for(input_file))}
        t0 = time.perf_counter()
        up = requests.post(
            f"{base}/document-intelligence/ingest",
            headers=headers,
            files=files,
            timeout=120,
        )
        up.raise_for_status()
        enq = up.json()
    report["steps"].append({"step": "upload", "elapsed_s": round(time.perf_counter() - t0, 3), "body": enq})
    job_id = enq["job_id"]

    deadline = time.monotonic() + max_wait_s
    status_body: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st = requests.get(
            f"{base}/document-intelligence/ingest/{job_id}",
            headers=headers,
            timeout=30,
        )
        st.raise_for_status()
        status_body = st.json()
        if status_body.get("status") in TERMINAL:
            break
        time.sleep(poll_interval)
    report["steps"].append({"step": "poll_status", "body": status_body})
    if status_body.get("status") != "completed":
        report["success"] = False
        report["failure"] = f"ingest not completed: {status_body.get('status')} error={status_body.get('error')}"
        report["finished_at"] = _utcnow()
        return report

    ret = requests.post(
        f"{base}/document-intelligence/ingest/{job_id}/retrieve",
        headers=headers,
        json={"query": query, "top_k": 5, "mode": "bm25"},
        timeout=60,
    )
    ret.raise_for_status()
    retrieve_body = ret.json()
    report["steps"].append({"step": "retrieve", "hits": len(retrieve_body.get("hits") or [])})

    ans = requests.post(
        f"{base}/document-intelligence/ingest/{job_id}/answer",
        headers=headers,
        json={"query": query, "top_k": 5, "mode": "bm25"},
        timeout=60,
    )
    ans.raise_for_status()
    answer_body = ans.json()
    report["steps"].append(
        {
            "step": "answer",
            "citations": answer_body.get("citations") or [],
            "abstained": answer_body.get("abstained"),
            "generator": answer_body.get("generator"),
        }
    )

    report["success"] = bool(answer_body.get("citations"))
    report["job_id"] = job_id
    report["finished_at"] = _utcnow()
    return report


async def _stack_smoke(
    *,
    input_file: Path,
    query: str,
    company_code: str,
    poll_interval: float,
    max_wait_s: int,
    cleanup: bool,
) -> dict[str, Any]:
    from config.database import db_manager
    from document_intelligence import ingest as ingest_mod
    from document_intelligence import query_service
    from fastapi import UploadFile
    from models import DocIntelIngestJob
    from sqlalchemy import delete

    report: dict[str, Any] = {
        "mode": "stack",
        "started_at": _utcnow(),
        "input_file": str(input_file),
        "query": query,
        "company_code": company_code,
        "steps": [],
    }

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    from services.runtime_settings import refresh_runtime_settings_cache
    await refresh_runtime_settings_cache()

    upload = UploadFile(filename=input_file.name, file=io.BytesIO(input_file.read_bytes()))
    t0 = time.perf_counter()
    async with db_manager.SessionLocal() as db:
        enq = await ingest_mod.enqueue_ingest(
            db, company_code=company_code, user_id=None, upload=upload
        )
        job_id = enq["job_id"]
        report["steps"].append(
            {"step": "enqueue", "elapsed_s": round(time.perf_counter() - t0, 3), "job_id": job_id}
        )

        deadline = time.monotonic() + max_wait_s
        status_body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            await db.commit()
            db.expire_all()
            job = await ingest_mod.get_job_for_company(db, job_id, company_code)
            if job is None:
                raise RuntimeError(f"job {job_id} disappeared")
            status_body = ingest_mod.job_to_dict(job)
            if status_body.get("status") in TERMINAL:
                break
            await asyncio.sleep(poll_interval)
        report["steps"].append({"step": "poll_status", "body": status_body})

        if status_body.get("status") != "completed":
            report["success"] = False
            report["failure"] = (
                f"ingest not completed: {status_body.get('status')} error={status_body.get('error')}"
            )
            report["job_id"] = job_id
            report["finished_at"] = _utcnow()
            return report

        job = await ingest_mod.get_job_for_company(db, job_id, company_code)
        assert job is not None
        retrieved = query_service.retrieve_for_job(job, query, top_k=5, mode="bm25")
        report["steps"].append({"step": "retrieve", "hits": len(retrieved.get("hits") or [])})

        answered = query_service.answer_for_job(job, query, top_k=5, mode="bm25")
        report["steps"].append(
            {
                "step": "answer",
                "citations": answered.get("citations") or [],
                "abstained": answered.get("abstained"),
                "generator": answered.get("generator"),
            }
        )
        report["success"] = bool(answered.get("citations"))
        report["job_id"] = job_id

        if cleanup:
            await db.execute(
                delete(DocIntelIngestJob).where(DocIntelIngestJob.id == job_id)
            )
            await db.commit()
            ingest_mod.wipe_artifact_dir(company_code, job_id)
            report["steps"].append({"step": "cleanup", "job_id": job_id})

    report["finished_at"] = _utcnow()
    return report


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Document intelligence deployed smoke")
    p.add_argument("--mode", choices=("stack", "http"), default="stack")
    p.add_argument("--api-base", default=os.environ.get("DOC_INTEL_SMOKE_API_BASE", "http://localhost:8002"))
    p.add_argument("--email", default=os.environ.get("DOC_INTEL_SMOKE_EMAIL"))
    p.add_argument("--password", default=os.environ.get("DOC_INTEL_SMOKE_PASSWORD"))
    p.add_argument("--subdomain", default=os.environ.get("DOC_INTEL_SMOKE_SUBDOMAIN"))
    p.add_argument("--token", default=os.environ.get("DOC_INTEL_SMOKE_TOKEN"))
    p.add_argument("--pdf", type=Path, default=None, help="PDF input (default attention paper)")
    p.add_argument("--xlsx", action="store_true", help="Use financials_qa.xlsx instead of PDF")
    p.add_argument("--input", type=Path, default=None, help="Explicit input file (overrides --pdf/--xlsx)")
    p.add_argument("--query", default=None)
    p.add_argument("--company", default=None, help="stack mode company_code (default: disposable)")
    p.add_argument("--poll-interval", type=float, default=2.0)
    p.add_argument("--max-wait", type=int, default=1800)
    p.add_argument("--no-cleanup", action="store_true")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = p.parse_args(argv)

    if args.input is not None:
        input_file = args.input
    elif args.xlsx:
        input_file = DEFAULT_XLSX
        if not input_file.is_file():
            from document_intelligence.excel_fixture import build_financials_qa_workbook

            build_financials_qa_workbook(input_file)
    else:
        input_file = args.pdf or DEFAULT_PDF

    if not input_file.is_file():
        raise SystemExit(f"Input file not found: {input_file}")

    query = args.query
    if query is None:
        query = DEFAULT_XLSX_QUERY if input_file.suffix.lower() == ".xlsx" else DEFAULT_QUERY

    if args.mode == "http":
        token = (args.token or "").strip()
        if not token:
            if not (args.email and args.password):
                raise SystemExit("http mode needs --token or --email/--password")
            token = _login(args.api_base, args.email, args.password, args.subdomain)
        report = _http_smoke(
            api_base=args.api_base,
            token=token,
            input_file=input_file,
            query=query,
            poll_interval=args.poll_interval,
            max_wait_s=args.max_wait,
        )
    else:
        company = args.company or f"di_smoke_{uuid.uuid4().hex[:10]}"
        report = asyncio.run(
            _stack_smoke(
                input_file=input_file,
                query=query,
                company_code=company,
                poll_interval=args.poll_interval,
                max_wait_s=args.max_wait,
                cleanup=not args.no_cleanup,
            )
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"success": report.get("success"), "out": str(args.out), "job_id": report.get("job_id")}, indent=2))
    return 0 if report.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
