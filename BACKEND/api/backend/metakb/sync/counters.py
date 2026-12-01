"""Metadata sync counters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from metakb.observability.safe_logging import normalize_sensitivity_category_key


@dataclass
class MetadataSyncCounters:
    tables_observed: int = 0
    tables_created: int = 0
    tables_reactivated: int = 0
    tables_deactivated: int = 0
    fields_observed: int = 0
    fields_created: int = 0
    fields_reactivated: int = 0
    fields_deactivated: int = 0
    fields_type_changed: int = 0
    fields_capped_tables: int = 0
    relationships_observed: int = 0
    relationships_created: int = 0
    relationships_reactivated: int = 0
    relationships_deactivated: int = 0
    warehouse_statements: int = 0
    warehouse_timeouts: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "tables_observed": self.tables_observed,
            "tables_created": self.tables_created,
            "tables_reactivated": self.tables_reactivated,
            "tables_deactivated": self.tables_deactivated,
            "fields_observed": self.fields_observed,
            "fields_created": self.fields_created,
            "fields_reactivated": self.fields_reactivated,
            "fields_deactivated": self.fields_deactivated,
            "fields_type_changed": self.fields_type_changed,
            "fields_capped_tables": self.fields_capped_tables,
            "relationships_observed": self.relationships_observed,
            "relationships_created": self.relationships_created,
            "relationships_reactivated": self.relationships_reactivated,
            "relationships_deactivated": self.relationships_deactivated,
            "warehouse_statements": self.warehouse_statements,
            "warehouse_timeouts": self.warehouse_timeouts,
        }


@dataclass
class AnalyzeSyncCounters:
    tables_analyzed: int = 0
    tables_skipped: int = 0
    tables_permission_denied: int = 0
    tables_failed: int = 0
    fields_fingerprinted: int = 0
    fields_classified: int = 0
    fields_generation_skipped: int = 0
    fields_skipped: int = 0
    fields_failed: int = 0
    field_batches_failed: int = 0
    classifier_semantic_type: int = 0
    classifier_preview_disabled: int = 0
    rows_sampled: int = 0
    warehouse_statements: int = 0
    warehouse_timeouts: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "tables_analyzed": self.tables_analyzed,
            "tables_skipped": self.tables_skipped,
            "tables_permission_denied": self.tables_permission_denied,
            "tables_failed": self.tables_failed,
            "fields_fingerprinted": self.fields_fingerprinted,
            "fields_classified": self.fields_classified,
            "fields_generation_skipped": self.fields_generation_skipped,
            "fields_skipped": self.fields_skipped,
            "fields_failed": self.fields_failed,
            "field_batches_failed": self.field_batches_failed,
            "classifier_semantic_type": self.classifier_semantic_type,
            "classifier_preview_disabled": self.classifier_preview_disabled,
            "rows_sampled": self.rows_sampled,
            "warehouse_statements": self.warehouse_statements,
            "warehouse_timeouts": self.warehouse_timeouts,
        }


@dataclass
class FieldValuesSyncCounters:
    field_values_queried: int = 0
    field_values_created: int = 0
    field_values_updated: int = 0
    field_values_deleted: int = 0
    field_values_skipped: int = 0
    field_values_failed: int = 0
    field_values_ineligible_quarantined: int = 0
    warehouse_statements: int = 0
    warehouse_timeouts: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "field_values_queried": self.field_values_queried,
            "field_values_created": self.field_values_created,
            "field_values_updated": self.field_values_updated,
            "field_values_deleted": self.field_values_deleted,
            "field_values_skipped": self.field_values_skipped,
            "field_values_failed": self.field_values_failed,
            "field_values_ineligible_quarantined": self.field_values_ineligible_quarantined,
            "warehouse_statements": self.warehouse_statements,
            "warehouse_timeouts": self.warehouse_timeouts,
        }


@dataclass
class SensitivitySyncCounters:
    fields_classified: int = 0
    fields_failed: int = 0
    fields_generation_skipped: int = 0
    fields_unchanged: int = 0
    fields_policy_reevaluated: int = 0
    field_values_deleted: int = 0
    sensitivity_skipped: int = 0
    sensitivity_unknown: int = 0
    sensitivity_safe: int = 0
    sensitivity_restricted: int = 0
    sensitivity_failed: int = 0
    sensitivity_categories: dict[str, int] = field(default_factory=dict)

    def record_sensitivity_category(self, category: str | None) -> None:
        key = normalize_sensitivity_category_key(category)
        self.sensitivity_categories[key] = int(self.sensitivity_categories.get(key, 0)) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "fields_classified": self.fields_classified,
            "fields_failed": self.fields_failed,
            "fields_generation_skipped": self.fields_generation_skipped,
            "fields_unchanged": self.fields_unchanged,
            "fields_policy_reevaluated": self.fields_policy_reevaluated,
            "field_values_deleted": self.field_values_deleted,
            "sensitivity_skipped": self.sensitivity_skipped,
            "sensitivity_unknown": self.sensitivity_unknown,
            "sensitivity_safe": self.sensitivity_safe,
            "sensitivity_restricted": self.sensitivity_restricted,
            "sensitivity_failed": self.sensitivity_failed,
            "sensitivity_categories": dict(self.sensitivity_categories),
        }
