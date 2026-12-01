"""Infer semantic types from text fingerprint percentages."""

from __future__ import annotations

from typing import Any

from metakb.analyze.classifiers._type_checks import (
    base_type_matches,
    is_user_owned_semantic_type,
)
from metakb.analyze.classifiers.state import ClassifierState

PERCENT_VALID_THRESHOLD = 0.95
LOWER_PERCENT_VALID_THRESHOLD = 0.7

_PERCENT_KEY_TO_SEMANTIC_TYPE: tuple[tuple[str, str, float], ...] = (
    ("percent-json", "type/SerializedJSON", PERCENT_VALID_THRESHOLD),
    ("percent-url", "type/URL", PERCENT_VALID_THRESHOLD),
    ("percent-email", "type/Email", PERCENT_VALID_THRESHOLD),
    ("percent-state", "type/State", LOWER_PERCENT_VALID_THRESHOLD),
)


def can_edit_semantic_type(field: Any, state: ClassifierState) -> bool:
    """Allow refinement when semantic type was unset at classifier-chain start."""
    if is_user_owned_semantic_type(field):
        return False
    current = str(getattr(field, "semantic_type", None) or "").strip() or None
    if current is None:
        return True
    return state.original_semantic_type is None


def infer_semantic_type_for_text_fingerprint(text_fingerprint: dict[str, Any]) -> str | None:
    """Return the first semantic type whose percentage clears its threshold."""
    for percent_key, semantic_type, threshold in _PERCENT_KEY_TO_SEMANTIC_TYPE:
        percent = text_fingerprint.get(percent_key)
        if percent is not None and float(percent) >= threshold:
            return semantic_type
    return None


def infer_text_fingerprint_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
    *,
    state: ClassifierState,
) -> str | None:
    """Classifier entrypoint: infer semantic type from text fingerprint signals."""
    if not base_type_matches(str(getattr(field, "base_type", "") or ""), {"type/Text"}):
        return None
    if not can_edit_semantic_type(field, state):
        return None
    if fingerprint is None:
        return None
    text_fingerprint = (fingerprint.get("type") or {}).get("type/Text")
    if not isinstance(text_fingerprint, dict):
        return None
    return infer_semantic_type_for_text_fingerprint(text_fingerprint)
