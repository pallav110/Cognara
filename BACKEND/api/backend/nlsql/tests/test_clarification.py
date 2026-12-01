"""Tests for supervisor/clarification.py — fix #14 (centralized handoff)."""
import pytest
from unittest.mock import AsyncMock, patch, MagicMock

pytestmark = pytest.mark.asyncio


class TestClarification:
    async def test_emits_sse_event_before_interrupt(self):
        events = []
        async def capture(name, payload=None):
            events.append({"name": name, "payload": payload or {}})

        with patch("nlsql.supervisor.clarification.adispatch_custom_event", side_effect=capture), \
             patch("nlsql.supervisor.clarification.interrupt", return_value="user answer") as mock_intr:
            from nlsql.supervisor.clarification import request_clarification
            result = await request_clarification("Which region?", "phase1_breakdown", {"test": True})

        assert any(e["name"] == "clarification_request" for e in events)
        assert mock_intr.called
        assert result == "user answer"

    async def test_interrupt_payload_structure(self):
        captured_payload = {}

        def capture_interrupt(payload):
            captured_payload.update(payload)
            return "answer"

        with patch("nlsql.supervisor.clarification.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.clarification.interrupt", side_effect=capture_interrupt):
            from nlsql.supervisor.clarification import request_clarification
            await request_clarification("What do you mean?", "phase4", {"gaps": ["missing join"]})

        assert captured_payload["type"] == "clarification"
        assert captured_payload["question"] == "What do you mean?"
        assert captured_payload["source"] == "phase4"
        assert "gaps" in captured_payload["context"]

    async def test_returns_interrupt_answer(self):
        with patch("nlsql.supervisor.clarification.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.clarification.interrupt", return_value=42):
            from nlsql.supervisor.clarification import request_clarification
            result = await request_clarification("Q?", "src")

        assert result == "42"  # coerced to str

    async def test_empty_context_defaults_to_empty_dict(self):
        captured = {}
        def intr(p): captured.update(p); return "ok"

        with patch("nlsql.supervisor.clarification.adispatch_custom_event", new=AsyncMock()), \
             patch("nlsql.supervisor.clarification.interrupt", side_effect=intr):
            from nlsql.supervisor.clarification import request_clarification
            await request_clarification("Q?", "src")

        assert captured["context"] == {}
