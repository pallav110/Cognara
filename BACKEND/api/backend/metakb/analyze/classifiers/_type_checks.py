"""Type-hierarchy helpers shared by field classifiers."""

from __future__ import annotations

from typing import Iterable

from metakb.analyze.type_hierarchy import is_type_descendant


def base_type_matches(base_type: str, valid_base_types: Iterable[str]) -> bool:
    """Return True when ``base_type`` is a descendant of any valid base type."""
    base_type = str(base_type or "").strip()
    if not base_type:
        return False
    for valid in valid_base_types:
        valid = str(valid or "").strip()
        if not valid:
            continue
        if valid == "type/*" or is_type_descendant(base_type, valid):
            return True
    return False


def can_be_list(base_type: str, semantic_type: str | None) -> bool:
    """Return True when a field can be marked as a list/category candidate."""
    if is_type_descendant(base_type, "type/Temporal"):
        return False
    if is_type_descendant(base_type, "type/Collection"):
        return False
    if is_type_descendant(base_type, "type/Float"):
        return False
    if semantic_type in {"type/PK", "type/FK"}:
        return False
    if semantic_type and is_type_descendant(semantic_type, "type/PK"):
        return False
    if semantic_type and is_type_descendant(semantic_type, "type/FK"):
        return False
    return True


def can_be_category(base_type: str, semantic_type: str | None) -> bool:
    """Return True when a field can be marked as ``type/Category``."""
    return base_type_matches(base_type, {"type/Text", "type/TextLike"}) and can_be_list(
        base_type,
        semantic_type,
    )


def is_user_owned_semantic_type(field: object) -> bool:
    return str(getattr(field, "semantic_type_source", None) or "").strip() == "user"


def is_relation_semantic_type(semantic_type: str | None) -> bool:
    semantic_type = str(semantic_type or "").strip()
    return semantic_type in {"type/PK", "type/FK"}
