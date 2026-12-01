"""Regression tests for connection establishment.

`sqlalchemy.create_engine` is lazy: it validates the URL shape but opens no
socket and performs no authentication. The pool manager used to register
the pool and return True as soon as the engine object existed, so a
connection with a wrong password, a revoked role or a missing database was
reported as "connected" -- the UI showed it green and the background
scheduler kept retrying it.

Establishing a connection now opens a real connection and runs a trivial
statement, so "established" means "authenticated and reachable".
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from core import connection_pool as cp_mod
from core.connection_pool import ConnectionPoolManager


class _FakeConn:
    def __init__(self, *, fail: bool = False):
        self._fail = fail

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, stmt):
        if self._fail:
            raise RuntimeError("Access denied for user 'app'@'host'")
        return MagicMock()


class _FakeEvent:
    """Stands in for sqlalchemy.event so no listener is registered."""

    @staticmethod
    def listens_for(*args, **kwargs):
        def _decorator(fn):
            return fn
        return _decorator


class _FakePool:
    def __init__(self, *, fail: bool = False):
        self._fail = fail
        self.disposed = False

    def connect(self):
        return _FakeConn(fail=self._fail)

    def dispose(self):
        self.disposed = True

    # The pool manager registers a SQLAlchemy "connect" event listener for
    # MySQL, which needs the engine to support events.
    def dispatch(self, *args, **kwargs):
        return None

    def _listen(self, *args, **kwargs):
        return None

    @property
    def _has_events(self) -> bool:
        return False


def test_verify_pool_connectivity_succeeds_on_a_working_pool():
    pool = _FakePool()
    cp_mod._verify_pool_connectivity(pool)  # must not raise


def test_verify_pool_connectivity_raises_on_a_bad_password():
    pool = _FakePool(fail=True)
    with pytest.raises(RuntimeError):
        cp_mod._verify_pool_connectivity(pool)


def test_verify_pool_connectivity_runs_a_statement():
    """The check must actually talk to the database, not just connect."""
    pool = MagicMock()
    conn = MagicMock()
    pool.connect.return_value.__enter__.return_value = conn
    cp_mod._verify_pool_connectivity(pool)
    assert conn.execute.called, "the connectivity check must execute a statement"


def _sqlite_engine(*args, **kwargs):
    """A real engine, so SQLAlchemy event registration works."""
    from sqlalchemy import create_engine as _ce

    return _ce("sqlite+pysqlite:///:memory:")


def test_establish_connection_does_not_register_an_unverified_pool():
    """An unreachable database must not leave a pool behind."""
    manager = ConnectionPoolManager()
    details = {
        "type": "mysql",
        "host": "db.invalid",
        "port": 3306,
        "database": "app",
        "username": "u",
        "encrypted_password": "enc",
    }

    created = _FakePool(fail=True)

    def _fake_create_engine(*args, **kwargs):
        return created

    with (
        patch.object(cp_mod, "create_engine", _fake_create_engine),
        patch.object(cp_mod, "decrypt_password", return_value="pw"),
        patch.object(cp_mod, "event", _FakeEvent()),
    ):
        ok = asyncio.run(manager.establish_connection(1, details))

    assert ok is False, "an unreachable database must not be reported as established"
    assert 1 not in manager.pools, "an unverified pool must not be registered"
    assert created.disposed is True, "the unverified pool must be disposed"


def test_establish_connection_registers_a_verified_pool():
    manager = ConnectionPoolManager()
    details = {
        "type": "mysql",
        "host": "db.invalid",
        "port": 3306,
        "database": "app",
        "username": "u",
        "encrypted_password": "enc",
    }

    created = _FakePool(fail=False)

    def _fake_create_engine(*args, **kwargs):
        return created

    with (
        patch.object(cp_mod, "create_engine", _fake_create_engine),
        patch.object(cp_mod, "decrypt_password", return_value="pw"),
        patch.object(cp_mod, "event", _FakeEvent()),
    ):
        ok = asyncio.run(manager.establish_connection(1, details))

    assert ok is True
    assert 1 in manager.pools
    assert manager.pools[1].get("verified") is True
