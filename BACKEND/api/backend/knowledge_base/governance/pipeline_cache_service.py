"""Redis-backed caches for KB pipeline rerun acceleration."""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List, Optional

from config.settings import (
    KB_B1_AGENT_CACHE_ENABLED,
    KB_B1_AGENT_CACHE_TTL_SECONDS,
    KB_B1_RELATIONSHIP_CONTEXT_MAX,
    KB_PROFILE_CACHE_ENABLED,
    KB_PROFILE_CACHE_TTL_SECONDS,
)
logger = logging.getLogger(__name__)

_B1_CACHEABLE_OUTPUT_KEYS = frozenset({
    "constraints",
    "metrics",
    "derivedlogic",
    "businessrules",
    "rolemappings",
    "flows",
    "kpis",
})


def composite_sop_hash(
    *,
    sop_doc_hashes: Optional[Dict[str, str]] = None,
    sop_text: str = "",
) -> str:
    """Stable hash for SOP inputs used in B1 agent cache keys."""
    hashes = sop_doc_hashes or {}
    if hashes:
        payload = "|".join(f"{name}:{digest}" for name, digest in sorted(hashes.items()))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
    normalized = (sop_text or "").strip()
    if not normalized:
        return "schema_only"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def _profile_table_key(connection_id: int, schema_fingerprint: str, table_name: str) -> str:
    return f"kb:profile:{schema_fingerprint}:{connection_id}:{table_name}"


def _agent_output_key(schema_fingerprint: str, sop_hash: str, output_key: str) -> str:
    return f"kb:b1_agent:{schema_fingerprint}:{sop_hash}:{output_key}"


async def load_cached_table_profiles(
    connection_id: int,
    schema_fingerprint: str,
    table_names: List[str],
) -> Dict[str, Dict[str, Any]]:
    """Load cached per-table profile evidence for unchanged schema reruns."""
    if not KB_PROFILE_CACHE_ENABLED or not schema_fingerprint or not table_names:
        return {}

    from services.cache import get_from_cache

    profiles: Dict[str, Dict[str, Any]] = {}
    for table_name in table_names:
        cached = await get_from_cache(_profile_table_key(connection_id, schema_fingerprint, table_name))
        if isinstance(cached, dict) and cached.get("status"):
            profiles[table_name] = cached

    if profiles:
        logger.info(
            "[STAGE2] profile cache hit connection_id=%s schema_fp=%s tables=%d/%d",
            connection_id,
            schema_fingerprint[:12],
            len(profiles),
            len(table_names),
        )
    return profiles


async def store_cached_table_profiles(
    connection_id: int,
    schema_fingerprint: str,
    table_profiles: Dict[str, Dict[str, Any]],
) -> int:
    """Persist profile evidence for future reruns with unchanged schema."""
    if not KB_PROFILE_CACHE_ENABLED or not schema_fingerprint or not table_profiles:
        return 0

    from services.cache import set_in_cache

    stored = 0
    for table_name, profile in table_profiles.items():
        if not isinstance(profile, dict) or not profile.get("status"):
            continue
        if await set_in_cache(
            _profile_table_key(connection_id, schema_fingerprint, table_name),
            profile,
            ttl=KB_PROFILE_CACHE_TTL_SECONDS,
        ):
            stored += 1

    if stored:
        logger.info(
            "[STAGE2] profile cache stored connection_id=%s schema_fp=%s tables=%d",
            connection_id,
            schema_fingerprint[:12],
            stored,
        )
    return stored


async def load_cached_agent_output(
    schema_fingerprint: str,
    sop_hash: str,
    output_key: str,
) -> Optional[List[Dict[str, Any]]]:
    if not KB_B1_AGENT_CACHE_ENABLED:
        return None
    if output_key not in _B1_CACHEABLE_OUTPUT_KEYS:
        return None
    if not schema_fingerprint or not sop_hash:
        return None

    from services.cache import get_from_cache

    cached = await get_from_cache(_agent_output_key(schema_fingerprint, sop_hash, output_key))
    if not isinstance(cached, dict):
        return None
    records = cached.get("records")
    if not isinstance(records, list):
        return None
    return [item for item in records if isinstance(item, dict)]


async def store_cached_agent_output(
    schema_fingerprint: str,
    sop_hash: str,
    output_key: str,
    records: List[Dict[str, Any]],
) -> bool:
    if not KB_B1_AGENT_CACHE_ENABLED:
        return False
    if output_key not in _B1_CACHEABLE_OUTPUT_KEYS:
        return False
    if not schema_fingerprint or not sop_hash:
        return False

    from services.cache import set_in_cache

    return await set_in_cache(
        _agent_output_key(schema_fingerprint, sop_hash, output_key),
        {"records": records},
        ttl=KB_B1_AGENT_CACHE_TTL_SECONDS,
    )


def prune_relationship_context_for_b1(
    relationships: List[Dict[str, Any]],
    *,
    max_edges: Optional[int] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Return (pruned_for_agents, full_relationships).

    Agents receive the pruned list in ``relationships``; ``relationships_all``
    keeps the full graph for validation/orphans.
    """
    full = [dict(item) for item in relationships if isinstance(item, dict)]
    limit = max_edges if max_edges is not None else KB_B1_RELATIONSHIP_CONTEXT_MAX
    if len(full) <= limit:
        return full, full

    def _score(item: Dict[str, Any]) -> float:
        for key in ("confidence", "confidence_score"):
            if key not in item or item.get(key) is None:
                continue
            try:
                return float(item[key])
            except (TypeError, ValueError):
                continue
        edge_type = str(item.get("edge_type") or item.get("relationship_type") or "").upper()
        if edge_type == "FK" or str(item.get("origin") or "").lower() == "ddl":
            return 0.95
        return 0.5

    pruned = sorted(full, key=_score, reverse=True)[:limit]
    return pruned, full


def schema_fingerprint_from_state(state: Dict[str, Any]) -> str:
    plan = state.get("plan")
    if plan is not None and getattr(plan, "schema_fingerprint", None):
        return str(plan.schema_fingerprint)
    return str(state.get("schema_fingerprint") or "")


def sop_hash_from_state(state: Dict[str, Any]) -> str:
    hashes = state.get("sop_doc_hashes") or state.get("new_sop_hashes") or {}
    if isinstance(hashes, dict) and hashes:
        return composite_sop_hash(sop_doc_hashes=hashes)
    return composite_sop_hash(sop_text=str(state.get("sop") or ""))


async def read_agent_output_cache(state: Dict[str, Any], output_key: str) -> Optional[List[Dict[str, Any]]]:
    if not state.get("kb_pipeline_cache_enabled"):
        return None
    return await load_cached_agent_output(
        schema_fingerprint_from_state(state),
        sop_hash_from_state(state),
        output_key,
    )


async def write_agent_output_cache(
    state: Dict[str, Any],
    output_key: str,
    records: List[Dict[str, Any]],
) -> None:
    if not state.get("kb_pipeline_cache_enabled"):
        return
    await store_cached_agent_output(
        schema_fingerprint_from_state(state),
        sop_hash_from_state(state),
        output_key,
        records,
    )
