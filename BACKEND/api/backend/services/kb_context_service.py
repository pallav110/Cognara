"""Shared, boundary-safe access to KB (knowledge base) records.

`simple_nlsql` is deliberately isolated: it must not import `nlsql`
internals, which is enforced by `simple_nlsql/tests/test_import_boundary.py`.
The Mongo planner still wants KB metrics and business rules, and those live
behind `nlsql.agent_core.kb_adapter.KBAdapter`.

This module is the seam. The `nlsql` dependency is imported *here*, in one
place, so:

- `simple_nlsql` calls this service and never sees `nlsql.agent_core`.
- `nlsql` can keep using `KBAdapter` directly.
- The boundary test keeps passing, and the isolation the team asked for is
  preserved rather than worked around.

Every call is fail-open: a KB outage returns an empty result instead of
raising into the chat stream.
"""
from __future__ import annotations

import logging
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)


def _adapter():
    """Build a `KBAdapter`, or `None` if the KB stack is unavailable."""
    try:
        from nlsql.agent_core.kb_adapter import KBAdapter
    except Exception as exc:  # noqa: BLE001
        logger.warning("KB adapter unavailable: %s", exc)
        return None
    try:
        return KBAdapter()
    except Exception as exc:  # noqa: BLE001
        logger.warning("KB adapter could not be constructed: %s", exc)
        return None


async def fetch_metrics(
    *,
    query: str,
    company_code: str,
    connection_id: Any,
    tables: Optional[Sequence[str]] = None,
    top_k: int = 15,
) -> list[Any]:
    """KB metrics relevant to `query`. Empty list on any failure."""
    metrics, _status = await fetch_metrics_with_status(
        query=query,
        company_code=company_code,
        connection_id=connection_id,
        tables=tables,
        top_k=top_k,
    )
    return metrics


async def fetch_metrics_with_status(
    *,
    query: str,
    company_code: str,
    connection_id: Any,
    tables: Optional[Sequence[str]] = None,
    top_k: int = 15,
) -> tuple[list[Any], str]:
    """KB metrics plus a status string.

    The status is ``"ok"``, ``"embedding_unavailable"`` or ``"error"``. The
    embedding case is distinct from a plain failure: it means the KB stack
    is up but the embedding provider is down, so the caller can degrade
    differently.
    """
    if not company_code or connection_id in (None, ""):
        return [], "missing_scope"
    adapter = _adapter()
    if adapter is None:
        return [], "error"
    try:
        metrics = await adapter.get_metrics(
            query,
            company_code,
            connection_id,
            list(tables or []),
            top_k=top_k,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("KB metric retrieval failed (fail-open): %s", exc)
        if getattr(adapter, "embedding_unavailable", False):
            return [], "embedding_unavailable"
        return [], "error"
    return list(metrics or []), "ok"


async def fetch_business_rules(
    *,
    query: str,
    company_code: str,
    connection_id: Any,
    top_k: int = 10,
) -> list[Any]:
    """KB business rules relevant to `query`. Empty list on any failure."""
    rules, _status = await fetch_business_rules_with_status(
        query=query,
        company_code=company_code,
        connection_id=connection_id,
        top_k=top_k,
    )
    return rules


async def fetch_business_rules_with_status(
    *,
    query: str,
    company_code: str,
    connection_id: Any,
    top_k: int = 10,
) -> tuple[list[Any], str]:
    """KB business rules plus a status string (see `fetch_metrics_with_status`)."""
    if not company_code or connection_id in (None, ""):
        return [], "missing_scope"
    adapter = _adapter()
    if adapter is None:
        return [], "error"
    try:
        rules = await adapter.get_business_rules(
            query,
            company_code,
            connection_id,
            top_k=top_k,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("KB business-rule retrieval failed (fail-open): %s", exc)
        if getattr(adapter, "embedding_unavailable", False):
            return [], "embedding_unavailable"
        return [], "error"
    return list(rules or []), "ok"


async def fetch_kb_context(
    *,
    question: str,
    company_code: str,
    connection_id: Any,
    collection_names: Optional[Sequence[str]] = None,
    top_k_metrics: int = 8,
    top_k_rules: int = 5,
) -> tuple[list[Any], list[Any]]:
    """Metrics and rules for `question`.

    Returns `(metrics, rules)`. Both lists are empty on any failure -- the
    caller decides how to degrade.
    """
    tables = [str(t).strip() for t in (collection_names or []) if str(t).strip()]
    search_tables = tables or ["*"]
    metrics, _status = await fetch_metrics_with_status(
        query=question,
        company_code=company_code,
        connection_id=connection_id,
        tables=search_tables,
        top_k=top_k_metrics,
    )
    rules, _status = await fetch_business_rules_with_status(
        query=question,
        company_code=company_code,
        connection_id=connection_id,
        top_k=top_k_rules,
    )
    return metrics, rules
