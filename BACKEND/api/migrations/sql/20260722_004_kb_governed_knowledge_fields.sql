-- =============================================================================
-- Migration: 20260722_004_kb_governed_knowledge_fields.sql
-- Description: Add governed staging, validation, evidence, and identity fields.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

ALTER TABLE kb_knowledge_entities
    ADD COLUMN record_key VARCHAR(512) NULL AFTER run_id;

ALTER TABLE kb_knowledge_entities
    ADD COLUMN governance_state VARCHAR(32) NULL AFTER approval_status;

ALTER TABLE kb_knowledge_entities
    ADD COLUMN source_claim_ids_json LONGTEXT NULL AFTER evidence_json;

ALTER TABLE kb_knowledge_entities
    ADD COLUMN validation_json LONGTEXT NULL AFTER source_claim_ids_json;

ALTER TABLE kb_knowledge_entities
    ADD COLUMN resolution_json LONGTEXT NULL AFTER validation_json;

ALTER TABLE kb_knowledge_entities
    ADD COLUMN profile_json LONGTEXT NULL AFTER resolution_json;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN record_key VARCHAR(512) NULL AFTER run_id;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN governance_state VARCHAR(32) NULL AFTER approval_status;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN source_claim_ids_json LONGTEXT NULL AFTER evidence_json;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN validation_json LONGTEXT NULL AFTER source_claim_ids_json;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN resolution_json LONGTEXT NULL AFTER validation_json;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN relationship_semantics_json LONGTEXT NULL AFTER resolution_json;

ALTER TABLE kb_knowledge_relationships
    ADD COLUMN policy_version VARCHAR(64) NULL AFTER relationship_semantics_json;

ALTER TABLE kb_knowledge_rules
    ADD COLUMN record_key VARCHAR(512) NULL AFTER run_id;

ALTER TABLE kb_knowledge_rules
    ADD COLUMN governance_state VARCHAR(32) NULL AFTER approval_status;

ALTER TABLE kb_knowledge_rules
    ADD COLUMN source_claim_ids_json LONGTEXT NULL AFTER evidence_json;

ALTER TABLE kb_knowledge_rules
    ADD COLUMN validation_json LONGTEXT NULL AFTER source_claim_ids_json;

ALTER TABLE kb_knowledge_rules
    ADD COLUMN resolution_json LONGTEXT NULL AFTER validation_json;

ALTER TABLE kb_knowledge_rules
    ADD COLUMN dependency_keys_json LONGTEXT NULL AFTER resolution_json;

CREATE INDEX ix_kb_entities_record_current
    ON kb_knowledge_entities (company_code, connection_id, record_key, is_current);

CREATE INDEX ix_kb_relationships_record_current
    ON kb_knowledge_relationships (company_code, connection_id, record_key, is_current);

CREATE INDEX ix_kb_rules_record_current
    ON kb_knowledge_rules (company_code, connection_id, record_key, is_current);

CREATE INDEX ix_kb_relationships_publishable
    ON kb_knowledge_relationships (company_code, connection_id, approval_status, governance_state, is_current);

CREATE INDEX ix_kb_entities_run_record
    ON kb_knowledge_entities (company_code, connection_id, run_id, record_key);

CREATE INDEX ix_kb_relationships_run_record
    ON kb_knowledge_relationships (company_code, connection_id, run_id, record_key);

CREATE INDEX ix_kb_rules_run_record
    ON kb_knowledge_rules (company_code, connection_id, run_id, record_key);
