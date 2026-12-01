"""Turn-1 long-document QA: isolated parse → chunk → index metrics.

Offline only (no MySQL / API). Galaxy is a stress row, not retrieval gold.

  python3 -m document_intelligence.run_long_doc_qa \\
    --manifest document_intelligence/benchmark_docs/manifest.qa.json \\
    --out document_intelligence/reports/long_doc_qa.json

Skip missing PDFs with failure_kind=missing_input. OCR-heavy row is optional
(see --ocr-pdf); omitted when not present.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.chunking import chunk_document, write_chunks_json
from document_intelligence.index import ChunkIndex
from document_intelligence.isolated_parse import ParseIsolationError, parse_document_isolated
from document_intelligence.observability import normalize_failure_kind

PACKAGE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = PACKAGE / "benchmark_docs" / "manifest.qa.json"


def _resolve_pdf(entry: dict[str, Any], base: Path) -> Optional[Path]:
    raw = (entry.get("path") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (base / p).resolve()
    return p if p.is_file() else None


def run_one(
    entry: dict[str, Any],
    *,
    work_root: Path,
    timeout_s: int,
    max_chars: int = 4000,
) -> dict[str, Any]:
    doc_id = str(entry.get("id") or "doc")
    tags = list(entry.get("tags") or [])
    gold = entry.get("gold") if isinstance(entry.get("gold"), dict) else {}
    base = DEFAULT_MANIFEST.parent
    pdf = _resolve_pdf(entry, base)

    row: dict[str, Any] = {
        "document_id": doc_id,
        "tags": tags,
        "stress_only": "long" in tags or "magazine" in tags or doc_id.startswith("galaxy"),
        "source": str(entry.get("path") or ""),
        "success": False,
        "failure_kind": None,
        "total_latency_s": None,
        "parse_latency_s": None,
        "index_latency_s": None,
        "chunk_latency_s": None,
        "peak_rss_mb": None,
        "cpu_seconds": None,
        "pages_count": None,
        "chunk_count": None,
        "citation_coverage": None,
        "timeout_or_oom": False,
    }

    if pdf is None:
        row["failure_kind"] = "missing_input"
        row["note"] = "PDF not found on disk — skipped"
        return row

    work = work_root / doc_id
    work.mkdir(parents=True, exist_ok=True)
    t_wall = time.perf_counter()
    try:
        t0 = time.perf_counter()
        parsed, raw, meta = parse_document_isolated(
            pdf,
            document_id=doc_id,
            work_dir=work / "parse",
            timeout_s=timeout_s,
            keep_raw=True,
        )
        parse_s = round(time.perf_counter() - t0, 3)

        # Parent writes attempt-scoped artifacts (same contract as ingest worker).
        (work / "parsed.json").write_text(
            parsed.model_dump_json(indent=2), encoding="utf-8"
        )
        if raw is not None:
            (work / "raw_docling.json").write_text(
                json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        t0 = time.perf_counter()
        pack = chunk_document(parsed, max_chars=max_chars)
        write_chunks_json(pack, work / "chunks.json")
        chunk_s = round(time.perf_counter() - t0, 3)

        cited = sum(1 for c in pack.chunks if c.citation)
        coverage = round(cited / pack.chunk_count, 3) if pack.chunk_count else 0.0

        t0 = time.perf_counter()
        index = ChunkIndex.build(pack, with_dense=False)
        index.save(work / "index")
        index_s = round(time.perf_counter() - t0, 3)

        row.update(
            {
                "success": True,
                "total_latency_s": round(time.perf_counter() - t_wall, 3),
                "parse_latency_s": parse_s,
                "chunk_latency_s": chunk_s,
                "index_latency_s": index_s,
                "peak_rss_mb": meta.get("peak_rss_mb"),
                "cpu_seconds": meta.get("cpu_seconds")
                or (meta.get("worker_timing") or {}).get("cpu_seconds"),
                "pages_count": parsed.pages_count,
                "chunk_count": pack.chunk_count,
                "citation_coverage": coverage,
                "expected_pages": gold.get("expected_pages"),
                "parse_timeout_s": timeout_s,
            }
        )
        must = gold.get("must_find_text") or []
        if must:
            blob = " ".join(b.text or "" for b in (parsed.blocks or []))
            row["must_find_hits"] = {
                phrase: (phrase in blob) for phrase in must if isinstance(phrase, str)
            }
        return row
    except ParseIsolationError as exc:
        kind = normalize_failure_kind(exc.kind) or exc.kind
        row.update(
            {
                "failure_kind": kind,
                "timeout_or_oom": kind in ("timeout", "oom_or_killed"),
                "total_latency_s": round(time.perf_counter() - t_wall, 3),
                "parse_latency_s": (exc.meta or {}).get("wall_seconds"),
                "peak_rss_mb": (exc.meta or {}).get("peak_rss_mb"),
                "error": str(exc)[:400],
            }
        )
        return row
    except Exception as exc:  # noqa: BLE001
        row.update(
            {
                "failure_kind": "parser_process_error",
                "total_latency_s": round(time.perf_counter() - t_wall, 3),
                "error": f"{type(exc).__name__}: {exc}"[:400],
            }
        )
        return row


def run_long_doc_qa(
    *,
    manifest: Path,
    out: Path,
    work_dir: Path,
    timeout_s: int = 7200,
    ids: Optional[list[str]] = None,
    ocr_pdf: Optional[Path] = None,
) -> dict[str, Any]:
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("manifest must be a JSON list")
    if ids:
        want = set(ids)
        entries = [e for e in entries if e.get("id") in want]

    if ocr_pdf is not None:
        entries = list(entries) + [
            {
                "id": "ocr_heavy",
                "path": str(ocr_pdf),
                "type": "pdf",
                "tags": ["ocr", "scanned"],
                "gold": {"notes": "optional OCR-heavy probe"},
            }
        ]

    work_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        run_one(e, work_root=work_dir, timeout_s=timeout_s)
        for e in entries
        if isinstance(e, dict)
    ]

    report = {
        "run_id": datetime.now(timezone.utc).strftime("long_doc_qa_%Y%m%d_%H%M%S"),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "manifest": str(manifest),
        "timeout_s": timeout_s,
        "note": (
            "Galaxy / magazine rows are stress tests (complete or fail cleanly). "
            "Do not use them as retrieval-quality gold. "
            "OCR row only present when --ocr-pdf is supplied."
        ),
        "documents": rows,
        "summary": {
            "total": len(rows),
            "ok": sum(1 for r in rows if r.get("success")),
            "missing_input": sum(1 for r in rows if r.get("failure_kind") == "missing_input"),
            "timeout_or_oom": sum(1 for r in rows if r.get("timeout_or_oom")),
            "failed": sum(
                1
                for r in rows
                if not r.get("success") and r.get("failure_kind") != "missing_input"
            ),
        },
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Long-document isolated ingest QA")
    p.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    p.add_argument(
        "--out",
        type=Path,
        default=PACKAGE / "reports" / "long_doc_qa.json",
    )
    p.add_argument(
        "--work-dir",
        type=Path,
        default=PACKAGE / "reports" / "long_doc_qa_work",
    )
    p.add_argument("--timeout", type=int, default=7200)
    p.add_argument("--ids", nargs="*", default=None, help="Subset of manifest ids")
    p.add_argument(
        "--ocr-pdf",
        type=Path,
        default=None,
        help="Optional scanned/OCR-heavy PDF (skipped if omitted)",
    )
    args = p.parse_args(argv)
    report = run_long_doc_qa(
        manifest=args.manifest,
        out=args.out,
        work_dir=args.work_dir,
        timeout_s=args.timeout,
        ids=args.ids,
        ocr_pdf=args.ocr_pdf,
    )
    s = report["summary"]
    print(
        f"long_doc_qa ok={s['ok']} failed={s['failed']} "
        f"missing={s['missing_input']} timeout_oom={s['timeout_or_oom']} "
        f"→ {args.out}",
        flush=True,
    )
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
