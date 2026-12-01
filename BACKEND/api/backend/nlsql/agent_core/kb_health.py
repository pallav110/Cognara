"""KB health probe — detects whether Qdrant KB has data for a company.

Result is cached per company and connection for _CACHE_TTL seconds to avoid probing
Qdrant on every request. Call invalidate_cache() after the KB pipeline
completes to force a fresh probe on the next request.
"""
import asyncio
import logging
import time

_log = logging.getLogger("nlsql.agent_core.kb_health")
_cache: dict[tuple[str, int], tuple[bool, float]] = {}
_CACHE_TTL = 60.0


async def is_kb_healthy(company_code: str, connection_id: int) -> bool:
    """Return True if the connection-scoped Qdrant KB is reachable and populated."""
    now = time.monotonic()
    cache_key = (company_code, int(connection_id))
    if cache_key in _cache:
        healthy, ts = _cache[cache_key]
        if now - ts < _CACHE_TTL:
            return healthy

    try:
        from knowledge_base.storage.qdrant_kb_store import get_qdrant_client

        def _probe() -> bool:
            from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name
            client = get_qdrant_client()
            collection_name = get_kb_collection_name(company_code, connection_id)
            if not client.collection_exists(collection_name):
                return False
            results, _ = client.scroll(
                collection_name=collection_name,
                scroll_filter={"must": [{"key": "company_code", "match": {"value": company_code}}]},
                limit=1,
                with_payload=False,
                with_vectors=False,
            )
            return len(results) > 0

        healthy = await asyncio.to_thread(_probe)
    except Exception as exc:
        _log.warning(f"[kb_health] Probe failed for {company_code!r}: {exc}")
        healthy = False

    _cache[cache_key] = (healthy, now)
    _log.info(
        "[kb_health] company=%r connection=%s → %s (TTL %ss)",
        company_code,
        connection_id,
        "healthy" if healthy else "UNAVAILABLE",
        _CACHE_TTL,
    )
    return healthy


def invalidate_cache(company_code: str | None = None, connection_id: int | None = None) -> None:
    """Bust one connection, one company, or the entire KB health cache."""
    if company_code and connection_id is not None:
        _cache.pop((company_code, int(connection_id)), None)
    elif company_code:
        for key in [key for key in _cache if key[0] == company_code]:
            _cache.pop(key, None)
    else:
        _cache.clear()
