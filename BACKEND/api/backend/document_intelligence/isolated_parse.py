"""Isolated Docling parse: subprocess + timeout + optional RSS/CPU caps.

Reuses run_benchmark.run_parse_in_worker so Galaxy-class OOMs cannot take down
the Celery/API process. Timeout and OOM become failed ingest jobs (retryable).

Env (aliases accepted):
  DOC_INTEL_PARSE_TIMEOUT_S / DOC_INTEL_PARSE_TIMEOUT_SECONDS
  DOC_INTEL_PARSE_MEMORY_MB
  DOC_INTEL_PARSE_CPU_SECONDS  (optional RLIMIT_CPU)
"""
from __future__ import annotations

import os
import resource
import sys
from pathlib import Path
from typing import Any, Optional

from document_intelligence.models import ParsedDocument
from document_intelligence.observability import normalize_failure_kind


class ParseIsolationError(RuntimeError):
    """Parse failed in the isolated worker (timeout, OOM, or hard failure)."""

    def __init__(self, kind: str, message: str, *, meta: Optional[dict[str, Any]] = None):
        self.kind = kind  # public failure_kind
        self.meta = meta or {}
        super().__init__(f"{kind}: {message}")


def _env_int(*names: str, default: int = 0) -> int:
    for name in names:
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            return int(raw)
        except ValueError:
            continue
    return default


def _parse_timeout_s() -> int:
    return _env_int(
        "DOC_INTEL_PARSE_TIMEOUT_S",
        "DOC_INTEL_PARSE_TIMEOUT_SECONDS",
        default=7200,
    )


def _parse_memory_mb() -> int:
    return _env_int("DOC_INTEL_PARSE_MEMORY_MB", default=0)  # 0 = no AS limit


def _parse_cpu_seconds() -> int:
    return _env_int("DOC_INTEL_PARSE_CPU_SECONDS", default=0)  # 0 = no CPU limit


def _apply_resource_limits() -> None:
    """Optional hard caps. Note: RLIMIT_AS breaks Torch (SIGABRT on VA maps).

    Prefer Docker ``mem_limit`` for the worker. Leave MEMORY_MB=0 unless you
    intentionally need an address-space ceiling on a non-Torch parser.
    """
    mb = _parse_memory_mb()
    if mb > 0:
        limit = mb * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, resource.error, OSError):
            pass
    cpu_s = _parse_cpu_seconds()
    if cpu_s > 0:
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        except (ValueError, resource.error, OSError):
            pass


def _worker_error_detail(result: dict[str, Any]) -> str:
    """Prefer structured worker errors over empty stderr (ImportError writes to JSON)."""
    parsed = result.get("parsed")
    if isinstance(parsed, dict):
        errs = parsed.get("errors") or []
        if errs:
            return "; ".join(str(e) for e in errs)[:500]
    tb = result.get("traceback")
    if isinstance(tb, str) and tb.strip():
        # Last non-empty line of traceback is usually the exception.
        lines = [ln.strip() for ln in tb.strip().splitlines() if ln.strip()]
        if lines:
            return lines[-1][:500]
    for key in ("stderr_tail", "stderr", "stdout_tail"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:500]
    raw_kind = result.get("failure_kind")
    return f"parse failed ({raw_kind or 'unknown'})"


def parse_document_isolated(
    path: Path,
    *,
    document_id: str,
    work_dir: Path,
    timeout_s: Optional[int] = None,
    keep_raw: bool = True,
    progress_path: Optional[Path] = None,
) -> tuple[ParsedDocument, Optional[dict[str, Any]], dict[str, Any]]:
    """Run Docling in a child process. Raises ParseIsolationError on timeout/OOM."""
    from document_intelligence.run_benchmark import run_parse_in_worker

    timeout = timeout_s if timeout_s is not None else _parse_timeout_s()
    mem_mb = _parse_memory_mb()
    cpu_s = _parse_cpu_seconds()
    # Child re-reads env for limits via preexec; keep names the child expects.
    if mem_mb > 0:
        os.environ.setdefault("DOC_INTEL_PARSE_MEMORY_MB", str(mem_mb))
    if cpu_s > 0:
        os.environ.setdefault("DOC_INTEL_PARSE_CPU_SECONDS", str(cpu_s))

    use_limits = mem_mb > 0 or cpu_s > 0
    result = run_parse_in_worker(
        path=path,
        document_id=document_id,
        work_dir=work_dir,
        timeout_s=timeout,
        warm=False,
        preexec_fn=_apply_resource_limits if use_limits else None,
        progress_path=progress_path,
    )

    raw_kind = result.get("failure_kind")
    public_kind = normalize_failure_kind(raw_kind)
    meta: dict[str, Any] = {
        "parse_isolation": True,
        "parse_timeout_s": timeout,
        "parse_memory_mb": mem_mb or None,
        "parse_cpu_seconds": cpu_s or None,
        "peak_rss_mb": result.get("peak_rss_mb"),
        "failure_kind": public_kind,
        "failure_kind_raw": raw_kind,
        "exit_code": result.get("exit_code"),
        "wall_seconds": result.get("wall_seconds"),
        "cpu_seconds": result.get("cpu_seconds"),
    }
    if isinstance(result.get("timing"), dict):
        # Never put absolute paths from worker timing into job metadata.
        safe_timing = {
            k: v
            for k, v in result["timing"].items()
            if not (isinstance(v, str) and len(v) > 1 and v[0] == "/")
            and not str(k).endswith("_path")
        }
        meta["worker_timing"] = safe_timing

    exit_code = result.get("exit_code")
    if raw_kind == "timeout" or public_kind == "timeout":
        raise ParseIsolationError(
            "timeout",
            f"Docling exceeded {timeout}s",
            meta=meta,
        )
    if exit_code is not None and exit_code < 0:
        sig = -int(exit_code)
        raise ParseIsolationError(
            "oom_or_killed",
            f"Docling worker killed by signal {sig}",
            meta={**meta, "failure_kind": "oom_or_killed", "signal": sig},
        )
    if not result.get("success"):
        kind = public_kind or "parser_process_error"
        if raw_kind in ("missing_output", "corrupt_output"):
            kind = "invalid_parser_output"
        detail = _worker_error_detail(result)
        raise ParseIsolationError(
            kind,
            detail,
            meta={**meta, "failure_kind": kind, "error_detail": detail[:500]},
        )

    parsed_raw = result.get("parsed")
    if not parsed_raw:
        raise ParseIsolationError(
            "invalid_parser_output",
            "worker returned no parsed document",
            meta={**meta, "failure_kind": "invalid_parser_output"},
        )

    parsed = ParsedDocument.model_validate(parsed_raw)
    raw_path = result.get("raw_path")
    raw: Optional[dict[str, Any]] = None
    if keep_raw and raw_path and Path(raw_path).exists():
        import json

        raw = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    return parsed, raw, meta
