"""Tests for checkpointer.py — durable Redis checkpoint with MemorySaver fallback."""
import sys
import types

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


def _fake_redis_saver_module(mock_ctx):
    mod = types.ModuleType("langgraph.checkpoint.redis")
    mod.RedisSaver = MagicMock()
    mod.RedisSaver.from_conn_string.return_value = mock_ctx
    return mod


class TestCheckpointer:
    def test_redis_checkpointer_when_deps_available(self):
        mock_saver = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_saver)
        mock_ctx.__exit__ = MagicMock(return_value=False)

        import nlsql.checkpointer as cp_mod
        cp_mod._checkpointer = None
        cp_mod._checkpointer_ctx = None

        fake_mod = _fake_redis_saver_module(mock_ctx)
        with (
            patch.object(cp_mod, "_resolve_redis_url", return_value="redis://redis:6379/0"),
            patch.dict(sys.modules, {"langgraph.checkpoint.redis": fake_mod}),
        ):
            result = cp_mod.get_checkpointer()

        # The saver is built with an explicit client so the TCP connect is
        # bounded. Without it, an unreachable Redis blocks in
        # `socket.create_connection` for the OS default and the process
        # hangs at graph-compile time instead of falling back to
        # MemorySaver.
        fake_mod.RedisSaver.from_conn_string.assert_called_once()
        call = fake_mod.RedisSaver.from_conn_string.call_args
        assert call.args[0] == "redis://redis:6379/0"
        assert call.kwargs.get("redis_client") is not None
        assert result is mock_saver

    def test_fallback_to_memory_saver_on_import_error(self):
        import nlsql.checkpointer as cp_mod
        cp_mod._checkpointer = None
        cp_mod._checkpointer_ctx = None

        empty_mod = types.ModuleType("langgraph.checkpoint.redis")
        with patch.dict(sys.modules, {"langgraph.checkpoint.redis": empty_mod}):
            result = cp_mod.get_checkpointer()

        assert type(result).__name__ in ("MemorySaver", "InMemorySaver")

    def test_singleton_returns_same_instance(self):
        import nlsql.checkpointer as cp_mod
        a = cp_mod.get_checkpointer()
        b = cp_mod.get_checkpointer()
        assert a is b

    def test_activate_memory_fallback_replaces_redis_saver(self):
        import nlsql.checkpointer as cp_mod

        cp_mod._checkpointer = MagicMock()
        cp_mod._checkpointer_ctx = MagicMock()
        with patch.object(cp_mod, "_invalidate_compiled_graph"):
            cp_mod._activate_memory_fallback("FT.INFO missing")

        assert type(cp_mod.get_checkpointer()).__name__ in ("MemorySaver", "InMemorySaver")

    @pytest.mark.asyncio
    async def test_ensure_setup_idempotent(self):
        import nlsql.checkpointer as cp_mod
        cp_mod._setup_done = False

        with patch.object(cp_mod.get_checkpointer(), "setup", AsyncMock(), create=True):
            await cp_mod.ensure_checkpointer_setup()
            await cp_mod.ensure_checkpointer_setup()

        assert cp_mod._setup_done is True
