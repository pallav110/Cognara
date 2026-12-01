"""MetaKB sync mode helpers."""

from __future__ import annotations

from typing import Any

from metakb.constants import MetaKBEventType, MetaKBSyncMode

_ANALYZE_MODES = frozenset(
    {
        MetaKBSyncMode.METADATA_ANALYZE.value,
        MetaKBSyncMode.FULL.value,
    }
)

_REFINGERPRINT_SYNC_TRIGGERS = frozenset(
    {
        "scheduled_metadata",
        "manual_schema",
        "manual_full",
    }
)


def mode_includes_analyze(requested_mode: str) -> bool:
    return str(requested_mode) in _ANALYZE_MODES


def should_opportunistic_refingerprint(
    *,
    requested_mode: str,
    event_type: str | None = None,
    payload: dict[str, Any] | None = None,
    catalog: Any | None = None,
) -> bool:
    """Return True when analyze should run the bounded opportunistic refingerprint pass.

    Guide §5.3: scheduled metadata runs perform metadata → analyze with optional
    opportunistic refingerprint. Initial connection sync and visibility-scope
    reconciliation skip it because incremental fingerprinting already covers
    changed fields.
    """
    if not mode_includes_analyze(requested_mode):
        return False

    payload = payload if payload is not None else {}
    if "refingerprint" in payload:
        return bool(payload.get("refingerprint"))

    sync_trigger = str(payload.get("sync_trigger") or "").strip().lower()
    if sync_trigger in _REFINGERPRINT_SYNC_TRIGGERS:
        return True

    event_type = str(event_type or "").strip()
    if event_type in {
        MetaKBEventType.CONNECTION_CREATED.value,
        MetaKBEventType.CONNECTION_VISIBILITY_CHANGED.value,
    }:
        return False

    if catalog is not None and getattr(catalog, "last_analyze_at", None) is None:
        return False
    return True


def mode_is_field_values_only(requested_mode: str) -> bool:
    return str(requested_mode) == MetaKBSyncMode.FIELD_VALUES.value


def mode_includes_sensitivity(requested_mode: str) -> bool:
    return str(requested_mode) == MetaKBSyncMode.FULL.value


def mode_includes_field_values(requested_mode: str) -> bool:
    return str(requested_mode) in {
        MetaKBSyncMode.FULL.value,
        MetaKBSyncMode.FIELD_VALUES.value,
    }


def catalog_agent_eager_values_enabled(catalog: Any | None) -> bool:
    if catalog is None:
        return False
    return bool(int(getattr(catalog, "agent_eager_values", 0) or 0) == 1)


def mode_defers_generation_publication(requested_mode: str) -> bool:
    """Return True when ``completed_generation`` must wait for later phases."""
    return mode_includes_sensitivity(requested_mode)
