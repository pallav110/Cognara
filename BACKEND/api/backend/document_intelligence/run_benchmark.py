"""Docling-only corpus runner: parse → metrics → gold checks → JSON/MD report.

Usage:
  python -m document_intelligence.run_benchmark \\
    --manifest path/to/manifest.json \\
    --out path/to/reports

  python -m document_intelligence.run_benchmark --input ./file.pdf --out ./reports

Worker mode (internal — OOM/timeout isolation):
  python -m document_intelligence.run_benchmark --worker-parse ...
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from document_intelligence.models import GoldSpec, ManifestEntry, ParsedDocument
from document_intelligence.parsers import DoclingParser, docling_version
from document_intelligence.text_parser import is_plain_text_format

PACKAGE_ROOT = Path(__file__).resolve().parent
DEFAULT_TIMEOUT_S = 7200


def write_progress_file(path: Path, payload: dict[str, Any]) -> None:
    """Atomically publish parse progress for the parent process to poll.

    Written to a sibling temp file then ``os.replace``d so a reader never sees a
    half-written JSON document. Callers must treat failure as non-fatal.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def make_progress_callback(progress_path: Path):
    """Docling progress_callback → compact JSON file for the ingest heartbeat.

    Page count comes from ``completed_pages`` (docling documents that pages may
    finish out of order, so ``page_no`` is not a progress signal). Every failure
    is swallowed: progress reporting must never break a parse.
    """
    state: dict[str, Any] = {}

    def _callback(event: Any) -> None:
        try:
            kind = type(event).__name__
            if kind == "DocumentStartedProgress":
                state["phase"] = "parsing"
            elif kind == "PhaseStartedProgress":
                phase = getattr(event, "phase", "")
                state["phase"] = str(getattr(phase, "value", phase) or state.get("phase", ""))
            elif kind == "PageCompletedProgress":
                state["phase"] = "parsing"
                state["completed_pages"] = int(getattr(event, "completed_pages", 0) or 0)
                state["total_pages"] = int(getattr(event, "total_pages", 0) or 0)
            elif kind == "EnrichmentProgress":
                state["phase"] = "enriching"
                step = getattr(event, "step", "")
                state["enrichment_step"] = str(getattr(step, "value", step) or "")
                state["completed_items"] = int(getattr(event, "completed_items", 0) or 0)
                state["total_items"] = int(getattr(event, "total_items", 0) or 0)
            else:
                return
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            write_progress_file(progress_path, state)
        except Exception:  # noqa: BLE001 — never break the parse over progress
            pass

    return _callback


def collect_env(*, ocr_settings: Optional[dict] = None) -> dict[str, Any]:
    device = "cpu"
    try:
        import torch

        if torch.cuda.is_available():
            device = f"cuda:{torch.cuda.get_device_name(0)}"
    except Exception:
        pass

    versions: dict[str, str] = {
        "python": platform.python_version(),
        "docling": docling_version(),
    }
    try:
        import importlib.metadata as md

        for pkg in ("docling-core", "docling-ibm-models", "torch", "pypdfium2"):
            try:
                versions[pkg] = md.version(pkg)
            except md.PackageNotFoundError:
                pass
    except Exception:
        pass

    return {
        "hostname": platform.node(),
        "platform": platform.platform(),
        "device": device,
        "parser": "docling",
        "ocr_settings": ocr_settings or {},
        "package_versions": versions,
        "run_group": device.split(":")[0],  # cpu vs cuda — don't mix in one compare
    }


def auto_metrics(parsed: ParsedDocument) -> dict[str, Any]:
    blocks = parsed.blocks
    with_page = sum(1 for b in blocks if b.page_start is not None)
    empty_text = sum(1 for b in blocks if b.content_type != "table" and not (b.text or "").strip())
    headings = sum(1 for b in blocks if b.content_type == "heading")
    return {
        "parse_success": len(parsed.errors) == 0,
        "parse_seconds": parsed.parse_seconds,
        "pages_detected": parsed.pages_count,
        "blocks_count": len(blocks),
        "tables_count": len(parsed.tables),
        "headings_count": headings,
        "blocks_with_page_pct": round(100.0 * with_page / len(blocks), 1) if blocks else 0.0,
        "empty_text_blocks": empty_text,
        "errors": list(parsed.errors),
    }


def _all_text_by_page(parsed: ParsedDocument) -> dict[Optional[int], str]:
    by_page: dict[Optional[int], list[str]] = {}
    for b in parsed.blocks:
        if b.text:
            by_page.setdefault(b.page_start, []).append(b.text)
    for t in parsed.tables:
        cell_text = " ".join(c.text for c in t.cells if c.text)
        if cell_text:
            by_page.setdefault(t.page_start, []).append(cell_text)
    return {k: "\n".join(v) for k, v in by_page.items()}


def _blocks_covering_line(parsed: ParsedDocument, page: int, line: int) -> list:
    hits = []
    for b in parsed.blocks:
        if b.page_start != page or b.line_start is None:
            continue
        le = b.line_end if b.line_end is not None else b.line_start
        if b.line_start <= line <= le:
            hits.append(b)
    return hits


def gold_checks(parsed: ParsedDocument, gold: GoldSpec) -> dict[str, Any]:
    checks: dict[str, Any] = {
        "caveats": [
            "must_find_tables counts tables only; it does not validate cell contents.",
            "phrase_on_correct_page is stronger evidence than phrase_anywhere.",
            "phrase_on_page_line uses reading-order lines (not PDF printer line numbers).",
        ],
        "line_numbering": parsed.line_numbering,
    }
    all_text = "\n".join(_all_text_by_page(parsed).values())
    by_page = _all_text_by_page(parsed)

    if gold.expected_pages is not None:
        checks["expected_pages"] = {
            "expected": gold.expected_pages,
            "got": parsed.pages_count,
            "pass": parsed.pages_count == gold.expected_pages,
        }

    anywhere = []
    for phrase in gold.must_find_text:
        anywhere.append({"text": phrase, "found_anywhere": phrase in all_text})
    if anywhere:
        checks["must_find_text_anywhere"] = anywhere

    on_page = []
    for item in gold.must_find_text_on_page:
        phrase = str(item.get("text") or "")
        page = item.get("page")
        page_text = by_page.get(int(page)) if page is not None else ""
        found_on_page = bool(phrase) and phrase in (page_text or "")
        found_anywhere = bool(phrase) and phrase in all_text
        on_page.append(
            {
                "text": phrase,
                "expected_page": page,
                "found_on_expected_page": found_on_page,
                "found_anywhere": found_anywhere,
                "pass": found_on_page,
            }
        )
    if on_page:
        checks["must_find_text_on_page"] = on_page

    on_line = []
    for item in gold.must_find_text_on_page_line:
        phrase = str(item.get("text") or "")
        page = item.get("page")
        line = item.get("line")
        found_anywhere = bool(phrase) and phrase in all_text
        found_on_page = bool(phrase) and page is not None and phrase in (by_page.get(int(page)) or "")
        found_on_line = False
        citation = ""
        if page is not None and line is not None:
            for b in _blocks_covering_line(parsed, int(page), int(line)):
                if phrase and phrase in (b.text or ""):
                    found_on_line = True
                    citation = b.citation(filename=parsed.filename)
                    break
                if b.content_type == "table":
                    for t in parsed.tables:
                        if t.source_locator != b.source_locator:
                            continue
                        if any(phrase in (c.text or "") for c in t.cells):
                            found_on_line = True
                            citation = t.citation(filename=parsed.filename)
                            break
                    if found_on_line:
                        break
        on_line.append(
            {
                "text": phrase,
                "expected_page": page,
                "expected_line": line,
                "found_on_expected_page_line": found_on_line,
                "found_on_expected_page": found_on_page,
                "found_anywhere": found_anywhere,
                "citation": citation,
                "pass": found_on_line,
            }
        )
    if on_line:
        checks["must_find_text_on_page_line"] = on_line

    if gold.must_find_tables is not None:
        checks["must_find_tables_count"] = {
            "expected": gold.must_find_tables,
            "got": len(parsed.tables),
            "pass": len(parsed.tables) == gold.must_find_tables,
            "note": "Count match only — cell correctness not asserted.",
        }

    if gold.notes:
        checks["gold_notes"] = gold.notes
    return checks


def _peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(rss / (1024 * 1024), 2)
    return round(rss / 1024, 2)


def worker_parse(args: argparse.Namespace) -> int:
    """One process: setup → cold convert → optional warm convert on same converter."""
    # Optional address-space cap (Galaxy-class OOM containment).
    mb_raw = os.environ.get("DOC_INTEL_PARSE_MEMORY_MB", "").strip()
    try:
        mb = int(mb_raw) if mb_raw else 0
    except ValueError:
        mb = 0
    if mb > 0:
        limit = mb * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, OSError, resource.error):
            pass

    out_path = Path(args.worker_out)
    raw_path = Path(args.worker_raw) if args.worker_raw else None
    progress_path = Path(args.worker_progress) if getattr(args, "worker_progress", None) else None
    path = Path(args.worker_input)
    document_id = args.worker_doc_id
    do_warm = bool(getattr(args, "worker_warm", False))

    timing: dict[str, Any] = {
        "setup_seconds": None,
        "cold_parse_seconds": None,
        "warm_parse_seconds": None,  # same DocumentConverter, second convert
    }
    payload: dict[str, Any] = {
        "success": False,
        "failure_kind": None,
        "timing": timing,
        "peak_rss_mb": None,
        "parsed": None,
        "env": collect_env(),
    }

    try:
        # Formats with no Docling backend -- plain JSON, YAML, SQL -- are
        # read as text. The benchmark worker used to construct a
        # DoclingParser directly, so it never saw the text path that
        # `parse_file` dispatches to, and a JSON document failed with
        # "The document backend could not parse the input".
        if is_plain_text_format(Path(path).name):
            from document_intelligence.text_parser import parse_plain_text

            parsed = parse_plain_text(
                Path(path), document_id=document_id, filename=Path(path).name
            )
            raw = None
            timing["cold_parse_seconds"] = parsed.parse_seconds
            timing["parse_seconds"] = parsed.parse_seconds
        else:
            parser = DoclingParser()
            t_setup = time.perf_counter()
            parser.setup()
            timing["setup_seconds"] = round(time.perf_counter() - t_setup, 3)

            progress_callback = None
            if progress_path is not None:
                progress_path.parent.mkdir(parents=True, exist_ok=True)
                progress_callback = make_progress_callback(progress_path)

            parsed, raw = parser.parse(
                path,
                document_id=document_id,
                keep_raw=bool(raw_path),
                progress_callback=progress_callback,
            )
            timing["cold_parse_seconds"] = parsed.parse_seconds
            # Keep field for older report readers; means cold convert only.
            timing["parse_seconds"] = parsed.parse_seconds

            if do_warm and len(parsed.errors) == 0:
                warm_parsed, _ = parser.parse(path, document_id=document_id, keep_raw=False)
                timing["warm_parse_seconds"] = warm_parsed.parse_seconds

        if raw_path is not None and raw is not None:
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

        payload["success"] = len(parsed.errors) == 0
        if not payload["success"]:
            payload["failure_kind"] = "parser_error"
        payload["parsed"] = parsed.model_dump()
        payload["peak_rss_mb"] = _peak_rss_mb()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0 if payload["success"] else 1
    except Exception as exc:  # noqa: BLE001
        payload["failure_kind"] = "exception"
        payload["parsed"] = ParsedDocument(
            document_id=document_id,
            filename=path.name,
            parser_name="docling",
            errors=[f"{type(exc).__name__}: {exc}"],
        ).model_dump()
        payload["peak_rss_mb"] = _peak_rss_mb()
        payload["traceback"] = traceback.format_exc()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return 1


def run_parse_in_worker(
    *,
    path: Path,
    document_id: str,
    work_dir: Path,
    timeout_s: int,
    warm: bool = True,
    preexec_fn=None,
    progress_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Spawn one isolated process. Cold+warm both happen inside that process when warm=True."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path = work_dir / f"{document_id}_result.json"
    raw_path = work_dir / "raw" / document_id / "docling.json"
    if out_path.exists():
        out_path.unlink()

    cmd = [
        sys.executable,
        "-m",
        "document_intelligence.run_benchmark",
        "--worker-parse",
        "--worker-input",
        str(path),
        "--worker-doc-id",
        document_id,
        "--worker-out",
        str(out_path),
        "--worker-raw",
        str(raw_path),
    ]
    if progress_path is not None:
        cmd += ["--worker-progress", str(progress_path)]
    if warm:
        cmd.append("--worker-warm")

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(PACKAGE_ROOT.parent),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env={**os.environ, "PYTHONPATH": str(PACKAGE_ROOT.parent)},
            preexec_fn=preexec_fn,
        )
        wall = round(time.perf_counter() - t0, 3)
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "failure_kind": "timeout",
            "wall_seconds": round(time.perf_counter() - t0, 3),
            "timeout_s": timeout_s,
            "parsed": None,
            "stdout": "",
            "stderr": "",
        }

    if not out_path.exists():
        return {
            "success": False,
            "failure_kind": "missing_output",
            "wall_seconds": wall,
            "exit_code": proc.returncode,
            "parsed": None,
            "stdout": (proc.stdout or "")[-4000:],
            "stderr": (proc.stderr or "")[-4000:],
        }

    try:
        payload = json.loads(out_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {
            "success": False,
            "failure_kind": "corrupt_output",
            "wall_seconds": wall,
            "exit_code": proc.returncode,
            "parsed": None,
        }

    if proc.returncode < 0:
        payload["success"] = False
        payload["failure_kind"] = f"signal_{-proc.returncode}"
    elif proc.returncode != 0 and not payload.get("failure_kind"):
        payload["failure_kind"] = "nonzero_exit"

    payload["wall_seconds"] = wall
    payload["exit_code"] = proc.returncode
    payload["raw_path"] = str(raw_path) if raw_path.exists() else None
    payload["stdout_tail"] = (proc.stdout or "")[-2000:]
    payload["stderr_tail"] = (proc.stderr or "")[-2000:]
    return payload


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Docling parse report — {report.get('run_id')}",
        "",
        f"- started: {report.get('started_at')}",
        f"- engine: docling only",
        "",
        "## Environment",
        "",
    ]
    env = report.get("env") or {}
    lines.append(
        f"- run_group: `{env.get('run_group')}` device={env.get('device')} "
        f"versions={env.get('package_versions')}"
    )
    lines.append("")

    for doc in report.get("documents") or []:
        lines.append(f"## {doc.get('filename')} (`{doc.get('document_id')}`)")
        lines.append(f"- success: {'yes' if doc.get('success') else 'no'}")
        if doc.get("failure_kind"):
            lines.append(f"- failure_kind: `{doc['failure_kind']}`")
        timing = doc.get("timing") or {}
        lines.append(
            f"- setup_s: {timing.get('setup_seconds')} | "
            f"cold_parse_s: {timing.get('cold_parse_seconds')} | "
            f"warm_parse_s: {timing.get('warm_parse_seconds')} "
            f"(warm = 2nd convert on same DocumentConverter in one worker)"
        )
        lines.append(f"- peak_rss_mb: {doc.get('peak_rss_mb')}")
        m = doc.get("metrics") or {}
        lines.append(
            f"- pages: {m.get('pages_detected')} | blocks: {m.get('blocks_count')} | "
            f"tables: {m.get('tables_count')} | headings: {m.get('headings_count')} | "
            f"page_coverage: {m.get('blocks_with_page_pct')}%"
        )
        if m.get("errors"):
            lines.append(f"- errors: {m['errors']}")
        gc = doc.get("gold_checks") or {}
        if gc.get("must_find_text_on_page_line"):
            for row in gc["must_find_text_on_page_line"]:
                lines.append(
                    f"- on-page-line `{row['text']}` @ p{row['expected_page']} "
                    f"l.{row['expected_line']}: "
                    f"{'PASS' if row['pass'] else 'FAIL'} "
                    f"(citation={row.get('citation')!r}, anywhere={row['found_anywhere']})"
                )
        if gc.get("must_find_text_on_page"):
            for row in gc["must_find_text_on_page"]:
                lines.append(
                    f"- on-page `{row['text']}` @ p{row['expected_page']}: "
                    f"{'PASS' if row['pass'] else 'FAIL'} (anywhere={row['found_anywhere']})"
                )
        if gc.get("must_find_text_anywhere"):
            for row in gc["must_find_text_anywhere"]:
                lines.append(
                    f"- anywhere `{row['text']}`: "
                    f"{'PASS' if row['found_anywhere'] else 'FAIL'}"
                )
        if gc.get("must_find_tables_count"):
            t = gc["must_find_tables_count"]
            lines.append(
                f"- table count: expected={t['expected']} got={t['got']} "
                f"{'PASS' if t['pass'] else 'FAIL'} — {t['note']}"
            )
        for c in gc.get("caveats") or []:
            lines.append(f"- caveat: {c}")
        if doc.get("manual_notes"):
            lines.append(f"- manual notes: {doc['manual_notes']}")
        if doc.get("raw_path"):
            lines.append(f"- native Docling JSON: `{doc['raw_path']}`")
        lines.append("")

    lines.extend(
        [
            "## Notes",
            "",
            "Docling-only. Quality claims need a gold label or manual note.",
            "Table count ≠ cell correctness. Phrase on correct page > phrase anywhere.",
            "Compare runs only within the same `run_group` (cpu vs cuda).",
            "",
        ]
    )
    return "\n".join(lines)


def load_manifest(path: Path) -> list[ManifestEntry]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [ManifestEntry.model_validate(row) for row in data]


def _result_row(
    *,
    entry: ManifestEntry,
    path: Path,
    result: dict[str, Any],
) -> dict[str, Any]:
    parsed_obj = None
    metrics: dict[str, Any] = {}
    checks: dict[str, Any] = {}
    if result.get("parsed"):
        parsed_obj = ParsedDocument.model_validate(result["parsed"])
        metrics = auto_metrics(parsed_obj)
        checks = gold_checks(parsed_obj, entry.gold)

    timing = result.get("timing") or {}
    return {
        "document_id": entry.id,
        "filename": path.name,
        "path": str(path),
        "tags": entry.tags,
        "success": bool(result.get("success")),
        "failure_kind": result.get("failure_kind"),
        "timing": {
            "setup_seconds": timing.get("setup_seconds"),
            "cold_parse_seconds": timing.get("cold_parse_seconds") or timing.get("parse_seconds"),
            "warm_parse_seconds": timing.get("warm_parse_seconds"),
            "wall_seconds": result.get("wall_seconds"),
            "warm_means": "second_convert_same_DocumentConverter",
        },
        "peak_rss_mb": result.get("peak_rss_mb"),
        "metrics": metrics,
        "gold_checks": checks,
        "manual_notes": entry.gold.notes,
        "raw_path": result.get("raw_path"),
        "block_order": (parsed_obj.block_order if parsed_obj else None),
        "normalized": parsed_obj.model_dump() if parsed_obj else None,
        "exit_code": result.get("exit_code"),
        "stderr_tail": result.get("stderr_tail"),
    }


def _write_report(run_dir: Path, run_id: str, report: dict[str, Any]) -> Path:
    json_path = run_dir / f"{run_id}.json"
    md_path = run_dir / f"{run_id}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path


def _write_doc_result(run_dir: Path, row: dict[str, Any]) -> Path:
    """Persist one document immediately so a stuck later PDF cannot erase earlier wins."""
    per_dir = run_dir / "per_doc"
    per_dir.mkdir(parents=True, exist_ok=True)
    doc_id = str(row.get("document_id") or "unknown")
    path = per_dir / f"{doc_id}.json"
    path.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def run_benchmark(
    *,
    manifest_path: Path,
    out_dir: Path,
    timeout_s: int,
    warm: bool,
    base_dir: Optional[Path] = None,
) -> Path:
    base = base_dir or manifest_path.parent
    started = datetime.now(timezone.utc)
    run_id = started.strftime("docling_%Y_%m_%d_%H%M")
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    entries = load_manifest(manifest_path)
    documents_out: list[dict[str, Any]] = []
    env = collect_env()

    report: dict[str, Any] = {
        "run_id": run_id,
        "started_at": started.isoformat(),
        "finished_at": None,
        "status": "in_progress",
        "engine": "docling",
        "manifest": str(manifest_path),
        "timeout_s": timeout_s,
        "warm_enabled": warm,
        "warm_definition": "second convert() on the same DocumentConverter inside one worker process",
        "env": env,
        "documents": documents_out,
        "completed_count": 0,
        "total_count": len(entries),
    }
    # Empty skeleton so the run dir is discoverable before the first doc finishes
    json_path = _write_report(run_dir, run_id, report)
    print(f"run_dir={run_dir} (incremental per_doc/ + aggregate rewrite after each doc)", flush=True)

    for entry in entries:
        path = Path(entry.path)
        if not path.is_absolute():
            path = (base / path).resolve()

        if not path.exists():
            row = {
                "document_id": entry.id,
                "filename": path.name,
                "path": str(path),
                "tags": entry.tags,
                "success": False,
                "failure_kind": "missing_input",
                "metrics": {},
                "gold_checks": {},
                "manual_notes": entry.gold.notes,
            }
        else:
            result = run_parse_in_worker(
                path=path,
                document_id=entry.id,
                work_dir=run_dir / "work",
                timeout_s=timeout_s,
                warm=warm,
            )
            if result.get("env"):
                env = result["env"]
                report["env"] = env
            row = _result_row(entry=entry, path=path, result=result)

        documents_out.append(row)
        per_path = _write_doc_result(run_dir, row)
        report["completed_count"] = len(documents_out)
        report["documents"] = documents_out
        report["status"] = "in_progress"
        json_path = _write_report(run_dir, run_id, report)
        status = "ok" if row.get("success") else f"fail:{row.get('failure_kind')}"
        print(
            f"[{len(documents_out)}/{len(entries)}] {entry.id}: {status} → {per_path.name}",
            flush=True,
        )

    report["status"] = "complete"
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    json_path = _write_report(run_dir, run_id, report)
    return json_path


def run_single(
    *,
    input_path: Path,
    out_dir: Path,
    timeout_s: int,
    warm: bool,
    document_id: Optional[str] = None,
) -> Path:
    """One-file Docling parse via the same worker + report path."""
    doc_id = document_id or input_path.stem
    manifest_path = out_dir / f"_single_{doc_id}_manifest.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            [
                {
                    "id": doc_id,
                    "path": str(input_path.resolve()),
                    "type": input_path.suffix.lstrip(".") or "pdf",
                    "tags": ["adhoc"],
                    "gold": {},
                }
            ]
        ),
        encoding="utf-8",
    )
    return run_benchmark(
        manifest_path=manifest_path,
        out_dir=out_dir,
        timeout_s=timeout_s,
        warm=warm,
        base_dir=input_path.parent,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Docling document parse / corpus report")
    p.add_argument("--manifest", type=Path, help="Corpus manifest JSON")
    p.add_argument("--input", type=Path, help="Single file (no manifest)")
    p.add_argument("--out", type=Path, default=PACKAGE_ROOT / "reports")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    p.add_argument("--no-warm", action="store_true")
    p.add_argument("--base-dir", type=Path, default=None)
    p.add_argument("--doc-id", type=str, default=None)

    p.add_argument("--worker-parse", action="store_true")
    p.add_argument("--worker-input", type=Path)
    p.add_argument("--worker-doc-id", type=str)
    p.add_argument("--worker-out", type=Path)
    p.add_argument("--worker-raw", type=Path)
    p.add_argument(
        "--worker-progress",
        type=Path,
        help="Publish page/enrichment progress JSON here while converting",
    )
    p.add_argument(
        "--worker-warm",
        action="store_true",
        help="Second convert() on the same DocumentConverter in this worker",
    )
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.worker_parse:
        return worker_parse(args)
    warm = not args.no_warm
    if args.input:
        path = run_single(
            input_path=args.input,
            out_dir=args.out,
            timeout_s=args.timeout,
            warm=warm,
            document_id=args.doc_id,
        )
        print(path)
        return 0
    if not args.manifest:
        print("Provide --manifest or --input", file=sys.stderr)
        return 2
    path = run_benchmark(
        manifest_path=args.manifest,
        out_dir=args.out,
        timeout_s=args.timeout,
        warm=warm,
        base_dir=args.base_dir,
    )
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
