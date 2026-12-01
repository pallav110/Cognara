"""Shared classifier state and result types."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ClassifierState:
    original_semantic_type: str | None
    original_preview_display: int
    table_has_name_field: bool = False


@dataclass(frozen=True, slots=True)
class ClassifierOutcome:
    semantic_type: str | None = None
    preview_display: int | None = None
    has_field_values: str | None = None
