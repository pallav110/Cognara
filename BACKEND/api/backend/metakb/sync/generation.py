"""Sync generation selection for metadata runs."""

from __future__ import annotations

from typing import Any

from metakb.constants import MetaKBEventType, MetaKBSyncMode

_METADATA_GENERATION_MODES = frozenset(
    {
        MetaKBSyncMode.METADATA.value,
        MetaKBSyncMode.METADATA_ANALYZE.value,
        MetaKBSyncMode.FULL.value,
    }
)


def should_allocate_metadata_generation(
    event_type: str,
    payload: dict[str, Any],
    requested_mode: str,
) -> bool:
    """Return True when a new monotonic generation must be allocated.

    Only metadata-bearing sync modes may bump ``current_generation``. Field-values
    refresh reuses the published generation and must not flip the catalog to
    ``running`` without a metadata publish.
    """
    if str(requested_mode) not in _METADATA_GENERATION_MODES:
        return False
    if "generation" in payload:
        return False
    if event_type == MetaKBEventType.CONNECTION_VISIBILITY_CHANGED.value:
        return False
    return True


def recovery_generation_from_payload(payload: dict[str, Any]) -> int | None:
    if "generation" not in payload:
        return None
    return int(payload.get("generation") or 0)
