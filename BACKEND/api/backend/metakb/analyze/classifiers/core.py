"""Run the ordered field classifier chain."""

from __future__ import annotations

import logging
from typing import Any, Callable

from metakb.analyze.classifiers.category import infer_category_classifier
from metakb.analyze.classifiers.name import infer_semantic_type_by_name_classifier
from metakb.analyze.classifiers.no_preview import infer_no_preview_classifier
from metakb.analyze.classifiers.state import ClassifierOutcome, ClassifierState
from metakb.analyze.classifiers.text_fingerprint import infer_text_fingerprint_classifier

logger = logging.getLogger(__name__)


ClassifierFn = Callable[[Any, dict[str, Any] | None, ClassifierState], ClassifierOutcome | None]


def _apply_semantic_type(field: Any, semantic_type: str | None) -> None:
    if semantic_type is None:
        return
    field.semantic_type = semantic_type


def _apply_preview_display(field: Any, preview_display: bool | None) -> None:
    if preview_display is None:
        return
    field.preview_display = 1 if preview_display else 0


def _run_name_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
    state: ClassifierState,
) -> ClassifierOutcome | None:
    semantic_type = infer_semantic_type_by_name_classifier(field, fingerprint)
    if semantic_type is None:
        return None
    if semantic_type == "type/Name" and state.table_has_name_field:
        return None
    _apply_semantic_type(field, semantic_type)
    return ClassifierOutcome(semantic_type=semantic_type)


def _run_category_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
    state: ClassifierState,
) -> ClassifierOutcome | None:
    semantic_type = infer_category_classifier(field, fingerprint)
    if semantic_type is None:
        return None
    _apply_semantic_type(field, semantic_type)
    field.has_field_values = "list"
    return ClassifierOutcome(semantic_type=semantic_type, has_field_values="list")


def _run_no_preview_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
    state: ClassifierState,
) -> ClassifierOutcome | None:
    preview_display = infer_no_preview_classifier(field, fingerprint)
    if preview_display is None:
        return None
    _apply_preview_display(field, preview_display)
    return ClassifierOutcome(preview_display=0)


def _run_text_fingerprint_classifier(
    field: Any,
    fingerprint: dict[str, Any] | None,
    state: ClassifierState,
) -> ClassifierOutcome | None:
    semantic_type = infer_text_fingerprint_classifier(field, fingerprint, state=state)
    if semantic_type is None:
        return None
    _apply_semantic_type(field, semantic_type)
    return ClassifierOutcome(semantic_type=semantic_type)


CLASSIFIERS: tuple[ClassifierFn, ...] = (
    _run_name_classifier,
    _run_category_classifier,
    _run_no_preview_classifier,
    _run_text_fingerprint_classifier,
)


def run_classifiers(
    field: Any,
    fingerprint: dict[str, Any] | None,
    *,
    table_has_name_field: bool = False,
) -> ClassifierOutcome:
    """Run all classifiers in order and return the aggregate outcome."""
    before_semantic = str(getattr(field, "semantic_type", None) or "").strip() or None
    before_preview = int(getattr(field, "preview_display", 1) or 0)
    before_has_field_values = str(getattr(field, "has_field_values", "none") or "none").strip().lower()
    state = ClassifierState(
        original_semantic_type=before_semantic,
        original_preview_display=before_preview,
        table_has_name_field=table_has_name_field,
    )

    for classifier in CLASSIFIERS:
        try:
            result = classifier(field, fingerprint, state)
        except Exception:
            logger.warning(
                "MetaKB classifier failed field_id=%s classifier=%s",
                getattr(field, "id", None),
                getattr(classifier, "__name__", classifier),
                exc_info=True,
            )
            continue
        if result is not None and result.semantic_type == "type/Name":
            state.table_has_name_field = True

    after_semantic = str(getattr(field, "semantic_type", None) or "").strip() or None
    after_preview = int(getattr(field, "preview_display", 1) or 0)
    after_has_field_values = str(getattr(field, "has_field_values", "none") or "none").strip().lower()
    return ClassifierOutcome(
        semantic_type=after_semantic if after_semantic != before_semantic else None,
        preview_display=after_preview if after_preview != before_preview else None,
        has_field_values=(
            after_has_field_values if after_has_field_values != before_has_field_values else None
        ),
    )


def run_classifiers_for_fields(
    fields: list[Any],
    fingerprints: dict[int, dict[str, Any] | None],
    *,
    table_has_name_field: bool = False,
) -> tuple[dict[int, ClassifierOutcome], bool]:
    """Classify a batch of fields. Returns outcomes and whether table now has a Name field."""
    outcomes: dict[int, ClassifierOutcome] = {}
    has_name = table_has_name_field
    for field in fields:
        field_id = int(field.id)
        fingerprint = fingerprints.get(field_id)
        outcome = run_classifiers(
            field,
            fingerprint,
            table_has_name_field=has_name,
        )
        outcomes[field_id] = outcome
        if str(getattr(field, "semantic_type", None) or "").strip() == "type/Name":
            has_name = True
    return outcomes, has_name
