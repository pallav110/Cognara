"""Re-chunk and re-index ingested documents, in place.

The chunker's page range is the min/max page of the blocks a chunk was built
from, so that range only describes the chunk when the blocks are in page
order. Documents parsed before the parser sorted blocks into page order kept
Docling's body order, and a chunk could span hundreds of pages -- the
citation a reader saw then named pages the passage was not on.

This script re-chunks each completed job from its stored `parsed.json` and
rewrites `a<N>/index/chunks.json`. It does not re-parse the PDF, re-embed
dense vectors or touch the database.

Chunk ids are a hash of the block ids, so they change only for chunks whose
block set changed. A citation that no longer resolves degrades to the
text-matching fallback rather than failing.

Usage (inside the API container):

    python -m backend.scripts.reindex_document_chunks --company TESTCO
    python -m backend.scripts.reindex_document_chunks --company TESTCO --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, "/app")

from document_intelligence.chunking import chunk_document, write_chunks_json
from document_intelligence.index import ChunkIndex
from document_intelligence.models import ParsedDocument


def data_root() -> Path:
    return Path("/data/doc_intel")


def _wide_count(chunks: list[dict[str, Any]], threshold: int) -> int:
    n = 0
    for c in chunks:
        ps, pe = c.get("page_start"), c.get("page_end")
        if ps is None:
            continue
        if (pe or ps) - ps >= threshold:
            n += 1
    return n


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


def reindex_company(company: str, *, dry_run: bool = False) -> dict[str, Any]:
    root = data_root() / company
    summary: dict[str, Any] = {"company": company, "jobs": [], "errors": []}
    if not root.is_dir():
        summary["errors"].append(f"no such company directory: {root}")
        return summary

    for job_dir in sorted(root.iterdir()):
        if not job_dir.is_dir():
            continue
        for parsed_path in sorted(job_dir.glob("a*/parsed.json")):
            attempt_dir = parsed_path.parent
            index_dir = attempt_dir / "index"
            chunks_path = index_dir / "chunks.json"
            if not chunks_path.exists():
                continue

            doc = _load_parsed(parsed_path)
            if doc is None:
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: unreadable parsed.json")
                continue

            try:
                before = json.loads(chunks_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: {exc}")
                continue
            before_chunks = before.get("chunks") if isinstance(before, dict) else before

            try:
                pack = chunk_document(doc)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: chunking failed: {exc}")
                continue

            after_chunks = [c.model_dump() for c in pack.chunks]
            row = {
                "job_id": job_dir.name,
                "attempt": attempt_dir.name,
                "chunks_before": len(before_chunks or []),
                "chunks_after": pack.chunk_count,
                "wide_before": _wide_count(before_chunks or [], 50),
                "wide_after": _wide_count(after_chunks, 50),
            }
            summary["jobs"].append(row)

            if dry_run:
                print(
                    f"  {row['job_id']}/{row['attempt']}: (dry run) "
                    f"chunks {row['chunks_before']} -> {row['chunks_after']}   "
                    f"span>=50: {row['wide_before']} -> {row['wide_after']}"
                )
                continue

            try:
                ChunkIndex.build(pack, with_dense=False).save(index_dir)
                write_chunks_json(pack, chunks_path)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"{job_dir.name}/{attempt_dir.name}: index write failed: {exc}")
                continue

            print(
                f"  {row['job_id']}/{row['attempt']}: "
                f"chunks {row['chunks_before']} -> {row['chunks_after']}   "
                f"span>=50: {row['wide_before']} -> {row['wide_after']}"
            )

    return summary


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Re-chunk and re-index ingested documents.")
    parser.add_argument("--company", default="TESTCO", help="company code (default: TESTCO)")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args(argv)

    print(f"reindexing documents for company {args.company} (dry_run={args.dry_run})")
    summary = reindex_company(args.company, dry_run=args.dry_run)
    total_wide_before = sum(j["wide_before"] for j in summary["jobs"])
    total_wide_after = sum(j["wide_after"] for j in summary["jobs"])
    print(
        f"\n{len(summary['jobs'])} document(s) processed. "
        f"chunks spanning >=50 pages: {total_wide_before} -> {total_wide_after}"
    )
    if summary["errors"]:
        print(f"{len(summary['errors'])} error(s):")
        for e in summary["errors"]:
            print(f"  - {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
