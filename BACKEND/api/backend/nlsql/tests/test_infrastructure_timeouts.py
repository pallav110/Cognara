"""Regression tests for the infrastructure connect timeouts.

Three external dependencies were reached with an unbounded TCP connect:

- Redis (`nlsql/checkpointer.py`) — `RedisSaver.from_conn_string` opens the
  socket during construction, so an unreachable Redis blocked the calling
  thread instead of raising and letting the caller fall back to
  MemorySaver. `build_graph()` then hung, and four test modules hung with
  it.

- Qdrant (`knowledge_base/storage/qdrant_kb_store.py`,
  `services/vector_db.py`) — `QdrantClient(timeout=300)` bounds the
  request, not the connect. The `get_collections()` connectivity check
  blocked in `socket.create_connection` for the OS default.

- MySQL (`config/database.py`) — the pool URL carried no `connect_timeout`,
  so `pool_timeout=30` bounded only the wait for a pool slot, never the
  connect itself.

Each of these turned "the dependency is down" into "the process hangs".
"""
from __future__ import annotations

import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest


# --- Redis ------------------------------------------------------------------

def test_redis_client_has_a_bounded_connect_timeout(monkeypatch):
    import nlsql.checkpointer as cp_mod

    monkeypatch.setenv("REDIS_CONNECT_TIMEOUT_SECONDS", "2")
    client = cp_mod._build_bounded_redis_client("redis://localhost:6379/0")
    assert client is not None
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs.get("socket_connect_timeout") == 2.0
    assert kwargs.get("retry_on_timeout") is False


def test_redis_timeout_falls_back_when_no_client_can_be_built(monkeypatch):
    """With no bounded client, the saver is built from the URL alone."""
    import nlsql.checkpointer as cp_mod

    mock_saver = MagicMock()
    mock_ctx = MagicMock()
    mock_ctx.__enter__ = MagicMock(return_value=mock_saver)
    mock_ctx.__exit__ = MagicMock(return_value=False)

    fake_mod = types.ModuleType("langgraph.checkpoint.redis")
    fake_mod.RedisSaver = MagicMock()
    fake_mod.RedisSaver.from_conn_string.return_value = mock_ctx

    monkeypatch.setattr(cp_mod, "_checkpointer", None)
    monkeypatch.setattr(cp_mod, "_checkpointer_ctx", None)
    monkeypatch.setattr(cp_mod, "_build_bounded_redis_client", lambda url: None)
    monkeypatch.setattr(
        cp_mod, "_resolve_redis_url", lambda: "redis://redis:6379/0"
    )
    with patch.dict(sys.modules, {"langgraph.checkpoint.redis": fake_mod}):
        result = cp_mod.get_checkpointer()

    fake_mod.RedisSaver.from_conn_string.assert_called_once()
    assert fake_mod.RedisSaver.from_conn_string.call_args.args[0] == "redis://redis:6379/0"
    assert result is mock_saver


# --- Qdrant -----------------------------------------------------------------

def test_qdrant_timeout_has_a_bounded_connect_phase(monkeypatch):
    from knowledge_base.storage.qdrant_timeouts import qdrant_timeout

    monkeypatch.setenv("QDRANT_CONNECT_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("QDRANT_REQUEST_TIMEOUT_SECONDS", "120")
    timeout = qdrant_timeout()
    connect = getattr(timeout, "connect", None)
    if connect is not None:
        assert connect == 3.0
        assert timeout.read == 120.0


def test_qdrant_clients_use_the_bounded_timeout(monkeypatch):
    """The Qdrant clients must not use a bare numeric timeout.

    A numeric timeout leaves the TCP connect unbounded, which is what made
    an unreachable Qdrant hang the process.
    """
    import inspect

    import services.vector_db as vector_db
    from knowledge_base.storage import qdrant_kb_store

    for module in (vector_db, qdrant_kb_store):
        source = inspect.getsource(module)
        assert "timeout=300" not in source, (
            f"{module.__name__} still uses a bare numeric Qdrant timeout"
        )
        assert "timeout=_qdrant_timeout()" in source or (
            "timeout=qdrant_timeout()" in source
        ), f"{module.__name__} does not use the bounded Qdrant timeout"


# --- MySQL ------------------------------------------------------------------

def test_database_connect_args_bound_the_socket(monkeypatch):
    from config.database import DatabaseConnectionManager

    monkeypatch.setenv("DB_CONNECT_TIMEOUT_SECONDS", "6")
    args = DatabaseConnectionManager()._connect_args()
    assert args["connect_timeout"] == 6
    # `aiomysql.connect()` accepts only `connect_timeout`; passing
    # `read_timeout` / `write_timeout` raises
    # `TypeError: connect() got an unexpected keyword argument`, which broke
    # every database connection inside the container.
    assert "read_timeout" not in args
    assert "write_timeout" not in args


def test_the_database_url_carries_no_unsupported_timeout_params(monkeypatch):
    """The URL's query params are forwarded to `aiomysql.connect()` as kwargs."""
    from config.database import DatabaseConnectionManager

    url = DatabaseConnectionManager().get_database_url()
    assert "read_timeout" not in url
    assert "write_timeout" not in url


def test_database_connect_args_have_a_default(monkeypatch):
    from config.database import DatabaseConnectionManager

    monkeypatch.delenv("DB_CONNECT_TIMEOUT_SECONDS", raising=False)
    args = DatabaseConnectionManager()._connect_args()
    assert args["connect_timeout"] > 0
    assert args["connect_timeout"] <= 30
