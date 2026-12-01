"""Regression tests: a group must not query a member the caller cannot read.

Membership is not a grant. A connection's permissions are revocable and
ownership can change, so a group created while the user had access must
stop using a member the moment that access is gone.

Without the check, the group kept querying the revoked member's KB and
kept including it as a Spice dataset -- a cross-tenant read.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services.connection_groups import chat_binding


class _Conn:
    def __init__(self, cid, name, *, deleted=0, kind="mysql"):
        self.id = cid
        self.connection_name = name
        self.is_deleted = deleted
        self.type = kind
        self.database = name
        self.schema_name = None
        self.user_id = 1
        self.company_code = "acme"


class _Member:
    def __init__(self, connection):
        self.connection = connection
        self.role = "secondary"
        self.member_status = "active"


class _Group:
    def __init__(self, members):
        self.id = 1
        self.name = "g"
        self.status = "active"
        self.members = members
        self.join_edges = []


class _User:
    id = 1
    company_id = "acme"


def _db_returning(allowed_ids):
    class _Db:
        async def execute(self, stmt):
            raise AssertionError("the permission helper should not hit the database")

    return _Db()


def _patch_permission(monkeypatch, allowed_ids):
    async def _perm(user, connection, db):
        return "read" if connection.id in allowed_ids else None

    monkeypatch.setattr(
        "utils.permissions.calculate_connection_permission", _perm, raising=True
    )


def test_only_permitted_members_are_returned(monkeypatch):
    _patch_permission(monkeypatch, {1})
    group = _Group([_Member(_Conn(1, "allowed")), _Member(_Conn(2, "revoked"))])

    out = asyncio.run(
        chat_binding.list_accessible_member_connections(
            _db_returning({1}), group, current_user=_User()
        )
    )

    assert [c.id for c in out] == [1], (
        "a member whose access was revoked must not be queryable through the group"
    )


def test_all_members_revoked_means_no_members(monkeypatch):
    _patch_permission(monkeypatch, set())
    group = _Group([_Member(_Conn(1, "a")), _Member(_Conn(2, "b"))])

    out = asyncio.run(
        chat_binding.list_accessible_member_connections(
            _db_returning(set()), group, current_user=_User()
        )
    )

    assert out == []


def test_soft_deleted_members_are_excluded(monkeypatch):
    _patch_permission(monkeypatch, {1, 2})
    group = _Group(
        [_Member(_Conn(1, "live")), _Member(_Conn(2, "gone", deleted=1))]
    )

    out = asyncio.run(
        chat_binding.list_accessible_member_connections(
            _db_returning({1, 2}), group, current_user=_User()
        )
    )

    assert [c.id for c in out] == [1]


def test_document_members_are_permission_checked_too(monkeypatch):
    _patch_permission(monkeypatch, {3})
    group = _Group(
        [
            _Member(_Conn(2, "db", kind="mysql")),
            _Member(_Conn(3, "doc-ok", kind="document")),
            _Member(_Conn(4, "doc-revoked", kind="document")),
        ]
    )

    out = asyncio.run(
        chat_binding.list_accessible_document_members(
            _db_returning({3}), group, current_user=_User()
        )
    )

    assert [c.id for c in out] == [3]


def test_a_permission_check_error_does_not_grant_access(monkeypatch):
    async def _boom(user, connection, db):
        raise RuntimeError("permission service unavailable")

    monkeypatch.setattr(
        "utils.permissions.calculate_connection_permission", _boom, raising=True
    )
    group = _Group([_Member(_Conn(1, "a"))])

    out = asyncio.run(
        chat_binding.list_accessible_member_connections(
            _db_returning(set()), group, current_user=_User()
        )
    )

    assert out == [], "a failed permission check must not grant access"


class _Edge:
    def __init__(self, from_id, to_id, status="auto_approved"):
        self.from_connection_id = from_id
        self.from_table = "orders"
        self.from_field = "user_id"
        self.to_connection_id = to_id
        self.to_table = "users"
        self.to_field = "id"
        self.direction = "fk"
        self.confidence = 90
        self.status = status


def test_schema_card_drops_edges_to_omitted_members(monkeypatch):
    """A revoked member must not remain as a join target."""
    async def _fields(db, conn):
        return []

    monkeypatch.setattr(chat_binding, "load_schema_fields", _fields, raising=True)
    allowed = _Conn(1, "allowed")
    revoked = _Conn(2, "revoked")
    group = _Group([_Member(allowed), _Member(revoked)])
    group.join_edges = [_Edge(1, 2)]

    card = asyncio.run(
        chat_binding.build_group_schema_card(
            _db_returning({1}), group, connections=[allowed]
        )
    )

    assert [m["connection_id"] for m in card["members"]] == [1]
    assert card["join_edges"] == [], (
        "an edge that points at a member the caller cannot read must not reach the planner"
    )


def test_schema_card_keeps_edges_between_visible_members(monkeypatch):
    async def _fields(db, conn):
        return []

    monkeypatch.setattr(chat_binding, "load_schema_fields", _fields, raising=True)
    a = _Conn(1, "a")
    b = _Conn(2, "b")
    group = _Group([_Member(a), _Member(b)])
    group.join_edges = [_Edge(1, 2)]

    card = asyncio.run(
        chat_binding.build_group_schema_card(
            _db_returning({1, 2}), group, connections=[a, b]
        )
    )

    assert len(card["join_edges"]) == 1


def test_a_read_only_group_member_cannot_upload_into_a_document(monkeypatch):
    from fastapi import HTTPException

    from proactive_engine import uploads

    group = _Group([_Member(_Conn(3, "doc", kind="document"))])

    async def _load(db, group_id, *, user_id=None):
        return group

    async def _perm(user, connection, db):
        return "read"

    monkeypatch.setattr(
        "services.connection_groups.chat_binding.load_group_with_members",
        _load,
        raising=True,
    )
    monkeypatch.setattr(
        "utils.permissions.calculate_connection_permission",
        _perm,
        raising=True,
    )

    session = SimpleNamespace(group_id=1, connection_id=None)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            uploads._bound_document_connection(
                _db_returning({3}),
                session=session,
                explicit_connection_id=None,
                user=_User(),
            )
        )

    assert exc.value.status_code == 403
