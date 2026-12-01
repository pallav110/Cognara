"""
Unit tests for Task 4: Tenant Isolation & Deprecation of Un-governed Vector Writes.

Run with: pytest knowledge_base/tests/test_tenant_security.py -v
"""

from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException


class TestTenantIsolation:
    """Tests for _resolve_cc and _verify_tenant_access tenant verification helpers."""

    def test_resolve_cc_matching_tenant(self):
        from routers.hitl import _resolve_cc

        user = MagicMock()
        user.company_id = "TENANT_A"

        res = _resolve_cc("TENANT_A", user)
        assert res == "TENANT_A"

    def test_resolve_cc_mismatched_tenant_raises_403(self):
        from routers.hitl import _resolve_cc

        user = MagicMock()
        user.company_id = "TENANT_A"

        with pytest.raises(HTTPException) as exc_info:
            _resolve_cc("TENANT_B", user)

        assert exc_info.value.status_code == 403
        assert "Forbidden: requested company_code 'TENANT_B' does not match user company tenant 'TENANT_A'" in exc_info.value.detail

    def test_resolve_cc_defaults_to_user_company_id(self):
        from routers.hitl import _resolve_cc

        user = MagicMock()
        user.company_id = "TENANT_A"

        res = _resolve_cc(None, user)
        assert res == "TENANT_A"

    def test_resolve_cc_missing_company_id_raises_422(self):
        from routers.hitl import _resolve_cc

        user = MagicMock()
        user.company_id = None

        with pytest.raises(HTTPException) as exc_info:
            _resolve_cc(None, user)

        assert exc_info.value.status_code == 422

    def test_verify_tenant_access_matching(self):
        from routers.kb_creator import _verify_tenant_access

        user = MagicMock()
        user.company_id = "MAVEN"

        res = _verify_tenant_access("MAVEN", user)
        assert res == "MAVEN"

    def test_verify_tenant_access_mismatch_raises_403(self):
        from routers.kb_creator import _verify_tenant_access

        user = MagicMock()
        user.company_id = "MAVEN"

        with pytest.raises(HTTPException) as exc_info:
            _verify_tenant_access("OTHER_COMPANY", user)

        assert exc_info.value.status_code == 403
        assert "Forbidden: requested company_code 'OTHER_COMPANY' does not match user company tenant 'MAVEN'" in exc_info.value.detail
