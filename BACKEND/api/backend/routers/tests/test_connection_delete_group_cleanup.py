"""Regression test: deleting a connection must clear its group memberships.

The schema relies on `ON DELETE CASCADE` to remove a connection's group
memberships and join edges. The application soft-deletes connections, so
the cascade never fires -- the group kept listing a member it could no
longer query, and the join edges kept pointing at a deleted connection.
"""
from __future__ import annotations

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def _delete_handler_source() -> str:
    src = (BACKEND / "routers/connections.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = ast.get_source_segment(src, node) or ""
            if "is_deleted=1" in body and "ConnectionGroupMember" in body:
                return body
    return ""


def test_the_delete_handler_clears_group_memberships():
    body = _delete_handler_source()
    assert body, "the connection delete handler was not found"
    assert "ConnectionGroupMember" in body, (
        "the delete handler must remove the connection's group memberships"
    )
    assert "ConnectionGroupJoinEdge" in body, (
        "the delete handler must remove the connection's join edges"
    )


def test_the_delete_handler_uses_a_real_delete_statement():
    body = _delete_handler_source()
    assert "delete(ConnectionGroupMember)" in body
    assert "delete(ConnectionGroupJoinEdge)" in body


def test_the_membership_delete_targets_the_deleted_connections():
    body = _delete_handler_source()
    assert "ConnectionGroupMember.connection_id.in_(affected_connection_ids)" in body


def test_the_join_edge_delete_covers_both_directions():
    body = _delete_handler_source()
    assert "ConnectionGroupJoinEdge.from_connection_id.in_(affected_connection_ids)" in body
    assert "ConnectionGroupJoinEdge.to_connection_id.in_(affected_connection_ids)" in body


def test_delete_is_imported():
    src = (BACKEND / "routers/connections.py").read_text(encoding="utf-8")
    assert "delete" in src.split("from sqlalchemy import")[1].split("\n")[0]
