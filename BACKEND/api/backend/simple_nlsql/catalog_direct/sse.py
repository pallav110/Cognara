"""SSE progress for catalog-direct SQL/Mongo — interleaved with work (option B)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from nlsql.sse_contract import node_complete_event, thinking_event

T = TypeVar("T")
_TURN_MARKER = object()

_SQL_STAGES: list[tuple[str, str]] = [
    ("mini_explainer", "Understanding your question"),
    ("sql_from_evidence", "Generating SQL from catalog"),
    ("validator", "Checking SQL"),
    ("executer", "Running query"),
    ("explainer", "Composing the answer"),
]

_MONGO_STAGES: list[tuple[str, str]] = [
    ("mini_explainer", "Understanding your question"),
    ("sql_from_evidence", "Planning aggregation pipeline"),
    ("validator", "Validating pipeline"),
    ("executer", "Running aggregation"),
    ("explainer", "Composing the answer"),
]

_STAGE_MESSAGES: dict[str, dict[str, str]] = {
    "sql": {node: msg for node, msg in _SQL_STAGES},
    "mongodb": {node: msg for node, msg in _MONGO_STAGES},
}


def stage_message(engine: str, node: str) -> str:
    return _STAGE_MESSAGES.get(engine, _STAGE_MESSAGES["sql"]).get(node, node)


@dataclass
class CatalogProgress:
    """Enqueue SSE frames while catalog-direct work runs."""

    _queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)

    async def emit(self, frame: str) -> None:
        await self._queue.put(frame)

    async def stage(
        self,
        node: str,
        message: str,
        work: Callable[[], Awaitable[T]],
        *,
        complete_summary: str | Callable[[T], str] | None = None,
    ) -> T:
        await self.emit(thinking_event(node, message))
        try:
            result = await work()
        except Exception:
            await self.emit(
                node_complete_event(
                    node,
                    {"message": message, "summary": message, "status": "error"},
                )
            )
            raise
        if callable(complete_summary):
            summary = complete_summary(result)
        elif isinstance(complete_summary, str) and complete_summary.strip():
            summary = complete_summary
        else:
            summary = message
        await self.emit(
            node_complete_event(node, {"message": message, "summary": summary})
        )
        return result


async def catalog_stage(
    progress: CatalogProgress | None,
    node: str,
    message: str,
    work: Callable[[], Awaitable[T]],
    *,
    complete_summary: str | Callable[[T], str] | None = None,
) -> T:
    """Run a pipeline stage; skip SSE when ``progress`` is None (non-data / capability turns)."""
    if progress is None:
        return await work()
    return await progress.stage(
        node,
        message,
        work,
        complete_summary=complete_summary,
    )


async def stream_catalog_turn(
    *,
    engine: str,
    execute_turn: Callable[[CatalogProgress | None], Awaitable[T]],
    emit_answer: Callable[[T], AsyncIterator[str]],
    emit_progress: bool,
) -> AsyncIterator[str]:
    if not emit_progress:
        turn = await execute_turn(None)
        async for event in emit_answer(turn):
            yield event
        return
    async for event in stream_with_catalog_progress(
        engine=engine,
        execute_turn=lambda progress: execute_turn(progress),
        emit_answer=emit_answer,
    ):
        yield event


async def stream_with_catalog_progress(
    *,
    engine: str,
    execute_turn: Callable[[CatalogProgress], Awaitable[T]],
    emit_answer: Callable[[T], AsyncIterator[str]],
) -> AsyncIterator[str]:
    progress = CatalogProgress()
    turn_box: list[T] = []
    error_box: list[BaseException] = []

    async def _worker() -> None:
        try:
            turn_box.append(await execute_turn(progress))
            await progress._queue.put(_TURN_MARKER)
        except BaseException as exc:
            error_box.append(exc)
            await progress._queue.put(_TURN_MARKER)

    worker = asyncio.create_task(_worker())
    try:
        while True:
            item = await progress._queue.get()
            if item is _TURN_MARKER:
                break
            yield item
        if error_box:
            raise error_box[0]
        turn = turn_box[0]
        async for event in emit_answer(turn):
            yield event
    finally:
        if not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass


def parse_sse_frame(frame: str) -> dict[str, Any]:
    return json.loads(frame.removeprefix("data: ").strip())
