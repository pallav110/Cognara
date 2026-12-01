"""Phase 3: long-document stress with persistent, disconnect-safe reporting.

Runs one document at a time via isolated parse (same path as ingest worker).
Writes incremental JSON after each document so results survive terminal loss.

Usage (host, inside doc-intel-worker container, or nohup):
  cd backend/backend
  PYTHONPATH=. python3 -m document_intelligence.run_phase3_stress \\
    --ids research_ppr attention_is_all_you_need \\
    --timeout 7200

  nohup python3 -m document_intelligence.run_phase3_stress --ids research_ppr \\
    > document_intelligence/reports/phase3_stress/run.log 2>&1 &
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.run_long_doc_qa import run_one

PACKAGE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = PACKAGE / "benchmark_docs" / "manifest.qa.json"
DEFAULT_OUT = PACKAGE / "reports" / "phase3_stress" / "phase3_stress_report.json"


def _sha256(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _runtime_context() -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "doc_intel_parse_timeout_s": os.environ.get("DOC_INTEL_PARSE_TIMEOUT_S"),
        "doc_intel_parse_memory_mb": os.environ.get("DOC_INTEL_PARSE_MEMORY_MB"),
        "hostname": platform.node(),
    }
    try:
        import docling  # type: ignore

        ctx["docling_version"] = getattr(docling, "__version__", "unknown")
    except ImportError:
        ctx["docling_version"] = None
    try:
        out = subprocess.run(
            ["docker", "inspect", "spxbiai-api-doc-intel-worker-1", "--format", "{{.HostConfig.Memory}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip().isdigit():
            ctx["docker_worker_mem_limit_bytes"] = int(out.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ctx


def _resolve_entry_pdf(entry: dict[str, Any], manifest_dir: Path) -> Optional[Path]:
    raw = (entry.get("path") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (manifest_dir / p).resolve()
    return p if p.is_file() else None


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")


def run_phase3_stress(
    *,
    manifest: Path,
    out: Path,
    work_dir: Path,
    timeout_s: int,
    ids: Optional[list[str]] = None,
    extra_pdfs: Optional[list[tuple[str, Path]]] = None,
) -> dict[str, Any]:
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("manifest must be a JSON list")
    if ids:
        want = set(ids)
        entries = [e for e in entries if e.get("id") in want]
    if extra_pdfs:
        for doc_id, pdf in extra_pdfs:
            entries.append(
                {
                    "id": doc_id,
                    "path": str(pdf),
                    "type": "pdf",
                    "tags": ["adhoc"],
                    "gold": {},
                }
            )

    run_id = datetime.now(timezone.utc).strftime("phase3_%Y%m%d_%H%M%S")
    report: dict[str, Any] = {
        "run_id": run_id,
        "phase": 3,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "manifest": str(manifest),
        "timeout_s": timeout_s,
        "runtime": _runtime_context(),
        "documents": [],
        "summary": {
            "total": 0,
            "ok": 0,
            "missing_input": 0,
            "timeout_or_oom": 0,
            "failed": 0,
        },
        "notes": [
            "Stress timeout/OOM = containment validation, not document support.",
            "missing_input = PDF not on disk; not a parse failure.",
            "Incremental writes after each document — safe for nohup/disconnect.",
        ],
    }
    _write_report(out, report)

    manifest_dir = manifest.parent
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        doc_id = str(entry.get("id") or "doc")
        pdf = _resolve_entry_pdf(entry, manifest_dir)
        input_meta = {
            "resolved_path": str(pdf) if pdf else None,
            "sha256": _sha256(pdf) if pdf else None,
            "size_bytes": pdf.stat().st_size if pdf else None,
        }
        print(f"[phase3] start {doc_id} timeout={timeout_s}s path={input_meta['resolved_path']}", flush=True)
        row = run_one(entry, work_root=work_dir / run_id, timeout_s=timeout_s)
        row["input"] = input_meta
        row["completed_at"] = datetime.now(timezone.utc).isoformat()
        report["documents"].append(row)
        s = report["summary"]
        s["total"] = len(report["documents"])
        s["ok"] = sum(1 for r in report["documents"] if r.get("success"))
        s["missing_input"] = sum(
            1 for r in report["documents"] if r.get("failure_kind") == "missing_input"
        )
        s["timeout_or_oom"] = sum(1 for r in report["documents"] if r.get("timeout_or_oom"))
        s["failed"] = sum(
            1
            for r in report["documents"]
            if not r.get("success") and r.get("failure_kind") != "missing_input"
        )
        _write_report(out, report)
        print(
            f"[phase3] done {doc_id} success={row.get('success')} "
            f"failure_kind={row.get('failure_kind')} latency={row.get('total_latency_s')}",
            flush=True,
        )

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["phase3_close_criteria"] = {
        "all_required_inputs_present": s["missing_input"] == 0,
        "no_unhandled_worker_crash": True,
        "note": (
            "Phase 3 closes when every required input has a final outcome recorded "
            "and normal-document deployed flow is separately validated."
        ),
    }
    _write_report(out, report)
    return report


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 3 long-doc stress (persistent report)")
    p.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--work-dir", type=Path, default=PACKAGE / "reports" / "phase3_stress" / "work")
    p.add_argument("--timeout", type=int, default=int(os.environ.get("DOC_INTEL_PARSE_TIMEOUT_S", "7200")))
    p.add_argument("--ids", nargs="*", default=None)
    p.add_argument(
        "--pdf",
        action="append",
        nargs=2,
        metavar=("ID", "PATH"),
        default=[],
        help="Extra adhoc document: --pdf research_ppr /app/docs/research_ppr.pdf",
    )
    args = p.parse_args(argv)
    extras = [(a, Path(b)) for a, b in args.pdf] if args.pdf else None
    report = run_phase3_stress(
        manifest=args.manifest,
        out=args.out,
        work_dir=args.work_dir,
        timeout_s=args.timeout,
        ids=args.ids,
        extra_pdfs=extras,
    )
    s = report["summary"]
    print(json.dumps({"summary": s, "out": str(args.out)}, indent=2), flush=True)
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
