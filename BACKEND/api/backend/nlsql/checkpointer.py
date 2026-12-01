"""Durable LangGraph checkpointer for nlsql (arch fix #2).

Production runs the API and worker as separate processes (per CLAUDE.md runtime
topology). An in-memory MemorySaver loses interrupt/resume state across workers
and restarts, breaking the USER CLARIFICATION handoff. This module provides a
``RedisSaver`` backed by the Redis already in the stack (faster, fits temporary
state), with a graceful fallback to MemorySaver when the optional dependency or
Redis is unavailable (keeps dev + import-time safe).

Requires (added to requirements.txt):
    langgraph-checkpoint-redis

Setup contract:
    - get_checkpointer() is sync and safe at graph-compile time (Redis connects lazily).
    - ensure_checkpointer_setup() must be awaited once before the first run
      (the router does this). It initializes Redis checkpoint storage.
"""
import logging
import os

_log = logging.getLogger("nlsql.checkpointer")

_checkpointer = None
_checkpointer_ctx = None  # holds context manager ref to prevent GC
_setup_done = False


def _resolve_redis_url() -> str:
    """Prefer REDIS_URL; otherwise use the same REDIS_* settings as the rest of the app."""
    explicit = os.getenv("REDIS_URL", "").strip()
    if explicit:
        return explicit
    from config.settings import REDIS_DB, _build_redis_url

    return _build_redis_url(db=REDIS_DB)


def _activate_memory_fallback(reason: str) -> None:
    """Swap to in-memory checkpoints and drop any compiled graph using Redis."""
    global _checkpointer, _checkpointer_ctx
    from langgraph.checkpoint.memory import MemorySaver

    _log.warning(
        "[checkpointer] %s — falling back to MemorySaver "
        "(NOT durable across workers/restarts)",
        reason,
    )
    if _checkpointer_ctx is not None:
        try:
            _checkpointer_ctx.__exit__(None, None, None)
        except Exception:
            pass
        _checkpointer_ctx = None
    _checkpointer = MemorySaver()
    _invalidate_compiled_graph()


def _invalidate_compiled_graph() -> None:
    try:
        from nlsql.graph import invalidate_graph

        invalidate_graph()
    except Exception:
        pass


def get_checkpointer():
    """Return a process-wide checkpointer singleton (Redis, else MemorySaver)."""
    global _checkpointer, _checkpointer_ctx
    if _checkpointer is not None:
        return _checkpointer

    try:
        from langgraph.checkpoint.redis import RedisSaver

        redis_url = _resolve_redis_url()
        _checkpointer_ctx = RedisSaver.from_conn_string(
            redis_url,
            redis_client=_build_bounded_redis_client(redis_url),
        )
        _checkpointer = _checkpointer_ctx.__enter__()
        _log.info("[checkpointer] RedisSaver configured url=%s", redis_url.split("@")[-1])
    except Exception as e:
        from langgraph.checkpoint.memory import MemorySaver
        _log.warning(
            "[checkpointer] Redis checkpointer unavailable (%s) — falling back to "
            "MemorySaver (NOT durable across workers/restarts)", e,
        )
        _checkpointer = MemorySaver()
    return _checkpointer


def _build_bounded_redis_client(redis_url: str):
    """A Redis client whose connect/read timeouts are bounded.

    `RedisSaver.from_conn_string` opens the socket during construction, so
    an unreachable Redis (no route to host, firewalled port, DNS blackhole)
    blocked the calling thread indefinitely instead of raising and letting
    the caller fall back to MemorySaver. The module docstring claims the
    connection is lazy; the socket is not.

    The timeout is bounded so the fallback path actually runs. It defaults
    to 3 seconds and can be raised with
    ``REDIS_CONNECT_TIMEOUT_SECONDS``.
    """
    timeout = float(os.getenv("REDIS_CONNECT_TIMEOUT_SECONDS", "3") or 3)
    try:
        import redis as _redis
    except Exception:
        return None
    try:
        return _redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
            retry_on_timeout=False,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("[checkpointer] could not build bounded redis client: %s", exc)
        return None


async def ensure_checkpointer_setup() -> None:
    """Verify Redis connection once. Idempotent + safe to await per request."""
    global _setup_done
    if _setup_done:
        return
    cp = get_checkpointer()

    # RedisSaver connects lazily; verify connection works.
    if hasattr(cp, "setup"):
        try:
            await cp.setup()
            _log.info("[checkpointer] Redis checkpoint ready")
        except Exception as e:
            _activate_memory_fallback(f"setup() failed: {e}")

    _setup_done = True
