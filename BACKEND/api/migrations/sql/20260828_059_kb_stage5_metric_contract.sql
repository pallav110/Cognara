-- Stage 5: complete governed metric definition contract.
-- Schema-only by design: do not backfill legacy/AI-derived metric meaning here.
-- Existing metrics remain nullable and must pass Gate 2 completeness validation
-- before they can advance to final review.

ALTER TABLE kb_knowledge_rules
    ADD COLUMN synonyms_json TEXT NULL AFTER null_handling,
    ADD COLUMN base_entity VARCHAR(255) NULL AFTER synonyms_json,
    ADD COLUMN entity_grain TEXT NULL AFTER base_entity,
    ADD COLUMN valid_dimensions_json TEXT NULL AFTER entity_grain,
    ADD COLUMN default_filters_json TEXT NULL AFTER valid_dimensions_json,
    ADD COLUMN exclusions_json TEXT NULL AFTER default_filters_json,
    ADD COLUMN time_field VARCHAR(255) NULL AFTER exclusions_json,
    ADD COLUMN time_basis VARCHAR(64) NULL AFTER time_field,
    ADD COLUMN currency VARCHAR(32) NULL AFTER time_basis,
    ADD COLUMN unit VARCHAR(64) NULL AFTER currency,
    ADD COLUMN duplicate_handling VARCHAR(64) NULL AFTER unit,
    ADD COLUMN definition_owner VARCHAR(255) NULL AFTER duplicate_handling,
    ADD COLUMN validation_cases_json TEXT NULL AFTER definition_owner;
