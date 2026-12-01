"""Structured step tracing for MetaKB sync runs (metakb_logs.txt)."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from metakb.errors import sanitize_error_message
from metakb.settings import METAKB_STEP_LOG_ENABLED, METAKB_STEP_LOG_FILE
from metakb.storage.platform_db_lock import platform_db_errno

_write_lock = asyncio.Lock()
_current_trace: ContextVar[MetaKBRunTrace | None] = ContextVar(
    "metakb_run_trace",
    default=None,
)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_log_path() -> Path:
    configured = str(METAKB_STEP_LOG_FILE or "").strip()
    if configured:
        return Path(configured)
    return Path("metakb_logs.txt")


def _format_fields(**fields: Any) -> str:
    parts: list[str] = []
    for key in sorted(fields):
        value = fields[key]
        if value is None:
            continue
        text = str(value).replace("\n", " ").strip()
        if not text:
            continue
        parts.append(f"{key}={text}")
    return " ".join(parts)


async def write_metakb_log(event: str, *, step: str | None = None, **fields: Any) -> None:
    """Append one line to the MetaKB step log file."""
    if not METAKB_STEP_LOG_ENABLED:
        return

    line_fields = dict(fields)
    if step is not None:
        line_fields["step"] = step
    extras = _format_fields(**line_fields)
    line = f"{_utcnow_iso()} event={event}"
    if extras:
        line = f"{line} {extras}"
    line = f"{line}\n"

    path = _resolve_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    async with _write_lock:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)


class MetaKBRunTrace:
    """Tracks one MetaKB run/outbox flow with per-step and total latency."""

    def __init__(self, trace_id: str, **base_context: Any) -> None:
        self.trace_id = trace_id
        self.base_context = base_context
        self._started_at = time.perf_counter()

    def _context(self, **fields: Any) -> dict[str, Any]:
        merged = dict(self.base_context)
        merged.update(fields)
        merged.setdefault("trace_id", self.trace_id)
        return merged

    async def log(self, event: str, *, step: str | None = None, **fields: Any) -> None:
        await write_metakb_log(event, step=step, **self._context(**fields))

    @asynccontextmanager
    async def step(self, step_name: str, **fields: Any) -> AsyncIterator[None]:
        ctx = self._context(**fields)
        await write_metakb_log("BEGIN", step=step_name, **ctx)
        started = time.perf_counter()
        status = "ok"
        error_type: str | None = None
        error_safe: str | None = None
        mysql_errno: int | None = None
        try:
            yield
        except Exception as exc:
            status = "failed"
            error_type = type(exc).__name__
            error_safe = sanitize_error_message(str(exc))
            mysql_errno = platform_db_errno(exc)
            raise
        finally:
            latency_ms = (time.perf_counter() - started) * 1000
            end_fields = {
                **ctx,
                "status": status,
                "latency_ms": f"{latency_ms:.1f}",
            }
            if error_type:
                end_fields["error_type"] = error_type
            if error_safe:
                end_fields["error_safe"] = error_safe[:500]
            if mysql_errno is not None:
                end_fields["mysql_errno"] = mysql_errno
            await write_metakb_log("END", step=step_name, **end_fields)

    async def finish(self, *, status: str = "ok", **fields: Any) -> None:
        total_ms = (time.perf_counter() - self._started_at) * 1000
        await write_metakb_log(
            "TOTAL",
            status=status,
            total_latency_ms=f"{total_ms:.1f}",
            **self._context(**fields),
        )


@asynccontextmanager
async def metakb_run_trace(trace_id: str, **base_context: Any) -> AsyncIterator[MetaKBRunTrace]:
    """Start a trace scope for one MetaKB handler/outbox execution."""
    trace = MetaKBRunTrace(trace_id, **base_context)
    token = _current_trace.set(trace)
    await trace.log("RUN_START")
    final_status = "ok"
    try:
        yield trace
    except Exception:
        final_status = "failed"
        raise
    finally:
        await trace.finish(status=final_status)
        _current_trace.reset(token)


@asynccontextmanager
async def metakb_step(step_name: str, **fields: Any) -> AsyncIterator[None]:
    """Log BEGIN/END for a step when a run trace is active."""
    trace = _current_trace.get()
    if trace is None:
        yield
        return
    async with trace.step(step_name, **fields):
        yield


async def log_metakb_event(event: str, **fields: Any) -> None:
    """Log a standalone MetaKB lifecycle event (no active run trace required)."""
    await write_metakb_log(event, **fields)


__all__ = [
    "MetaKBRunTrace",
    "log_metakb_event",
    "metakb_run_trace",
    "metakb_step",
    "write_metakb_log",
]
