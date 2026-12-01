"""
KB Run Logger Utility
=====================
Creates a dedicated, named Python logger that always writes to
backend/KB_run_logs.txt with DEBUG granularity.

Two modes:
  1. API container (inline/dev mode)  → writes directly to KB_run_logs.txt
  2. Celery worker container          → also publishes log lines to a Redis list
     so the API container can pull them and append to KB_run_logs.txt via /kb/logs

Additionally, ``KBRunLog`` writes a **per-run** file:
    backend/KB_run_logs_<run_id>.txt
that contains only log lines for that specific run, in a human-readable
narrative format with section headers, stat lines, and progress bars.

Usage
-----
    from knowledge_base.kb_logger import get_kb_run_logger, close_kb_run_logger
    from knowledge_base.kb_logger import KBRunLog, get_kb_run_log, close_kb_run_log

    # Legacy: Python logger (unchanged)
    kb_log = get_kb_run_logger(company_code="MAVEN", run_id="conn40")
    kb_log.info("something happened")
    close_kb_run_logger(kb_log)   # call in finally block

    # New: structured per-run narrative log
    run_log = get_kb_run_log(run_id="run_abc123", company_code="MAVEN", connection_id=40)
    run_log.section("SEGMENT A — SCHEMA PROFILING")
    run_log.stat("Tables found", 12)
    run_log.progress(50, 100, "embedding")
    close_kb_run_log("run_abc123")

Design
------
• Uses a named child logger ("kb_run.<company_code>") — NOT the root logger.
• Sets both the handler AND the logger to DEBUG explicitly.
• propagate=False so root-logger WARNING level can NEVER silence messages.
• RedisLogHandler optionally mirrors every line to Redis list
  "kb_run_logs:<company_code>" (TTL 24 h) for cross-container visibility.
• KBRunLog is stored in a process-level registry keyed by run_id so it can
  be retrieved from any module without passing it through state or arguments.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# Resolve log file path relative to this file → backend/KB_run_logs.txt
_BACKEND_DIR = Path(__file__).parent.parent
LOG_FILE_PATH: Path = _BACKEND_DIR / "KB_run_logs.txt"

_REDIS_LIST_PREFIX = "kb_run_logs:"
_REDIS_TTL = 86_400  # 24 hours

_FMT = logging.Formatter(
    "%(asctime)s [%(name)s] %(levelname)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# ──────────────────────────────────────────────────────────────────────────────
# Process-level registry: run_id → KBRunLog
# Thread-safe; lightweight (just a dict + lock).
# ──────────────────────────────────────────────────────────────────────────────
_registry: Dict[str, "KBRunLog"] = {}
_registry_lock = threading.Lock()

_SAMPLE_LOGGER = logging.getLogger("knowledge_base.field_samples")


def _is_filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    if isinstance(value, (list, dict, tuple, set)) and not value:
        return False
    return True


def _short_field(value: Any, width: int = 140) -> str:
    if value is None:
        return "null"
    if isinstance(value, (list, dict)):
        text = json.dumps(value, default=str, ensure_ascii=False)
    else:
        text = str(value).replace("\n", " ").strip()
    if not text:
        return "empty"
    if len(text) <= width:
        return text
    return text[: width - 3] + "..."


# ──────────────────────────────────────────────────────────────────────────────
# KBRunLog — structured per-run narrative logger
# ──────────────────────────────────────────────────────────────────────────────

class KBRunLog:
    """
    Writes human-readable, narrative log lines to:
      1. backend/KB_run_logs_<run_id>.txt  (per-run file, Option A)
      2. backend/KB_run_logs.txt           (global append-only file, via kb_log)

    All writes are thread-safe (GIL + file I/O atomicity is sufficient here).
    """

    # Width of the full-width separator lines
    _WIDTH = 100

    def __init__(
        self,
        run_id: str,
        company_code: str,
        connection_id: int,
        kb_log: Optional[logging.Logger] = None,
        skip_header: bool = False,
    ) -> None:
        self.run_id = run_id
        self.company_code = company_code
        self.connection_id = connection_id
        self._kb_log = kb_log  # standard Python logger (may be None in worker)

        # Per-run file
        self._run_file_path: Path = _BACKEND_DIR / f"KB_run_logs_{run_id}.txt"
        self._file_handle = open(str(self._run_file_path), "a", encoding="utf-8", buffering=1)

        self._started_at = datetime.now(tz=timezone.utc)
        if not skip_header:
            self._write_header()

    # ── internal helpers ──────────────────────────────────────────────────────

    def _ts(self) -> str:
        return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    def _write(self, line: str) -> None:
        """Write a single line to the per-run file and optionally to kb_log."""
        try:
            self._file_handle.write(line + "\n")
        except Exception:
            pass
        if self._kb_log:
            try:
                self._kb_log.info(line)
            except Exception:
                pass

    def _write_header(self) -> None:
        self._write("═" * self._WIDTH)
        self._write(f"  KB PIPELINE RUN LOG")
        self._write(f"  run_id       : {self.run_id}")
        self._write(f"  company_code : {self.company_code}")
        self._write(f"  connection_id: {self.connection_id}")
        self._write(f"  started_at   : {self._ts()}")
        self._write("═" * self._WIDTH)
        self._write("")

    # ── public API ────────────────────────────────────────────────────────────

    def section(self, title: str) -> None:
        """Print a major section header.
        Example:
            ══════════════════ SEGMENT A — SCHEMA PROFILING ══════════════════
        """
        self._write("")
        side = max(0, (self._WIDTH - len(title) - 2) // 2)
        self._write("═" * side + f" {title} " + "═" * side)
        self._write(f"  {self._ts()}")
        self._write("")

    def banner(self, text: str, char: str = "─") -> None:
        """Print a sub-section divider line."""
        self._write(char * self._WIDTH)
        self._write(f"  {text}")
        self._write(char * self._WIDTH)

    def stat(self, label: str, value: Any, indent: int = 2) -> None:
        """Print a key-value stat line aligned at column 50.
        Example:
              Tables found .......................... 12
        """
        pad = " " * indent
        dots = "." * max(1, 50 - indent - len(str(label)))
        self._write(f"{pad}{label} {dots} {value}")

    def info(self, message: str, indent: int = 2) -> None:
        """Print a plain informational line."""
        self._write(" " * indent + message)

    def warning(self, message: str) -> None:
        """Print a warning line."""
        self._write(f"  ⚠  WARNING: {message}")

    def error(self, message: str) -> None:
        """Print an error line."""
        self._write(f"  ✖  ERROR: {message}")

    def ok(self, message: str) -> None:
        """Print a success line."""
        self._write(f"  ✔  {message}")

    def record_list(
        self,
        title: str,
        items: List[Any],
        max_shown: int = 50,
        indent: int = 4,
    ) -> None:
        """Print a numbered list of items, capped at max_shown.
        Example:
            Tables detected (12 total):
              1. orders
              2. customers
              ...
        """
        total = len(items)
        shown = min(total, max_shown)
        self._write(f"  {title} ({total} total):")
        for i, item in enumerate(items[:shown], start=1):
            self._write(" " * indent + f"{i:3d}. {item}")
        if total > shown:
            self._write(" " * indent + f"... and {total - shown} more")

    def field_samples(
        self,
        kind: str,
        records: List[Dict[str, Any]],
        fields: List[str],
        *,
        name_key: str = "rule_name",
        max_samples: int = 5,
        value_width: int = 140,
    ) -> None:
        """Log fill-rates plus up to ``max_samples`` records for a kind.

        Used to verify final-review / staging fields are populated (not null).
        When a field contract exists for ``kind``, required/optional/n/a are labeled.
        """
        from knowledge_base.governance.record_field_contract import (
            audit_records,
            field_applicability,
            get_contract,
        )

        total = len(records)
        self._write(f"  {kind} — {total} record(s)")
        if total == 0:
            self.info("(none)", indent=4)
            return

        contract = get_contract(kind)
        for field in fields:
            applicability = field_applicability(kind, field) if contract else "unspecified"
            if applicability == "not_applicable":
                self.stat(f"{kind}.{field}", "n/a")
                continue
            filled = sum(1 for rec in records if _is_filled(rec.get(field)))
            suffix = f" ({applicability})" if applicability in ("required", "optional") else ""
            self.stat(f"{kind}.{field} filled", f"{filled}/{total}{suffix}")

        if contract:
            audit = audit_records(kind, records, name_key=name_key)
            self.stat(f"{kind} required-field pass", f"{audit['passed']}/{audit['total']}")
            if audit["violators"]:
                self.warning(f"{kind}: {audit['failed']} record(s) missing required fields")
                for v in audit["violators"]:
                    self._write(f"       required missing in {v['name']}: {', '.join(v['missing'])}")

        self._write(f"  {kind} samples (up to {max_samples}):")
        for i, rec in enumerate(records[:max_samples], start=1):
            name = (
                rec.get(name_key)
                or rec.get("record_key")
                or rec.get("table_name")
                or rec.get("rule_name")
                or f"#{i}"
            )
            self._write(f"    {i}. {name}")
            for field in fields:
                self._write(f"       {field}: {_short_field(rec.get(field), value_width)}")

    def contract_audit(self, audit: Dict[str, Any]) -> None:
        """Log a full per-record required-field audit (all violators, not samples)."""
        self.banner("Required-field contract audit")
        self.stat("Records audited", audit.get("total", 0))
        self.stat("Required-field pass", f"{audit.get('passed', 0)}/{audit.get('total', 0)}")
        self.stat("Identity-field failures (quarantine)", audit.get("identity_failed", 0))
        by_kind = audit.get("by_kind") or {}
        for kind in sorted(by_kind):
            item = by_kind[kind]
            self.stat(f"  {kind} pass", f"{item.get('passed', 0)}/{item.get('total', 0)}")
            for v in item.get("violators") or []:
                self._write(f"       {kind} {v.get('name')}: missing {', '.join(v.get('missing') or [])}")
        if audit.get("identity_violators"):
            self.warning("Identity-field violators will not be promoted")
            for v in audit["identity_violators"]:
                self._write(
                    f"       {v.get('kind')} {v.get('name')}: missing {', '.join(v.get('missing') or [])}"
                )

    def progress(
        self,
        done: int,
        total: int,
        phase: str = "",
        bar_width: int = 40,
    ) -> None:
        """Print a visual ASCII progress bar.
        Example:
              [████████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░] 300/500 (60%) — embedding
        """
        if total <= 0:
            pct = 0
        else:
            pct = min(100, int(done * 100 / total))
        filled = int(bar_width * pct / 100)
        bar = "█" * filled + "░" * (bar_width - filled)
        phase_str = f" — {phase}" if phase else ""
        self._write(f"  [{bar}] {done}/{total} ({pct}%){phase_str}")

    def upsert_progress(
        self,
        batch_n: int,
        total_batches: int,
        completed: int,
        failed: int,
        phase: str = "",
    ) -> None:
        """Print per-batch upsert progress."""
        total_items = completed + failed
        self.progress(completed, total_items or 1, phase)
        self._write(
            f"    batch {batch_n}/{total_batches}"
            f"  |  completed={completed}"
            f"  |  failed={failed}"
            f"  |  phase={phase}"
        )

    def table(self, headers: List[str], rows: List[List[Any]]) -> None:
        """Print a simple plain-text table."""
        col_widths = [len(h) for h in headers]
        for row in rows:
            for i, cell in enumerate(row):
                if i < len(col_widths):
                    col_widths[i] = max(col_widths[i], len(str(cell)))
        sep = "  +-" + "-+-".join("-" * w for w in col_widths) + "-+"
        header_line = "  | " + " | ".join(h.ljust(col_widths[i]) for i, h in enumerate(headers)) + " |"
        self._write(sep)
        self._write(header_line)
        self._write(sep)
        for row in rows:
            row_line = "  | " + " | ".join(str(cell).ljust(col_widths[i]) if i < len(col_widths) else str(cell) for i, cell in enumerate(row)) + " |"
            self._write(row_line)
        self._write(sep)

    def blank(self) -> None:
        self._write("")

    def close(self) -> None:
        """Flush and close the per-run file handle."""
        elapsed = (datetime.now(tz=timezone.utc) - self._started_at).total_seconds()
        self._write("")
        self._write("═" * self._WIDTH)
        self._write(f"  RUN LOG CLOSED  —  total elapsed: {elapsed:.1f}s")
        self._write(f"  log file: {self._run_file_path}")
        self._write("═" * self._WIDTH)
        try:
            self._file_handle.flush()
            self._file_handle.close()
        except Exception:
            pass


# ──────────────────────────────────────────────────────────────────────────────
# Registry accessors
# ──────────────────────────────────────────────────────────────────────────────

def get_kb_run_log(
    run_id: str,
    company_code: str = "unknown",
    connection_id: int = 0,
    kb_log: Optional[logging.Logger] = None,
) -> KBRunLog:
    """
    Create (or retrieve existing) ``KBRunLog`` for this run_id.

    If no ``kb_log`` is supplied, tries to look up the existing logger named
    ``kb_run.<company_code>`` so the run log can mirror to the global file.
    """
    with _registry_lock:
        if run_id in _registry:
            return _registry[run_id]
        # Try to find an already-attached kb_run logger
        if kb_log is None:
            existing = logging.getLogger(f"kb_run.{company_code}")
            if existing.handlers:
                kb_log = existing
        run_log = KBRunLog(
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            kb_log=kb_log,
        )
        _registry[run_id] = run_log
        return run_log


def close_kb_run_log(run_id: str) -> None:
    """Close and remove the KBRunLog for this run_id from the registry."""
    with _registry_lock:
        run_log = _registry.pop(run_id, None)
    if run_log is not None:
        try:
            run_log.close()
        except Exception:
            pass


def reopen_kb_run_log(
    run_id: str,
    company_code: str = "",
    connection_id: int = 0,
) -> Optional[KBRunLog]:
    """Append to an existing per-run log file after the registry entry was closed.

    Does not rewrite the header. Used by the vector-outbox drain so Qdrant
    completion can be recorded after Segment C closes the log.
    """
    existing = get_existing_kb_run_log(run_id)
    if existing is not None:
        return existing
    with _registry_lock:
        if run_id in _registry:
            return _registry[run_id]
        run_log = KBRunLog(
            run_id=run_id,
            company_code=company_code or "unknown",
            connection_id=connection_id,
            skip_header=True,
        )
        _registry[run_id] = run_log
        return run_log


def get_existing_kb_run_log(run_id: str) -> Optional[KBRunLog]:
    """Return an existing KBRunLog by run_id, or None if not found."""
    with _registry_lock:
        return _registry.get(run_id)


def log_field_samples(
    *,
    run_id: str,
    kind: str,
    records: List[Dict[str, Any]],
    fields: List[str],
    name_key: str = "rule_name",
    max_samples: int = 5,
    run_log: Optional[KBRunLog] = None,
) -> None:
    """Write fill-rates + samples to the per-run narrative log and Docker logs."""
    if run_log is None:
        run_log = get_existing_kb_run_log(run_id)
    if run_log is not None:
        try:
            run_log.field_samples(kind, records, fields, name_key=name_key, max_samples=max_samples)
        except Exception:
            _SAMPLE_LOGGER.debug("field_samples narrative write failed", exc_info=True)

    total = len(records)
    fill = {field: sum(1 for rec in records if _is_filled(rec.get(field))) for field in fields}
    fill_txt = " ".join(f"{field}={fill[field]}/{total}" for field in fields)
    _SAMPLE_LOGGER.info("[KB-FIELD-SAMPLE] run=%s kind=%s n=%s %s", run_id, kind, total, fill_txt)
    for i, rec in enumerate(records[:max_samples], start=1):
        name = rec.get(name_key) or rec.get("record_key") or rec.get("table_name") or f"#{i}"
        payload = {field: rec.get(field) for field in fields}
        _SAMPLE_LOGGER.info(
            "[KB-FIELD-SAMPLE] run=%s kind=%s sample=%s/%s name=%s fields=%s",
            run_id,
            kind,
            i,
            min(total, max_samples),
            name,
            json.dumps(payload, default=str, ensure_ascii=False)[:2000],
        )


# ──────────────────────────────────────────────────────────────────────────────
# Legacy Python logger support (unchanged from original)
# ──────────────────────────────────────────────────────────────────────────────

class _RedisLogHandler(logging.Handler):
    """Mirror each log line to a Redis list for cross-container visibility."""

    def __init__(self, redis_client: Any, company_code: str) -> None:
        super().__init__(level=logging.DEBUG)
        self.redis_client = redis_client
        self.list_key = f"{_REDIS_LIST_PREFIX}{company_code}"
        self.setFormatter(_FMT)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            import asyncio
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                asyncio.ensure_future(self._async_push(line))
        except Exception:
            pass  # Never let logging raise

    async def _async_push(self, line: str) -> None:
        try:
            async with self.redis_client.pipeline(transaction=False) as pipe:
                pipe.rpush(self.list_key, line)
                pipe.expire(self.list_key, _REDIS_TTL)
                await pipe.execute()
        except Exception:
            pass


def get_kb_run_logger(
    company_code: str = "unknown",
    run_id: str = "",
    redis_client: Optional[Any] = None,
) -> logging.Logger:
    """
    Return a logger that writes DEBUG+ messages to KB_run_logs.txt.

    Optionally also publishes to Redis (pass redis_client) for cross-container
    visibility when running inside a Celery worker container.
    """
    logger_name = f"kb_run.{company_code}"
    kb_log = logging.getLogger(logger_name)

    # Remove stale handlers from any previous run in the same process
    for h in list(kb_log.handlers):
        try:
            h.flush()
            h.close()
        except Exception:
            pass
        kb_log.removeHandler(h)

    # Always write to the local file
    fh = logging.FileHandler(str(LOG_FILE_PATH), mode="a", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(_FMT)
    kb_log.addHandler(fh)

    # Also mirror to Redis when a client is provided (Celery worker path)
    if redis_client is not None:
        rh = _RedisLogHandler(redis_client, company_code)
        kb_log.addHandler(rh)

    kb_log.setLevel(logging.DEBUG)
    kb_log.propagate = False  # ← critical: bypass root-logger WARNING filter

    tag = f"company={company_code}" + (f"  run_id={run_id}" if run_id else "")
    kb_log.info("=" * 80)
    kb_log.info(
        "KB RUN LOGGER ATTACHED  %s  pid=%s  log_file=%s  redis=%s",
        tag, os.getpid(), LOG_FILE_PATH, "yes" if redis_client else "no",
    )
    kb_log.info("=" * 80)

    return kb_log


def close_kb_run_logger(kb_log: logging.Logger) -> None:
    """
    Flush + close all handlers and remove them.
    Call this in a `finally` block at the end of every pipeline run.
    """
    kb_log.info("=" * 80)
    kb_log.info("KB RUN LOGGER DETACHED  logger=%s", kb_log.name)
    kb_log.info("=" * 80)

    for h in list(kb_log.handlers):
        try:
            h.flush()
            h.close()
        except Exception:
            pass
        kb_log.removeHandler(h)


async def flush_redis_logs_to_file(
    redis_client: Any,
    company_code: str,
) -> int:
    """
    Pull all log lines published by the worker from Redis and append them
    to KB_run_logs.txt on this (API) container.

    Returns the number of lines written.
    """
    list_key = f"{_REDIS_LIST_PREFIX}{company_code}"
    try:
        raw_lines = await redis_client.lrange(list_key, 0, -1)
    except Exception:
        return 0

    if not raw_lines:
        return 0

    lines = [
        (r.decode("utf-8") if isinstance(r, bytes) else r)
        for r in raw_lines
    ]

    try:
        with open(str(LOG_FILE_PATH), "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        return 0

    return len(lines)
