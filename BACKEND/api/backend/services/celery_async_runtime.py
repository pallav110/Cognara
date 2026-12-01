from __future__ import annotations

import asyncio
import logging
import os
from typing import Awaitable, TypeVar

from celery.signals import worker_process_init, worker_process_shutdown

from config.database import db_manager
from core.connection_pool import connection_pool
from services.cache import redis_manager


logger = logging.getLogger(__name__)
T = TypeVar("T")

_async_runner: asyncio.Runner | None = None
_async_runner_pid: int | None = None


def _reset_process_bound_state() -> None:
    """Drop loop-bound globals so each worker process recreates its own state."""
    db_manager.engine = None
    db_manager.SessionLocal = None
    redis_manager.client = None


def _close_async_runner() -> None:
    global _async_runner, _async_runner_pid

    if _async_runner is not None:
        _async_runner.close()
    _async_runner = None
    _async_runner_pid = None


def _get_async_runner() -> asyncio.Runner:
    global _async_runner, _async_runner_pid

    current_pid = os.getpid()
    if _async_runner is not None and _async_runner_pid == current_pid:
        return _async_runner

    if _async_runner is not None and _async_runner_pid != current_pid:
        _close_async_runner()

    _reset_process_bound_state()
    _async_runner = asyncio.Runner()
    _async_runner_pid = current_pid
    return _async_runner


def run_async_in_worker(awaitable: Awaitable[T]) -> T:
    """Run async code on a stable per-worker-process event loop."""
    runner = _get_async_runner()
    return runner.run(_run_with_process_runtime(awaitable))


async def _run_with_process_runtime(awaitable: Awaitable[T]) -> T:
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    from services.runtime_settings import ensure_runtime_settings_cache_loaded

    await ensure_runtime_settings_cache_loaded()
    try:
        return await awaitable
    finally:
        try:
            await connection_pool.close_all_connections()
        except Exception:
            logger.exception(
                "Failed to close external connection pools after Celery task"
            )


async def _shutdown_process_bound_state() -> None:
    try:
        if redis_manager.redis_client:
            await redis_manager.close()
    except Exception:
        logger.exception("Failed to close Redis client during Celery worker shutdown")

    try:
        if db_manager.engine:
            await db_manager.engine.dispose()
    except Exception:
        logger.exception("Failed to dispose DB engine during Celery worker shutdown")

    try:
        if connection_pool:
            await connection_pool.shutdown()
    except Exception:
        logger.exception(
            "Failed to close external connection pools during Celery worker shutdown"
        )

    _reset_process_bound_state()


@worker_process_init.connect
def _handle_worker_process_init(**_: object) -> None:
    _close_async_runner()
    _reset_process_bound_state()


@worker_process_shutdown.connect
def _handle_worker_process_shutdown(**_: object) -> None:
    global _async_runner

    if _async_runner is not None:
        try:
            _async_runner.run(_shutdown_process_bound_state())
        except Exception:
            logger.exception("Failed during Celery worker async shutdown")
    _close_async_runner()


def _reset_async_runner_for_tests() -> None:
    _close_async_runner()
    _reset_process_bound_state()
