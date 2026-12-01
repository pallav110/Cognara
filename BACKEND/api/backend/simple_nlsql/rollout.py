"""Progressive rollout gates for MetaKB-backed simple_nlsql (Phase 2E)."""

from __future__ import annotations

from simple_nlsql.settings import (
    SIMPLE_NLSQL_CONNECTION_ALLOWLIST,
    SIMPLE_NLSQL_METAKB_DEFAULT_ON,
    SIMPLE_NLSQL_TENANT_ALLOWLIST,
)


def metakb_simple_nlsql_rollout_enabled(
    company_code: str,
    connection_id: int | str,
) -> bool:
    """Return True when MetaKB-backed simple_nlsql may bypass the governed path."""
    if SIMPLE_NLSQL_METAKB_DEFAULT_ON:
        return True
    conn_key = str(connection_id or "").strip()
    if conn_key and conn_key in SIMPLE_NLSQL_CONNECTION_ALLOWLIST:
        return True
    tenant = str(company_code or "").strip()
    if tenant and tenant in SIMPLE_NLSQL_TENANT_ALLOWLIST:
        return True
    return False


__all__ = ["metakb_simple_nlsql_rollout_enabled"]
