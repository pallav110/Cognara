"""MetaKB catalog pin helpers without schema_explorer imports (avoids circular imports)."""

from __future__ import annotations

from typing import Any

# Main-path grounding may overwrite router pins with live/unavailable before fallback.
STALE_MAIN_PATH_CATALOG_SOURCES = frozenset(
    {
        "",
        "unavailable",
        "live",
        "live+published_snapshot",
        "published_snapshot",
    }
)


def jev_pins_from_state(state: Any) -> dict[str, Any] | None:
    """Recover Jev Luna router pins when main-path grounding overwrote catalog_source."""
    fingerprint = state.get("jev_catalog_fingerprint")
    if not fingerprint:
        return None
    snapshot_id = str(state.get("snapshot_id") or "")
    if not snapshot_id:
        snapshot_id = str(fingerprint)[:12]
    return {
        "catalog_source": "jev_luna",
        "jev_catalog_fingerprint": fingerprint,
        "jev_compiler_version": state.get("jev_compiler_version"),
        "metakb_scope_fingerprint": state.get("metakb_scope_fingerprint"),
        "metakb_omissions": list(state.get("metakb_omissions") or []),
        "snapshot_id": snapshot_id,
    }


def should_restore_jev_catalog_source(state: Any) -> bool:
    source = str(state.get("catalog_source") or "")
    if source == "jev_luna":
        return False
    if jev_pins_from_state(state) is None:
        return False
    if str(state.get("direct_fallback_reason") or "") == "metakb_catalog":
        return True
    if state.get("direct_simple_nlsql_fallback"):
        return True
    return source in STALE_MAIN_PATH_CATALOG_SOURCES


def metakb_pins_from_state(state: Any) -> dict[str, Any] | None:
    """Recover MetaKB router pins when main-path grounding overwrote catalog_source."""
    catalog_id = state.get("metakb_catalog_id")
    snapshot_fp = state.get("metakb_snapshot_fingerprint")
    if catalog_id is None or not snapshot_fp:
        return None
    snapshot_id = str(state.get("snapshot_id") or "")
    if not snapshot_id:
        snapshot_id = str(snapshot_fp)[:12]
    omissions = state.get("metakb_omissions") or []
    if omissions and not isinstance(omissions[0], dict):
        omissions = [item.to_dict() for item in omissions]
    return {
        "catalog_source": "metakb",
        "metakb_catalog_id": catalog_id,
        "metakb_generation": state.get("metakb_generation"),
        "metakb_snapshot_fingerprint": snapshot_fp,
        "metakb_scope_fingerprint": state.get("metakb_scope_fingerprint"),
        "metakb_omissions": list(omissions),
        "snapshot_id": snapshot_id,
    }


def metakb_visible_catalog_tables(state: Any) -> list[str]:
    """Tables for MetaKB explorer/catalog scope: full visible catalog, not is_selected subset."""
    available = [str(t) for t in (state.get("available_tables") or []) if str(t).strip()]
    if available:
        return available
    return [str(t) for t in (state.get("effective_tables") or []) if str(t).strip()]


def should_restore_metakb_catalog_source(state: Any) -> bool:
    """True when fallback should use MetaKB despite a stale main-path catalog_source."""
    source = str(state.get("catalog_source") or "")
    if source == "metakb":
        return False
    if metakb_pins_from_state(state) is None:
        return False
    if str(state.get("direct_fallback_reason") or "") == "metakb_catalog":
        return True
    if state.get("direct_simple_nlsql_fallback"):
        return True
    # Reactive fallback: main-path grounding failed (e.g. embeddings/LLM provider
    # unavailable) and overwrote catalog_source with a live/unavailable value while
    # the router's MetaKB pins are still in state. Restore them so the fallback runs
    # against the published catalog instead of reporting it unavailable.
    return source in STALE_MAIN_PATH_CATALOG_SOURCES
