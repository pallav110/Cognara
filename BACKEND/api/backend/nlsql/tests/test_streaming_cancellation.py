import asyncio

import pytest
from unittest.mock import AsyncMock

from nlsql.router import _stream_with_heartbeat
from nlsql.streaming import stream_graph_events


@pytest.mark.asyncio
async def test_heartbeat_is_emitted_while_graph_is_silent():
    release = asyncio.Event()

    async def source():
        await release.wait()
        yield "data: result\n\n"

    stream = _stream_with_heartbeat(
        source(),
        heartbeat_seconds=0.01,
        stream_id="sess_test",
    )

    assert await stream.__anext__() == ": stream-open\n\n"
    assert await stream.__anext__() == ": keep-alive\n\n"
    release.set()
    assert await stream.__anext__() == "data: result\n\n"
    await stream.aclose()


@pytest.mark.asyncio
async def test_client_cancellation_closes_source_without_propagating_error():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def source():
        try:
            started.set()
            await asyncio.Event().wait()
            yield "unreachable"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    stream = _stream_with_heartbeat(
        source(),
        heartbeat_seconds=60,
        stream_id="sess_cancel",
    )
    assert await stream.__anext__() == ": stream-open\n\n"
    next_event = asyncio.create_task(stream.__anext__())
    await started.wait()
    next_event.cancel()
    outcome = await asyncio.gather(next_event, return_exceptions=True)

    assert isinstance(outcome[0], StopAsyncIteration)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_langgraph_cancellation_does_not_emit_user_error_event():
    class CancelledGraph:
        async def astream_events(self, *_args, **_kwargs):
            raise asyncio.CancelledError()
            yield {}

    db = AsyncMock()
    events = [
        event
        async for event in stream_graph_events(
            graph=CancelledGraph(),
            graph_input={},
            config={"configurable": {"thread_id": "sess_cancel"}},
            user_id=1,
            connection_id=2,
            db_session_id=3,
            db=db,
        )
    ]

    assert events == []
    db.rollback.assert_awaited_once()
