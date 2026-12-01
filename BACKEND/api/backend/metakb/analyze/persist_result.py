"""Result types for analyze persistence."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class FieldAnalysisPersistResult:
    succeeded: int = 0
    failed: int = 0
    classified: int = 0
    generation_skipped: int = 0
    classifier_semantic_type: int = 0
    classifier_preview_disabled: int = 0
