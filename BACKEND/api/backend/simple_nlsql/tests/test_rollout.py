"""Tests for MetaKB simple_nlsql rollout gates."""

from __future__ import annotations

from simple_nlsql.rollout import metakb_simple_nlsql_rollout_enabled


def test_rollout_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SIMPLE_NLSQL_METAKB_DEFAULT_ON", raising=False)
    monkeypatch.delenv("SIMPLE_NLSQL_CONNECTION_ALLOWLIST", raising=False)
    monkeypatch.delenv("SIMPLE_NLSQL_TENANT_ALLOWLIST", raising=False)
    from importlib import reload
    import simple_nlsql.settings as settings
    import simple_nlsql.rollout as rollout

    reload(settings)
    reload(rollout)
    assert rollout.metakb_simple_nlsql_rollout_enabled("acme", 42) is False


def test_rollout_connection_allowlist(monkeypatch):
    monkeypatch.setenv("SIMPLE_NLSQL_CONNECTION_ALLOWLIST", "42,99")
    monkeypatch.setenv("SIMPLE_NLSQL_METAKB_DEFAULT_ON", "false")
    monkeypatch.setenv("SIMPLE_NLSQL_TENANT_ALLOWLIST", "")
    from importlib import reload
    import simple_nlsql.settings as settings
    import simple_nlsql.rollout as rollout

    reload(settings)
    reload(rollout)
    assert rollout.metakb_simple_nlsql_rollout_enabled("acme", 42) is True
    assert rollout.metakb_simple_nlsql_rollout_enabled("acme", 7) is False


def test_rollout_tenant_allowlist(monkeypatch):
    monkeypatch.setenv("SIMPLE_NLSQL_CONNECTION_ALLOWLIST", "")
    monkeypatch.setenv("SIMPLE_NLSQL_TENANT_ALLOWLIST", "acme")
    monkeypatch.setenv("SIMPLE_NLSQL_METAKB_DEFAULT_ON", "false")
    from importlib import reload
    import simple_nlsql.settings as settings
    import simple_nlsql.rollout as rollout

    reload(settings)
    reload(rollout)
    assert rollout.metakb_simple_nlsql_rollout_enabled("acme", 1) is True
    assert rollout.metakb_simple_nlsql_rollout_enabled("other", 1) is False


def test_rollout_default_on(monkeypatch):
    monkeypatch.setenv("SIMPLE_NLSQL_METAKB_DEFAULT_ON", "true")
    monkeypatch.setenv("SIMPLE_NLSQL_CONNECTION_ALLOWLIST", "")
    monkeypatch.setenv("SIMPLE_NLSQL_TENANT_ALLOWLIST", "")
    from importlib import reload
    import simple_nlsql.settings as settings
    import simple_nlsql.rollout as rollout

    reload(settings)
    reload(rollout)
    assert rollout.metakb_simple_nlsql_rollout_enabled("any", 1) is True
