"""Regression test: the connection-group routes the UI needs exist.

Two gaps in the group's API surface:

- **Rename had no route.** `connection_groups.py` declared only
  `GET/POST ""`, `GET/DELETE /{id}` and the `members`/`evaluate`/
  `ensure-metakb`/`edges` sub-routes. A group could not be renamed once
  created -- the only way to change it was to delete it and recreate it,
  losing its membership and status.

- **Remove-member was a dead endpoint.** The route existed and the RTK
  mutation was exported, but the UI had no control that called it, so a
  connection could be added to a group and never taken out.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
ROUTER = BACKEND / "routers" / "connection_groups.py"


def _routes() -> dict[tuple[str, str], str]:
    src = ROUTER.read_text(encoding="utf-8")
    tree = ast.parse(src)
    out: dict[tuple[str, str], str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not isinstance(deco, ast.Call):
                continue
            func = deco.func
            if not (isinstance(func, ast.Attribute) and func.attr in {
                "get", "post", "put", "patch", "delete",
            }):
                continue
            path = None
            for kw in deco.keywords:
                if kw.arg == "path" and isinstance(kw.value, ast.Constant):
                    path = kw.value.value
            if path is None and deco.args and isinstance(deco.args[0], ast.Constant):
                path = deco.args[0].value
            if path is None:
                continue
            out[(func.attr.upper(), path)] = node.name
    return out


def test_rename_has_a_route():
    routes = _routes()
    assert ("PATCH", "/{group_id}") in routes, (
        "a group rename route is required: PATCH /connection-groups/{id}"
    )


def test_remove_member_has_a_route():
    routes = _routes()
    assert (
        "DELETE",
        "/{group_id}/members/{connection_id}",
    ) in routes, "a remove-member route is required"


def test_the_rename_request_model_exists():
    from schemas import ConnectionGroupUpdateRequest

    model = ConnectionGroupUpdateRequest(name="New name")
    assert model.name == "New name"


def test_the_rename_model_rejects_an_empty_name():
    import pydantic

    from schemas import ConnectionGroupUpdateRequest

    with pytest.raises(pydantic.ValidationError):
        ConnectionGroupUpdateRequest(name="")
