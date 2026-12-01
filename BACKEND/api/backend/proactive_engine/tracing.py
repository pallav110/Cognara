"""One structured log line per engine stage, correlated by trace id.

Grep on the server:
    docker compose logs -f api | grep 'proactive.engine'
    docker compose logs -f api | grep 'trace=<id>'
"""
from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator, Optional

ENGINE_LOGGER_NAME = "proactive.engine"
_log = logging.getLogger(ENGINE_LOGGER_NAME)

_trace_id: contextvars.ContextVar[str] = contextvars.ContextVar("proactive_engine_trace_id", default="-")


def install_engine_logger() -> None:
    """Send engine events straight to container stderr regardless of root config."""
    _log.setLevel(logging.INFO)
    _log.propagate = False
    if not any(getattr(h, "_proactive_engine", False) for h in _log.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        handler._proactive_engine = True  # type: ignore[attr-defined]
        _log.addHandler(handler)


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


def current_trace_id() -> str:
    return _trace_id.get()


@contextmanager
def trace_scope(trace_id: Optional[str] = None) -> Iterator[str]:
    tid = trace_id or new_trace_id()
    token = _trace_id.set(tid)
    try:
        yield tid
    finally:
        _trace_id.reset(token)


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".") if value else "0"
    if isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, default=str, ensure_ascii=False)
    else:
        text = str(value)
    text = text.replace("\n", " ")
    if len(text) > 400:
        text = text[:397] + "..."
    return json.dumps(text) if (" " in text or "=" in text) else text


def log_stage(stage: str, *, level: int = logging.INFO, **fields: Any) -> None:
    parts = [f"{ENGINE_LOGGER_NAME} trace={current_trace_id()} stage={stage}"]
    for key, value in fields.items():
        if value is None:
            continue
        parts.append(f"{key}={_fmt(value)}")
    _log.log(level, " ".join(parts))


@contextmanager
def timed_stage(stage: str, **fields: Any) -> Iterator[dict[str, Any]]:
    """Log ``<stage>`` with latency_ms; callers may add result fields to the yielded dict."""
    extra: dict[str, Any] = {}
    t0 = time.perf_counter()
    try:
        yield extra
    except Exception as exc:
        log_stage(
            stage,
            level=logging.WARNING,
            status="error",
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            error=f"{type(exc).__name__}: {exc}",
            **fields,
            **extra,
        )
        raise
    log_stage(
        stage,
        status=extra.pop("status", "ok"),
        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
        **fields,
        **extra,
    )
