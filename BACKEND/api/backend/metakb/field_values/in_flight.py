"""In-process deduplication for concurrent on-demand FieldValues fetches."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")

_in_flight_tasks: dict[int, asyncio.Task[T]] = {}
_registry_lock = asyncio.Lock()


async def run_deduplicated_field_fetch(
    field_id: int,
    factory: Callable[[], Awaitable[T]],
) -> T:
    """Run ``factory`` once per field while concurrent callers share the same task.

    Mirrors Metabase's ``detached-fetch!`` registry keyed by ``[:full field-id]``.
    """
    async with _registry_lock:
        task = _in_flight_tasks.get(int(field_id))
        if task is None or task.done():
            task = asyncio.create_task(_run_and_cleanup(int(field_id), factory))
            _in_flight_tasks[int(field_id)] = task
    return await task


async def _run_and_cleanup(
    field_id: int,
    factory: Callable[[], Awaitable[T]],
) -> T:
    try:
        return await factory()
    finally:
        async with _registry_lock:
            current = _in_flight_tasks.get(field_id)
            if current is not None and current.done():
                _in_flight_tasks.pop(field_id, None)


def clear_in_flight_field_fetches() -> None:
    """Test helper: drop any registered in-flight fetch tasks."""
    _in_flight_tasks.clear()


__all__ = ["clear_in_flight_field_fetches", "run_deduplicated_field_fetch"]
