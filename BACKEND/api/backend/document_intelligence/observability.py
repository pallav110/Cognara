"""Request/job correlation helpers for document intelligence logs and API.

Docker greppable patterns:
  docker compose logs -f api doc-intel-worker | grep doc_intel
  docker compose logs -f api | grep 'doc_intel event=decision_'
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

# Public failure kinds (API / timing_json / QA reports). Internal parser codes map here.
FAILURE_TIMEOUT = "timeout"
FAILURE_OOM = "oom_or_killed"
FAILURE_PARSER_PROCESS = "parser_process_error"
FAILURE_INVALID_OUTPUT = "invalid_parser_output"


def new_request_id() -> str:
    return uuid.uuid4().hex


def normalize_failure_kind(kind: Optional[str]) -> Optional[str]:
    """Map internal parse/worker codes → stable public failure_kind."""
    if not kind:
        return None
    k = str(kind).strip().lower()
    if k in (FAILURE_TIMEOUT, "parse_timeout"):
        return FAILURE_TIMEOUT
    if k in (
        FAILURE_OOM,
        "parse_oom",
        "oom",
        "signal_9",
        "parse_signal_9",
        "signal_6",
        "parse_signal_6",
    ):
        return FAILURE_OOM
    if k.startswith("signal_") or k.startswith("parse_signal_"):
        return FAILURE_OOM
    if k in (
        FAILURE_INVALID_OUTPUT,
        "missing_output",
        "corrupt_output",
        "missing_parsed",
        "invalid_parser_output",
    ):
        return FAILURE_INVALID_OUTPUT
    if k in (
        FAILURE_PARSER_PROCESS,
        "nonzero_exit",
        "parser_error",
        "parser_process_error",
        "parse_failed",
        "exception",
    ):
        return FAILURE_PARSER_PROCESS
    return FAILURE_PARSER_PROCESS


def public_timing(timing: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Copy timing for API responses — drop absolute paths and noisy tails."""
    if not isinstance(timing, dict):
        return None
    out: dict[str, Any] = {}
    for key, value in timing.items():
        if key.endswith("_path") or key in ("stdout", "stderr", "stdout_tail", "stderr_tail"):
            continue
        if isinstance(value, str) and len(value) > 1 and value[0] == "/":
            continue
        out[key] = value
    return out


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    request_id: Optional[str] = None,
    job_id: Optional[str] = None,
    company: Optional[str] = None,
    attempt: Optional[int] = None,
    artifact_key: Optional[str] = None,
    level: int = logging.INFO,
    **extra: Any,
) -> None:
    """Structured one-line ops log — never absolute host paths.

    Always includes ``doc_intel`` so container logs are filterable.
    Prefer ``phase=…`` in *event* or extra for pipeline steps.
    """
    parts = [f"doc_intel event={event}"]
    if request_id:
        parts.append(f"request_id={request_id}")
    if job_id:
        parts.append(f"job_id={job_id}")
    if company:
        parts.append(f"company={company}")
    if attempt is not None:
        parts.append(f"attempt={attempt}")
    if artifact_key:
        parts.append(f"key={artifact_key}")
    for k, v in extra.items():
        if v is None:
            continue
        if isinstance(v, str) and len(v) > 1 and v[0] == "/":
            continue
        parts.append(f"{k}={v}")
    logger.log(level, " ".join(parts))


def log_phase(
    logger: logging.Logger,
    phase: str,
    *,
    request_id: Optional[str] = None,
    job_id: Optional[str] = None,
    company: Optional[str] = None,
    attempt: Optional[int] = None,
    artifact_key: Optional[str] = None,
    **extra: Any,
) -> None:
    """Log a pipeline phase boundary (upload / claim / download / parse / …)."""
    log_event(
        logger,
        f"phase_{phase}",
        request_id=request_id,
        job_id=job_id,
        company=company,
        attempt=attempt,
        artifact_key=artifact_key,
        phase=phase,
        **extra,
    )


def _preview_text(text: str, *, limit: int = 96) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def log_decision(event: str, *, level: int = logging.INFO, **extra: Any) -> None:
    """Structured Jev / decision-model control-plane log.

    Grep in Docker:
      docker compose logs -f api | grep 'doc_intel event=decision_'
    """
    log_event(
        logging.getLogger("document_intelligence.decision"),
        f"decision_{event}",
        level=level,
        **extra,
    )
