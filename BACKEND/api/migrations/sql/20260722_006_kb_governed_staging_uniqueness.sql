-- =============================================================================
-- Migration: 20260722_006_kb_governed_staging_uniqueness.sql
-- Description: Add idempotency constraints for governed KB staging rows.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

CREATE UNIQUE INDEX uq_kb_entities_run_record
    ON kb_knowledge_entities (company_code, connection_id, run_id, record_key);

CREATE UNIQUE INDEX uq_kb_relationships_run_record
    ON kb_knowledge_relationships (company_code, connection_id, run_id, record_key);

CREATE UNIQUE INDEX uq_kb_rules_run_record
    ON kb_knowledge_rules (company_code, connection_id, run_id, record_key);
