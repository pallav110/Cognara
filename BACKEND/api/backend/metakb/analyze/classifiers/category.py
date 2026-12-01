"""Infer ``type/Category`` from fingerprint cardinality."""

from __future__ import annotations

from typing import Any

from metakb.analyze.classifiers._type_checks import can_be_category, is_user_owned_semantic_type
from metakb.constants import CATEGORY_DISTINCT_THRESHOLD


def field_should_be_category(
    fingerprint: dict[str, Any] | None,
    field: Any,
) -> bool:
    """Return True when fingerprint cardinality qualifies for ``type/Category``."""
    if fingerprint is None:
        return False
    global_block = fingerprint.get("global") or {}
    distinct_count = global_block.get("distinct-count")
    nil_percent = global_block.get("nil%")
    semantic_type = str(getattr(field, "semantic_type", None) or "").strip() or None
    if semantic_type is not None:
        return False
    if nil_percent is None or nil_percent >= 1:
        return False
    if distinct_count is None:
        return False
    return int(distinct_count) <= CATEGORY_DISTINCT_THRESHOLD


def infer_category_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
) -> str | None:
    """Classifier entrypoint: return ``type/Category`` when eligible."""
    if is_user_owned_semantic_type(field):
        return None
    base_type = str(getattr(field, "base_type", "") or "")
    semantic_type = str(getattr(field, "semantic_type", None) or "").strip() or None
    if not can_be_category(base_type, semantic_type):
        return None
    if not field_should_be_category(fingerprint, field):
        return None
    return "type/Category"
