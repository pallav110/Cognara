"""HTTP client for Spice.ai SQL execution (connection-group federation)."""

from __future__ import annotations

import contextvars
import logging
import time
from typing import Any, Dict, List, Optional

import httpx

from config import settings

_log = logging.getLogger("services.spice_client")

SPICE_SQL_ACCEPT = "application/vnd.spiceai.sql.v1+json"

# Per-request override: the Proactive Engine sets False when Spice is
# unhealthy so group questions fall back to the keyed multi-hop path.
_spice_request_override: contextvars.ContextVar[Optional[bool]] = contextvars.ContextVar(
    "spice_request_override", default=None
)
_health_cache: Dict[str, Any] = {"ok": None, "at": 0.0}


class SpiceClientError(Exception):
    """Spice runtime query failure."""

    def __init__(self, message: str, *, user_message: Optional[str] = None):
        super().__init__(message)
        self.user_message = user_message or message


def spice_enabled() -> bool:
    override = _spice_request_override.get()
    if override is not None:
        return bool(override) and bool(getattr(settings, "SPICE_ENABLED", False))
    return bool(getattr(settings, "SPICE_ENABLED", False))


def set_spice_request_override(value: Optional[bool]) -> contextvars.Token:
    return _spice_request_override.set(value)


def reset_spice_request_override(token: contextvars.Token) -> None:
    _spice_request_override.reset(token)


async def spice_healthy_cached(*, ttl_seconds: float = 15.0) -> bool:
    """Health probe cached for ``ttl_seconds`` so chat turns do not pay for it."""
    now = time.monotonic()
    if _health_cache["ok"] is not None and now - float(_health_cache["at"]) < ttl_seconds:
        return bool(_health_cache["ok"])
    ok = await spice_healthcheck(timeout_seconds=3.0)
    _health_cache.update(ok=ok, at=now)
    if not ok:
        _log.warning("[spice] healthcheck failed url=%s", getattr(settings, "SPICE_URL", ""))
    return ok


def _sql_endpoint() -> str:
    base = (getattr(settings, "SPICE_URL", None) or "http://127.0.0.1:8090").rstrip("/")
    path = getattr(settings, "SPICE_SQL_PATH", None) or "/v1/sql"
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{base}{path}"


def _normalize_rows(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        rows: List[Dict[str, Any]] = []
        for item in payload:
            if isinstance(item, dict):
                rows.append(item)
            elif isinstance(item, (list, tuple)):
                # Bare tuples are not expected from spiceai.sql.v1+json; skip.
                continue
        return rows

    if not isinstance(payload, dict):
        raise SpiceClientError("Spice returned an unsupported response format.")

    data = payload.get("data")
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]

    for key in ("rows", "result", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]

    # Empty successful payload
    if payload.get("row_count") == 0:
        return []

    raise SpiceClientError(
        f"Spice response missing row data: keys={list(payload.keys())[:12]}"
    )


async def execute_spice_sql(
    sql: str,
    *,
    timeout_seconds: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """POST SQL to Spice `/v1/sql` and return list-of-dict rows."""
    sql = (sql or "").strip()
    if not sql:
        raise SpiceClientError("No SQL to execute against Spice.")

    timeout = float(
        timeout_seconds
        if timeout_seconds is not None
        else getattr(settings, "SPICE_TIMEOUT_SECONDS", 60.0)
    )
    url = _sql_endpoint()
    headers = {
        "Content-Type": "text/plain",
        "Accept": SPICE_SQL_ACCEPT,
    }

    _log.info("[spice] POST %s sql_len=%d timeout=%.1fs", url, len(sql), timeout)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.post(url, content=sql.encode("utf-8"), headers=headers)
            body_preview = (response.text or "")[:300]
            if response.is_error:
                _log.error(
                    "[spice] HTTP %s body=%r",
                    response.status_code,
                    body_preview,
                )
                raise SpiceClientError(
                    f"Spice returned HTTP {response.status_code}: {body_preview}",
                    user_message="I couldn't run that query on the federation engine. Please try again.",
                )
            try:
                parsed = response.json()
            except ValueError as exc:
                raise SpiceClientError(
                    "Spice returned a non-JSON response.",
                    user_message="I couldn't read the federation query result. Please try again.",
                ) from exc
    except httpx.TimeoutException as exc:
        raise SpiceClientError(
            f"Spice query timed out after {timeout:.0f}s",
            user_message="The federation query took too long. Try narrowing the question.",
        ) from exc
    except httpx.RequestError as exc:
        raise SpiceClientError(
            f"Spice request failed: {exc}",
            user_message="I couldn't reach the federation engine. Check that Spice is running.",
        ) from exc

    rows = _normalize_rows(parsed)
    _log.info("[spice] OK rows=%d", len(rows))
    return rows


async def spice_healthcheck(*, timeout_seconds: float = 5.0) -> bool:
    """Return True when Spice HTTP is reachable."""
    base = (getattr(settings, "SPICE_URL", None) or "http://127.0.0.1:8090").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.get(f"{base}/health")
            return response.status_code == 200
    except Exception:
        return False
