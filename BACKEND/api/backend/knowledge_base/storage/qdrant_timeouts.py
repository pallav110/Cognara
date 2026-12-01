"""Bounded timeouts for Qdrant HTTP clients.

`QdrantClient(timeout=300)` bounds the *request*, but not the TCP connect
phase. An unreachable Qdrant host -- a blackholed route, a firewalled port,
a container that never started -- left the client blocked in
`socket.create_connection` for the OS default (minutes), so the
connectivity check `client.get_collections()` never returned.

That turned "Qdrant is down" into "the process hangs", which is what made
several test modules and the KB search path appear to hang indefinitely.

This module builds the timeout object with a short, separately configurable
connect phase, so an unreachable Qdrant fails fast and the caller can
degrade (the KB adapter is designed to fail open).
"""
from __future__ import annotations

import os


def qdrant_timeout():
    """An `httpx.Timeout` with a bounded connect phase.

    - `QDRANT_CONNECT_TIMEOUT_SECONDS` (default 5) bounds the TCP connect.
    - `QDRANT_REQUEST_TIMEOUT_SECONDS` (default 300) bounds read/write.

    Falls back to the plain numeric timeout if `httpx` is unavailable.
    """
    request_timeout = float(os.getenv("QDRANT_REQUEST_TIMEOUT_SECONDS", "300") or 300)
    connect_timeout = float(os.getenv("QDRANT_CONNECT_TIMEOUT_SECONDS", "5") or 5)
    try:
        import httpx
    except Exception:
        return request_timeout
    return httpx.Timeout(
        connect=connect_timeout,
        read=request_timeout,
        write=request_timeout,
        pool=connect_timeout,
    )
