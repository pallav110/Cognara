"""Regression tests for HITL tenant isolation on the version-history endpoints.

`kb_versions_history` is a single global Qdrant collection for the whole
install: the payload has no company field, and `data_snapshot` holds the full
record state of whichever tenant wrote it.

Several HITL endpoints read that collection and were unauthenticated:

    GET /hitl/versions
    GET /hitl/versions/all
    GET /hitl/versions/{entry_id}/{version_number}
    GET /hitl/qdrant/versions/search
    GET /hitl/qdrant/versions/count
    GET /hitl/qdrant/versions/{entry_id}
    GET /hitl/activity
    GET /hitl/stats/activity
    GET /hitl/{agent}/records/{id}/versions
    POST /hitl/ai/generate-form

Any caller could read any tenant's knowledge records, and `POST
/ai/generate-form` was an unauthenticated LLM endpoint.

These tests assert the *routing* contract -- that the endpoints require a
user and that the tenant's own record ids gate what is returned -- without
needing a live Qdrant instance.
"""
from __future__ import annotations

import inspect

import pytest
from fastapi import HTTPException

from routers import hitl as hitl_router


# --- routing contract ------------------------------------------------------

TENANT_SCOPED_ENDPOINTS = [
    ("/activity", hitl_router.get_activity),
    ("/{agent}/records/{id}/versions", hitl_router.get_record_versions),
    ("/qdrant/versions/search", hitl_router.search_qdrant_versions),
    ("/qdrant/versions/count", hitl_router.count_qdrant_versions),
    ("/qdrant/versions/{entry_id}", hitl_router.get_qdrant_versions),
    ("/versions/{entry_id}/{version_number}", hitl_router.get_specific_version),
    ("/versions", hitl_router.get_versions),
    ("/versions/all", hitl_router.get_all_versions),
    ("/stats/activity", hitl_router.get_activity_stats),
]


@pytest.mark.parametrize("path,func", TENANT_SCOPED_ENDPOINTS, ids=[p for p, _ in TENANT_SCOPED_ENDPOINTS])
def test_endpoint_requires_authentication(path, func):
    """A tenant-data endpoint must not be reachable without a user."""
    params = inspect.signature(func).parameters
    assert "current_user" in params, f"{path} does not take a current_user"
    default = params["current_user"].default
    assert default is not inspect.Parameter.empty, f"{path} current_user has no dependency"
    # The dependency must be the auth dependency, not a plain default.
    assert getattr(default, "dependency", None) is not None, (
        f"{path} current_user is not wired to an auth dependency"
    )


def test_generate_form_requires_authentication():
    """POST /ai/generate-form was an unauthenticated LLM endpoint."""
    params = inspect.signature(hitl_router.ai_generate_form).parameters
    assert "current_user" in params
    assert getattr(params["current_user"].default, "dependency", None) is not None


# --- tenant resolution -----------------------------------------------------

class _User:
    def __init__(self, company_id):
        self.company_id = company_id


def test_resolve_cc_rejects_a_mismatched_company_code():
    with pytest.raises(HTTPException) as exc:
        hitl_router._resolve_cc("other-tenant", _User("my-tenant"))
    assert exc.value.status_code == 403


def test_resolve_cc_returns_the_users_tenant():
    assert hitl_router._resolve_cc(None, _User("my-tenant")) == "my-tenant"
    assert hitl_router._resolve_cc("my-tenant", _User("my-tenant")) == "my-tenant"


def test_resolve_cc_requires_a_company_when_the_user_has_none():
    with pytest.raises(HTTPException) as exc:
        hitl_router._resolve_cc(None, _User(""))
    assert exc.value.status_code == 422


# --- record ownership gate -------------------------------------------------

def test_ensure_record_in_tenant_rejects_a_record_the_tenant_does_not_own(monkeypatch):
    monkeypatch.setattr(
        "services.vector_db.get_hitl_record",
        lambda company_code, agent, record_id: None,
    )
    with pytest.raises(HTTPException) as exc:
        hitl_router._ensure_record_in_tenant("my-tenant", "agent1", "a1-999")
    assert exc.value.status_code == 404


def test_ensure_record_in_tenant_accepts_a_record_the_tenant_owns(monkeypatch):
    monkeypatch.setattr(
        "services.vector_db.get_hitl_record",
        lambda company_code, agent, record_id: {"record_id": record_id},
    )
    hitl_router._ensure_record_in_tenant("my-tenant", "agent1", "a1-1")


# --- version listing is filtered to the tenant ------------------------------

class _FakeQdrant:
    def __init__(self, payloads):
        self._payloads = payloads
        self.client = self

    def scroll(self, collection_name=None, scroll_filter=None, limit=10000, **kwargs):
        return ([type("P", (), {"payload": p})() for p in self._payloads], None)


def test_versions_listing_drops_other_tenants_records(monkeypatch):
    """Only rows whose entry_id belongs to the tenant may be returned."""
    payloads = [
        {"entry_id": "a1-mine", "version_number": 1, "timestamp": "2024-01-02",
         "data_snapshot": {"secret": "mine"}},
        {"entry_id": "a1-theirs", "version_number": 1, "timestamp": "2024-01-01",
         "data_snapshot": {"secret": "theirs"}},
    ]
    monkeypatch.setattr(
        hitl_router, "get_qdrant", lambda: _FakeQdrant(payloads)
    )
    monkeypatch.setattr(
        hitl_router, "_tenant_record_ids", lambda company_code: {"a1-mine"}
    )

    out = hitl_router._get_all_versions_data(1, 50, company_code="my-tenant")

    assert out["total"] == 1
    assert out["items"][0]["entry_id"] == "a1-mine"
    assert "theirs" not in str(out)
