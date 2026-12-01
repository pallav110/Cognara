"""Disable table preview for long plain-text fields."""

from __future__ import annotations

from typing import Any

from metakb.analyze.classifiers._type_checks import base_type_matches
from metakb.constants import NO_PREVIEW_AVERAGE_LENGTH_THRESHOLD


def infer_no_preview_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
) -> bool | None:
    """Return False to disable preview display, or None when unchanged."""
    base_type = str(getattr(field, "base_type", "") or "")
    semantic_type = str(getattr(field, "semantic_type", None) or "").strip() or None
    if not base_type_matches(base_type, {"type/Text"}):
        return None
    if semantic_type not in {None, "type/SerializedJSON"}:
        return None
    if fingerprint is None:
        return None
    average_length = (fingerprint.get("type") or {}).get("type/Text", {}).get("average-length")
    if average_length is None:
        return None
    if float(average_length) > NO_PREVIEW_AVERAGE_LENGTH_THRESHOLD:
        return False
    return None
