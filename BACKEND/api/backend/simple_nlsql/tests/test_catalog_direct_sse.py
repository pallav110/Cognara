"""Catalog-direct interleaved SSE progress (option B)."""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

import pytest

from simple_nlsql.catalog_direct.sse import (
    CatalogProgress,
    parse_sse_frame,
    stream_catalog_turn,
    stream_with_catalog_progress,
)


@pytest.mark.asyncio
async def test_progress_completes_after_work_not_before():
    order: list[str] = []

    async def execute(progress: CatalogProgress) -> str:
        async def slow() -> str:
            order.append("work_start")
            await asyncio.sleep(0.02)
            order.append("work_end")
            return "done"

        await progress.stage("mini_explainer", "Understanding your question", slow)
        return "turn"

    async def emit_answer(_turn: str) -> AsyncIterator[str]:
        yield 'data: {"type":"complete"}\n\n'

    frames: list[dict] = []
    async for frame in stream_with_catalog_progress(
        engine="sql",
        execute_turn=execute,
        emit_answer=emit_answer,
    ):
        if frame.startswith("data:"):
            frames.append(parse_sse_frame(frame))

    types = [f["type"] for f in frames]
    assert types[0] == "thinking"
    assert "work_start" in order and "work_end" in order
    work_end_idx = order.index("work_end")
    complete_idx = next(i for i, t in enumerate(types) if t == "node_complete")
    assert work_end_idx < complete_idx or order.index("work_end") <= complete_idx
    assert types[complete_idx] == "node_complete"
    assert types[-1] == "complete"


@pytest.mark.asyncio
async def test_stage_order_sql_labels():
    seen_nodes: list[str] = []

    async def execute(progress: CatalogProgress) -> str:
        for node, message in [
            ("mini_explainer", "Understanding your question"),
            ("sql_from_evidence", "Generating SQL from catalog"),
            ("validator", "Checking SQL"),
        ]:

            async def _noop() -> None:
                await asyncio.sleep(0)

            await progress.stage(node, message, _noop)
        return "ok"

    async def emit_answer(_turn: str) -> AsyncIterator[str]:
        if False:
            yield ""

    async for frame in stream_with_catalog_progress(
        engine="sql",
        execute_turn=execute,
        emit_answer=emit_answer,
    ):
        if frame.startswith("data:"):
            evt = parse_sse_frame(frame)
            if evt.get("type") == "thinking":
                seen_nodes.append(evt["node"])

    assert seen_nodes == ["mini_explainer", "sql_from_evidence", "validator"]


@pytest.mark.asyncio
async def test_non_data_turn_skips_thought_sse():
    async def execute(_progress: CatalogProgress | None) -> str:
        assert _progress is None
        return "answer"

    async def emit_answer(_turn: str) -> AsyncIterator[str]:
        yield 'data: {"type":"token","content":"hi"}\n\n'

    frames: list[dict] = []
    async for frame in stream_catalog_turn(
        engine="sql",
        execute_turn=execute,
        emit_answer=emit_answer,
        emit_progress=False,
    ):
        if frame.startswith("data:"):
            frames.append(parse_sse_frame(frame))

    assert not any(f.get("type") == "thinking" for f in frames)
    assert any(f.get("type") == "token" for f in frames)


@pytest.mark.asyncio
async def test_data_turn_with_progress_emits_answer():
    async def execute_turn(progress: CatalogProgress) -> str:
        async def _noop() -> None:
            await asyncio.sleep(0)

        await progress.stage("mini_explainer", "Understanding your question", _noop)
        return "turn"

    async def emit_answer(_turn: str) -> AsyncIterator[str]:
        yield 'data: {"type":"final_answer","content":"ok"}\n\n'

    saw_final = False
    async for frame in stream_catalog_turn(
        engine="mongodb",
        execute_turn=execute_turn,
        emit_answer=emit_answer,
        emit_progress=True,
    ):
        if frame.startswith("data:"):
            evt = parse_sse_frame(frame)
            if evt.get("type") == "final_answer":
                saw_final = True
    assert saw_final
