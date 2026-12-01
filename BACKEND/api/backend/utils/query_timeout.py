"""Customer-DB statement timeouts for Postgres / MySQL.

Sets session-level limits on *our* pooled connections only — does not change
the customer's server defaults or other apps' connections.

One base timeout in settings (CUSTOMER_QUERY_TIMEOUT_SECONDS) shared by both
dialects. Complexity tiers multiply that base:
  simple  → base * 1
  medium  → base * MEDIUM_MULTIPLIER  (default 2)
  complex → base * COMPLEX_MULTIPLIER (default 5)

Tres / file sources are out of scope here.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from sqlalchemy import text

from config.settings import (
    CUSTOMER_QUERY_TIMEOUT_COMPLEX_MULTIPLIER,
    CUSTOMER_QUERY_TIMEOUT_MEDIUM_MULTIPLIER,
    CUSTOMER_QUERY_TIMEOUT_SECONDS,
)

_log = logging.getLogger(__name__)

_COMMENT_RE = re.compile(r"(--[^\n]*|/\*.*?\*/)", re.DOTALL)

_COMPLEX_MARKERS = (
    r"\bWITH\b",
    r"\bUNION\b",
    r"\bINTERSECT\b",
    r"\bEXCEPT\b",
    r"\bWINDOW\b",
    r"\bOVER\s*\(",
    r"\bRECURSIVE\b",
    r"\bLATERAL\b",
)
_MEDIUM_MARKERS = (
    r"\bCOALESCE\b",
    r"\bCASE\b",
    r"\bGROUP\s+BY\b",
    r"\bHAVING\b",
    r"\bDISTINCT\b",
    r"\bEXISTS\b",
    r"\bIN\s*\(",
)


def _complexity_multiplier(sql: str) -> float:
    """Return 1 / medium / complex multiplier from SQL shape."""
    cleaned = _COMMENT_RE.sub(" ", sql or "")
    upper = cleaned.upper()

    score = 0
    for pattern in _COMPLEX_MARKERS:
        if re.search(pattern, upper):
            score += 3

    join_count = len(re.findall(r"\bJOIN\b", upper))
    if join_count >= 3:
        score += 3
    elif join_count >= 1:
        score += 1

    select_count = len(re.findall(r"\bSELECT\b", upper))
    if select_count >= 3:
        score += 3
    elif select_count >= 2:
        score += 1

    for pattern in _MEDIUM_MARKERS:
        if re.search(pattern, upper):
            score += 1

    if len(upper) > 4000:
        score += 2
    elif len(upper) > 1500:
        score += 1

    if score >= 5:
        return float(CUSTOMER_QUERY_TIMEOUT_COMPLEX_MULTIPLIER)
    if score >= 2:
        return float(CUSTOMER_QUERY_TIMEOUT_MEDIUM_MULTIPLIER)
    return 1.0


def estimate_query_timeout_seconds(sql: str) -> int:
    """Base timeout * complexity multiplier. Same for Postgres and MySQL."""
    base = max(1, int(CUSTOMER_QUERY_TIMEOUT_SECONDS))
    timeout = base * _complexity_multiplier(sql)
    return max(1, int(math.ceil(timeout)))


def apply_statement_timeout(conn: Any, timeout_seconds: int) -> None:
    """Apply per-session statement timeout on a SQLAlchemy connection.

    Postgres: statement_timeout (cancels any statement).
    MySQL:    MAX_EXECUTION_TIME (SELECT only).
    Other dialects: no-op.
    """
    if timeout_seconds is None or timeout_seconds <= 0:
        return

    try:
        dialect = getattr(getattr(conn, "dialect", None), "name", "") or ""
    except Exception:
        dialect = ""

    timeout_ms = int(timeout_seconds * 1000)
    engine = getattr(conn, "engine", None)
    if getattr(engine, "_proactive_statement_timeout_supported", None) is False:
        return

    try:
        if dialect == "postgresql":
            # Integer form is milliseconds. Re-set every execute so pooled
            # connections never keep a stale value.
            conn.execute(text(f"SET statement_timeout = {timeout_ms}"))
        elif dialect in ("mysql", "mariadb"):
            command = (
                f"SET SESSION max_statement_time = {timeout_seconds:g}"
                if dialect == "mariadb"
                else f"SET SESSION MAX_EXECUTION_TIME = {timeout_ms}"
            )
            conn.execute(text(command))
            if engine is not None:
                setattr(engine, "_proactive_statement_timeout_supported", True)
        else:
            return
        _log.debug(
            "Applied statement timeout dialect=%s timeout_s=%s",
            dialect,
            timeout_seconds,
        )
    except Exception as exc:
        error_text = str(exc).lower()
        if dialect in ("mysql", "mariadb") and (
            "unknown system variable" in error_text or "1193" in error_text
        ):
            if engine is not None:
                setattr(engine, "_proactive_statement_timeout_supported", False)
            _log.info(
                "Database does not support session statement timeout; using application timeout dialect=%s",
                dialect,
            )
            return
        _log.warning(
            "Failed to apply statement timeout dialect=%s timeout_s=%s: %s",
            dialect,
            timeout_seconds,
            exc,
        )
