"""SQL catalog-direct routing gates."""

from __future__ import annotations

from simple_nlsql.sql.routing import should_route_sql_catalog_direct


def test_should_route_when_metakb_snapshot_present(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.sql.routing.SQL_CATALOG_DIRECT_ENABLED", True)
    assert should_route_sql_catalog_direct(
        db_type="mysql",
        catalog_pins={"catalog_source": "metakb"},
        catalog_snapshot=object(),
        nlsql_ready=True,
    )


def test_should_not_route_when_kb_not_ready(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.sql.routing.SQL_CATALOG_DIRECT_ENABLED", True)
    assert not should_route_sql_catalog_direct(
        db_type="mysql",
        catalog_pins={"catalog_source": "metakb"},
        catalog_snapshot=object(),
        nlsql_ready=False,
    )


def test_should_not_route_without_snapshot(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.sql.routing.SQL_CATALOG_DIRECT_ENABLED", True)
    assert not should_route_sql_catalog_direct(
        db_type="mysql",
        catalog_pins={"catalog_source": "metakb"},
        catalog_snapshot=None,
    )


def test_should_not_route_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.sql.routing.SQL_CATALOG_DIRECT_ENABLED", False)
    assert not should_route_sql_catalog_direct(
        db_type="mysql",
        catalog_pins={"catalog_source": "metakb"},
        catalog_snapshot=object(),
    )
