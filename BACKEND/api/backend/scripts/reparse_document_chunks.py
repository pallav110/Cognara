"""Re-parse and re-index ingested documents, in place.

The parse repairs the words the OCR glued together at a line break, and the
chunker sorts the blocks into page order. Both change the chunk text and
the chunk page ranges, so a document ingested before those fixes keeps the
old behaviour until it is re-indexed.

Re-parsing is expensive (Docling runs the OCR again), so this is a
separate command from `reindex_document_chunks`, which only re-chunks from
the stored `parsed.json` and does not fix the text.

Usage (inside the API container):

    python -m scripts.reparse_document_chunks --company TESTCO --dry-run
    python -m scripts.reparse_document_chunks --company TESTCO
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, "/app")

from document_intelligence.chunking import chunk_document, write_chunks_json
from document_intelligence.index import ChunkIndex
from document_intelligence.models import ParsedDocument


def data_root() -> Path:
    import os

    raw = os.environ.get("DOC_INTEL_DATA_DIR", "").strip()
    if raw:
        return Path(raw)
    return Path("/data/doc_intel")


def _load_parsed(parsed_path: Path) -> Optional[ParsedDocument]:
    try:
        with parsed_path.open(encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"  ! could not read {parsed_path}: {exc}")
        return None
    norm = raw.get("normalized") or raw.get("parsed") or raw
    try:
        return ParsedDocument.model_validate(norm)
    except Exception as exc:  # noqa: BLE001 - one bad document must not stop the run
        print(f"  ! could not validate {parsed_path}: {exc}")
        return None


def reparse_company(company: str, *, dry_run: bool = False) -> dict[str, Any]:
    from document_intelligence.parsers import parse_file

    root = data_root() / company
    summary: dict[str, Any] = {"company": company, "jobs": [], "errors": []}
    if not root.is_dir():
        summary["errors"].append(f"no such company directory: {root}")
        return summary

    for job_dir in sorted(root.iterdir()):
        if not job_dir.is_dir():
            continue
        for attempt_dir in sorted(job_dir.glob("a*")):
            if not attempt_dir.is_dir():
                continue
            source = attempt_dir / "source.pdf"
            if not source.is_file():
                continue
            index_dir = attempt_dir / "index"
            if not (index_dir / "chunks.json").exists():
                continue

            print(f"{job_dir.name}/{attempt_dir.name}: re-parsing {source.name} ...")
            t0 = time.perf_counter()
            try:
                parsed, _raw = parse_file(source, document_id=job_dir.name)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: parse failed: {exc}")
                print(f"  ! parse failed: {exc}")
                continue
            seconds = round(time.perf_counter() - t0, 1)

            # Keep the repaired parse on disk so a later re-index can use it
            # without re-running Docling.
            parsed_path = attempt_dir / "parsed.json"
            try:
                payload = parsed.model_dump()
                parsed_path.write_text(
                    json.dumps({"normalized": payload}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError as exc:
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: {exc}")

            try:
                pack = chunk_document(parsed)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: chunking failed: {exc}")
                print(f"  ! chunking failed: {exc}")
                continue

            row = {
                "job_id": job_dir.name,
                "attempt": attempt_dir.name,
                "chunks": pack.chunk_count,
                "parse_seconds": seconds,
            }
            summary["jobs"].append(row)

            if dry_run:
                print(f"  (dry run) would write {pack.chunk_count} chunks in {seconds}s")
                continue

            try:
                ChunkIndex.build(pack, with_dense=False).save(index_dir)
                write_chunks_json(pack, index_dir / "chunks.json")
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: index write failed: {exc}")
                print(f"  ! index write failed: {exc}")
                continue

            print(f"  ok: {pack.chunk_count} chunks in {seconds}s")

    return summary


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Re-parse and re-index ingested documents.")
    parser.add_argument("--company", default="TESTCO", help="company code (default: TESTCO)")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args(argv)

    print(f"re-parsing documents for company {args.company} (dry_run={args.dry_run})")
    summary = reparse_company(args.company, dry_run=args.dry_run)
    print(f"\n{len(summary['jobs'])} document(s) processed.")
    if summary["errors"]:
        print(f"{len(summary['errors'])} error(s):")
        for e in summary["errors"]:
            print(f"  - {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
