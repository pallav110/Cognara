-- =============================================================================
-- Migration: 20260722_005_kb_claims_and_vector_outbox.sql
-- Description: Add auditable KB claims and idempotent vector publication outbox.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

CREATE TABLE IF NOT EXISTS kb_knowledge_claims (
    id                  BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code        VARCHAR(100) NOT NULL,
    connection_id       INT NOT NULL,
    run_id              VARCHAR(64) NOT NULL,
    claim_id            VARCHAR(96) NOT NULL,
    claim_type          VARCHAR(48) NOT NULL,
    subject_key         VARCHAR(512) NOT NULL,
    source_kind         VARCHAR(32) NOT NULL,
    claim_text          LONGTEXT NOT NULL,
    source_excerpt      TEXT NULL,
    source_doc_hash     CHAR(64) NULL,
    source_locator_json TEXT NULL,
    normalized_json     LONGTEXT NULL,
    validation_status   VARCHAR(32) NOT NULL DEFAULT 'unvalidated',
    validation_json     LONGTEXT NULL,
    linked_kind         VARCHAR(32) NULL,
    linked_id           BIGINT NULL,
    created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_kb_claim_scope_id (company_code, connection_id, run_id, claim_id),
    KEY ix_kb_claim_subject (company_code, connection_id, run_id, subject_key),
    KEY ix_kb_claim_doc_hash (company_code, connection_id, source_doc_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS kb_vector_outbox (
    id                BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code      VARCHAR(100) NOT NULL,
    connection_id     INT NOT NULL,
    run_id            VARCHAR(64) NOT NULL,
    record_key        VARCHAR(512) NOT NULL,
    record_version    INT NOT NULL,
    operation         VARCHAR(12) NOT NULL,
    idempotency_key   CHAR(64) NOT NULL,
    payload_json      LONGTEXT NOT NULL,
    status            VARCHAR(20) NOT NULL DEFAULT 'pending',
    attempts          INT NOT NULL DEFAULT 0,
    last_error_json   TEXT NULL,
    locked_at         DATETIME NULL,
    processed_at      DATETIME NULL,
    created_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_kb_vector_outbox_idempotency (idempotency_key),
    KEY ix_kb_vector_outbox_pending (status, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE kb_pipeline_artifacts
    ADD COLUMN graph_version VARCHAR(64) NULL AFTER graph_data;

ALTER TABLE kb_pipeline_artifacts
    ADD COLUMN graph_checksum CHAR(64) NULL AFTER graph_version;
