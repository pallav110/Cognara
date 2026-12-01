-- =============================================================================
-- Migration: 20260721_002_kb_knowledge_master.sql
-- Description: Create master relational tables for Knowledge Base entities,
--              relationships, and rules (RDBMS-First Master Store).
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

-- 1. kb_knowledge_entities (Tables & Columns master store)
CREATE TABLE IF NOT EXISTS kb_knowledge_entities (
    id                   BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code         VARCHAR(100) NOT NULL,
    connection_id        INT NOT NULL DEFAULT 0,
    run_id               VARCHAR(64) NULL,
    entity_type          VARCHAR(20) NOT NULL,            -- 'table' | 'column'
    table_name           VARCHAR(128) NOT NULL,
    column_name          VARCHAR(128) NULL,               -- NULL for table entities
    business_name        VARCHAR(255) NULL,
    source_description    TEXT NULL,                       -- DDL/schema comment
    ai_description       TEXT NULL,                       -- LLM proposed description
    approved_description TEXT NULL,                       -- Human approved/edited description
    data_type            VARCHAR(64) NULL,
    is_primary_key       TINYINT NOT NULL DEFAULT 0,
    pk_source            VARCHAR(32) NULL DEFAULT 'ddl',  -- 'ddl' | 'inferred' | 'none'
    is_recommended       TINYINT NOT NULL DEFAULT 1,   -- Table Recommender flag
    is_sensitive         TINYINT NOT NULL DEFAULT 0,   -- PII / Security flag
    is_categorical       TINYINT NOT NULL DEFAULT 0,   -- Profiler low-cardinality flag
    categorical_values   TEXT NULL,                       -- JSON array of safe sample values
    approval_status      VARCHAR(20) NOT NULL DEFAULT 'pending_review', -- 'pending_review'|'approved'|'rejected'|'stale'
    is_current           TINYINT NOT NULL DEFAULT 0,   -- 1 = active current version
    version              INT NOT NULL DEFAULT 1,
    approved_by          INT NULL,
    approved_at          DATETIME NULL,
    evidence_json        LONGTEXT NULL,                   -- Confidence, source doc hash, tags
    created_at           DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_entity_lookup   (company_code, connection_id, table_name, column_name),
    INDEX idx_entity_current  (company_code, connection_id, approval_status, is_current)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 2. kb_knowledge_relationships (Joins master store)
CREATE TABLE IF NOT EXISTS kb_knowledge_relationships (
    id                   BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code         VARCHAR(100) NOT NULL,
    connection_id        INT NOT NULL DEFAULT 0,
    run_id               VARCHAR(64) NULL,
    left_table           VARCHAR(128) NOT NULL,
    left_column          VARCHAR(128) NOT NULL,
    right_table          VARCHAR(128) NOT NULL,
    right_column         VARCHAR(128) NOT NULL,
    relationship_type    VARCHAR(32) NOT NULL DEFAULT 'INFERRED', -- 'FK'|'INFERRED'|'SEMANTIC'|'user_confirmed'|'user_override'
    join_sql             VARCHAR(512) NULL,             -- e.g. "orders.user_id = users.id"
    join_type            VARCHAR(20) NOT NULL DEFAULT 'INNER',
    confidence_score     FLOAT NOT NULL DEFAULT 0.0,
    reason               TEXT NULL,                       -- Reasoning or heuristic rule
    is_recommended       TINYINT NOT NULL DEFAULT 1,
    approval_status      VARCHAR(20) NOT NULL DEFAULT 'pending_review', -- 'pending_review'|'approved'|'rejected'|'stale'
    is_current           TINYINT NOT NULL DEFAULT 0,   -- 1 = active current version
    version              INT NOT NULL DEFAULT 1,
    approved_by          INT NULL,
    approved_at          DATETIME NULL,
    evidence_json        LONGTEXT NULL,                   -- _source_doc_hash, agent origin
    created_at           DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_rel_pair        (company_code, connection_id, left_table, left_column, right_table, right_column),
    INDEX idx_rel_current     (company_code, connection_id, approval_status, is_current)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 3. kb_knowledge_rules (Metrics, KPIs, Business Rules & Glossary master store)
CREATE TABLE IF NOT EXISTS kb_knowledge_rules (
    id                   BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code         VARCHAR(100) NOT NULL,
    connection_id        INT NOT NULL DEFAULT 0,
    run_id               VARCHAR(64) NULL,
    rule_type            VARCHAR(32) NOT NULL,            -- 'metric'|'kpi'|'business_rule'|'mandatory_filter'|'glossary'|'role_mapping'
    rule_name            VARCHAR(255) NOT NULL,
    description          TEXT NULL,
    target_table         VARCHAR(128) NULL,
    target_column        VARCHAR(128) NULL,
    formula_sql          TEXT NULL,                       -- Verbatim SQL expression or formula
    aggregation          VARCHAR(32) NULL,                -- 'SUM'|'COUNT'|'AVG'|'MIN'|'MAX'|'RATIO'|'CUSTOM'
    null_handling        VARCHAR(32) NULL DEFAULT 'COALESCE', -- 'COALESCE'|'IGNORE'|'STRICT'
    business_context     TEXT NULL,                       -- Filter conditions and per-rule instructions
    is_recommended       TINYINT NOT NULL DEFAULT 1,
    approval_status      VARCHAR(20) NOT NULL DEFAULT 'pending_review', -- 'pending_review'|'approved'|'rejected'|'stale'
    is_current           TINYINT NOT NULL DEFAULT 0,
    version              INT NOT NULL DEFAULT 1,
    approved_by          INT NULL,
    approved_at          DATETIME NULL,
    evidence_json        LONGTEXT NULL,                   -- _source_doc_hash, SOP chunk context
    created_at           DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_rule_lookup     (company_code, connection_id, rule_type, rule_name),
    INDEX idx_rule_current    (company_code, connection_id, approval_status, is_current)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
