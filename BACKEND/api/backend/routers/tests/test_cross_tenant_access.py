"""Regression tests for cross-tenant access checks that were missing.

Three separate authorization gaps, all of the same shape -- an object was
fetched by id with no tenant predicate, so a user of one company could reach
another company's object:

1. `routers/rbac.py` -- granting dashboard permissions loaded the dashboard
   with `select(Dashboard).where(Dashboard.id == ...)`, with no company
   filter. `Dashboard` has no `company_code` column; the tenant lives on the
   owner, so the join through `User.company_id` is required.

2. `routers/charts.py` -- `PUT /charts/{chart_id}/schedule` was the only
   handler in the file that fetched a chart without the
   `Chart.user_id == current_user.id` predicate every sibling handler has.
   It also controls when the background scheduler re-runs the chart's SQL.

3. `routers/report_ai.py` -- the check was
   `report.user_id != current_user.id and not current_user.is_admin()`, so a
   *company* admin passed the check for any tenant's report. Reports embed
   the tenant's own database data.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]

# --- source-level guards ----------------------------------------------------

def _source(rel_path: str) -> str:
    return (BACKEND / rel_path).read_text(encoding="utf-8")


def _rbac_unfiltered_dashboard_selects() -> list[int]:
    """Line numbers of `select(Dashboard)` calls with no company filter."""
    src = _source("routers/rbac.py")
    tree = ast.parse(src)
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "select"):
            continue
        # select(Dashboard) -- single positional arg that is a Name "Dashboard"
        if not node.args or not isinstance(node.args[0], ast.Name):
            continue
        if node.args[0].id != "Dashboard":
            continue
        # Look at the enclosing statement: does it join User and filter on
        # company_id within the next few lines?
        src_lines = src.splitlines()
        window = "\n".join(src_lines[node.lineno - 1 : node.lineno + 6])
        if "company_id" in window:
            continue
        hits.append(node.lineno)
    return hits


def test_rbac_has_no_unfiltered_dashboard_select():
    """Every `select(Dashboard)` in rbac.py must be tenant-scoped."""
    offenders = _rbac_unfiltered_dashboard_selects()
    assert not offenders, (
        "rbac.py selects Dashboard without a company filter on line(s) "
        f"{offenders} -- that allows a cross-tenant dashboard permission grant"
    )


def test_rbac_uses_the_tenant_scoped_helper():
    src = _source("routers/rbac.py")
    assert "_load_tenant_scoped_dashboard" in src
    assert "_load_tenant_scoped_dashboards" in src


def test_rbac_tenant_helper_filters_on_company():
    """The helper must join through User and filter on company_id."""
    src = _source("routers/rbac.py")
    helper = src.split("async def _load_tenant_scoped_dashboard(")[1]
    helper = helper.split("\ndef ")[0]
    assert "User.company_id == current_user.company_id" in helper
    assert "is_superadmin" in helper


# --- charts schedule endpoint -----------------------------------------------

def test_chart_schedule_endpoint_has_the_owner_predicate():
    src = _source("routers/charts.py")
    body = src.split('async def set_schedule(')[1].split("\n@router")[0]
    assert "Chart.user_id == current_user.id" in body, (
        "PUT /charts/{chart_id}/schedule must check chart ownership"
    )


# --- report permission ------------------------------------------------------

def test_report_permission_helper_exists_and_is_used():
    from utils.permissions import calculate_report_permission

    assert callable(calculate_report_permission)
    src = _source("routers/report_ai.py")
    assert "calculate_report_permission" in src
    # The old cross-tenant bypass must be gone.
    assert "not current_user.is_admin()" not in src, (
        "routers/report_ai.py still lets any company admin through an "
        "object-level ownership check"
    )


def test_report_permission_denies_a_different_company(monkeypatch):
    import asyncio

    from utils.permissions import calculate_report_permission

    class _User:
        id = 7
        company_id = "my-tenant"

        def is_superadmin(self):
            return False

        def is_admin(self):
            return True  # a company admin, but of a different company

    class _Report:
        id = 99
        user_id = 42
        owner = None

    class _Result:
        def scalar_one_or_none(self):
            return "their-tenant"

    class _Db:
        async def execute(self, stmt):
            return _Result()

    perm = asyncio.run(calculate_report_permission(_User(), _Report(), _Db()))
    assert perm is None, (
        "a company admin must not get access to another company's report"
    )


def test_report_permission_allows_the_owner():
    import asyncio

    from utils.permissions import calculate_report_permission

    class _User:
        id = 42
        company_id = "my-tenant"

        def is_superadmin(self):
            return False

        def is_admin(self):
            return False

    class _Report:
        id = 99
        user_id = 42
        owner = None

    class _Db:
        async def execute(self, stmt):
            raise AssertionError("owner check must not hit the database")

    perm = asyncio.run(calculate_report_permission(_User(), _Report(), _Db()))
    assert perm == "delete"


def test_report_permission_allows_same_company_admin():
    import asyncio

    from utils.permissions import calculate_report_permission

    class _User:
        id = 7
        company_id = "my-tenant"

        def is_superadmin(self):
            return False

        def is_admin(self):
            return True

    class _Report:
        id = 99
        user_id = 42
        owner = None

    class _Result:
        def scalar_one_or_none(self):
            return "my-tenant"

    class _Db:
        async def execute(self, stmt):
            return _Result()

    perm = asyncio.run(calculate_report_permission(_User(), _Report(), _Db()))
    assert perm == "delete"
