"""Choose full NL-SQL graph vs MetaKB catalog-direct chat."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

_log = logging.getLogger("simple_nlsql.chat_routing")

_EMBED_PROBE_TTL_SECONDS = 120
_embed_probe_cache: dict[str, tuple[float, bool]] = {}

# Engines with no SQL dialect. The full NL-SQL graph only emits SQL, so routing a
# document engine into it produces MySQL-flavoured SQL that cannot run. Mongo
# connections must always take the catalog-direct Mongo planner.
_NON_SQL_ENGINES = frozenset({"mongodb", "mongo"})


def _embedding_probe_cache_key(company_code: str, connection_id: int) -> str:
    return f"{company_code}:{connection_id}"


def _embedding_error_is_quota(exc: Exception) -> bool:
    err = str(exc).lower()
    return (
        "429" in str(exc)
        or "resource_exhausted" in err
        or "prepayment credits" in err
        or "quota" in err
    )


async def kb_embeddings_available(
    *,
    company_code: str,
    connection_id: int,
) -> bool:
    """Best-effort probe that query-time embeddings can run (quota/credits)."""
    key = _embedding_probe_cache_key(company_code, connection_id)
    now = time.monotonic()
    cached = _embed_probe_cache.get(key)
    if cached is not None and now - cached[0] < _EMBED_PROBE_TTL_SECONDS:
        return cached[1]

    ok = False
    try:
        from services.vector_db import get_gemini_embeddings

        await asyncio.to_thread(
            get_gemini_embeddings,
            ["kb routing probe"],
            task_type="RETRIEVAL_QUERY",
        )
        ok = True
    except Exception as exc:
        ok = not _embedding_error_is_quota(exc)
        if not ok:
            _log.warning(
                "KB embedding probe failed (quota) company=%s connection=%s: %s",
                company_code,
                connection_id,
                exc,
            )
        else:
            _log.debug(
                "KB embedding probe failed (non-quota) company=%s connection=%s: %s",
                company_code,
                connection_id,
                exc,
            )

    _embed_probe_cache[key] = (now, ok)
    return ok


def metakb_catalog_direct_allowed(
    *,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any] | None,
    nlsql_ready: bool,
) -> bool:
    """MetaKB catalog-direct is only for published KB when embeddings are unavailable.

    When the governed KB pipeline is not complete, callers must use Jev-Luna instead.
    """
    if not nlsql_ready:
        return False
    if catalog_snapshot is None:
        return False
    return str((catalog_pins or {}).get("catalog_source") or "") == "metakb"


async def should_use_full_nlsql_graph(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    query: str,
    db_type: str = "",
) -> tuple[bool, dict[str, Any]]:
    """
    Return True only when governed KB is fully ready and embeddings are available.

    When False and ``nlsql_ready`` is also False, route to Jev-Luna (not catalog-direct).
    When False but ``nlsql_ready`` is True, catalog-direct may run if embeddings failed.

    ``db_type`` short-circuits to False for document engines: the graph only
    emits SQL, so a governed-KB-ready Mongo connection would otherwise be
    routed into an SQL graph that answers with unusable MySQL.
    """
    meta: dict[str, Any] = {
        "nlsql_ready": False,
        "embeddings_available": False,
        "gate_allowed": False,
    }
    if str(db_type or "").strip().lower() in _NON_SQL_ENGINES:
        meta["skipped_non_sql_engine"] = str(db_type or "").strip().lower()
        return False, meta
    if not company_code or connection_id <= 0:
        return False, meta

    from knowledge_base.governance.readiness_service import (
        classify_query_needs_analytics_lite,
        compute_connection_readiness,
        gate_nlsql_allowed,
    )

    readiness = await compute_connection_readiness(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    meta["nlsql_ready"] = bool(readiness.nlsql_ready)
    meta["readiness"] = readiness

    needs_analytics = await classify_query_needs_analytics_lite(query)
    meta["needs_analytics"] = needs_analytics
    allowed, block_reasons = gate_nlsql_allowed(
        readiness,
        needs_analytics=needs_analytics,
    )
    meta["gate_allowed"] = allowed
    meta["block_reasons"] = list(block_reasons or [])

    if not readiness.nlsql_ready or not allowed:
        return False, meta

    embeddings_ok = await kb_embeddings_available(
        company_code=company_code,
        connection_id=connection_id,
    )
    meta["embeddings_available"] = embeddings_ok
    return embeddings_ok, meta


def is_mongo_db_type(db_type: str | None) -> bool:
    return str(db_type or "").strip().lower() in _NON_SQL_ENGINES


async def resolve_mongo_turn_route(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    query: str,
    db_type: str,
) -> tuple[str | None, dict[str, Any]]:
    """
    Mongo analytics path for main chat (never the SQL LangGraph).

    Returns:
        ``mongo_kb`` — governed KB ready + gate allows analytics (MetaKB/mongo KB path).
        ``mongo_jev`` — Jev-Luna schema fallback (KB not ready or blocked).
        ``None`` — not a Mongo engine.
    """
    if not is_mongo_db_type(db_type):
        return None, {}

    from knowledge_base.governance.readiness_service import (
        classify_query_needs_analytics_lite,
        compute_connection_readiness,
        gate_nlsql_allowed,
    )

    meta: dict[str, Any] = {"skipped_non_sql_engine": str(db_type or "").strip().lower()}
    readiness = await compute_connection_readiness(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    meta["nlsql_ready"] = bool(readiness.nlsql_ready)
    meta["readiness"] = readiness
    needs_analytics = await classify_query_needs_analytics_lite(query)
    meta["needs_analytics"] = needs_analytics
    allowed, block_reasons = gate_nlsql_allowed(
        readiness,
        needs_analytics=needs_analytics,
    )
    meta["gate_allowed"] = allowed
    meta["block_reasons"] = list(block_reasons or [])

    if meta["nlsql_ready"] and allowed:
        return "mongo_kb", meta
    return "mongo_jev", meta


__all__ = [
    "is_mongo_db_type",
    "kb_embeddings_available",
    "metakb_catalog_direct_allowed",
    "resolve_mongo_turn_route",
    "should_use_full_nlsql_graph",
]
