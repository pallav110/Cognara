"""Phase 8: Document Intelligence API access control."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.dependencies import require_doc_intel_access


def _user(*, roles: list[str], sidebar_permissions: list[str] | None = None):
    perms_json = json.dumps(sidebar_permissions) if sidebar_permissions is not None else None
    u = SimpleNamespace(
        roles=json.dumps(roles),
        sidebar_permissions=perms_json,
    )
    u.is_admin = lambda: "admin" in roles or "superadmin" in roles
    u.is_superadmin = lambda: "superadmin" in roles

    def _has_doc_intel():
        if u.is_admin() or u.is_superadmin():
            return True
        if not perms_json:
            return False
        try:
            return "document_intelligence" in json.loads(perms_json)
        except json.JSONDecodeError:
            return False

    u.has_document_intelligence_access = _has_doc_intel
    u.company_id = "acme"
    return u


def test_admin_allowed():
    require_doc_intel_access(_user(roles=["admin"]))


def test_superadmin_allowed():
    require_doc_intel_access(_user(roles=["superadmin"]))


def test_viewer_with_sidebar_grant_allowed():
    require_doc_intel_access(
        _user(roles=["viewer"], sidebar_permissions=["document_intelligence"])
    )


def test_viewer_denied():
    with pytest.raises(HTTPException) as exc:
        require_doc_intel_access(_user(roles=["viewer"]))
    assert exc.value.status_code == 403
