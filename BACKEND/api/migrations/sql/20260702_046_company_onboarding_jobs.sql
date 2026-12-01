-- =============================================================================
-- Migration 046 -- Company onboarding job tracking table
-- Date: 2026-07-02
-- =============================================================================
--
-- Tracks background ingestion jobs for the admin onboarding feature
-- (backend/onboard_company/), which extracts website + document content and
-- upserts it into the per-company `company_info_{code}` Qdrant collection.
-- Polled by GET /admin/onboarding/status/{task_id}. No DB-level FOREIGN KEYs,
-- per repo convention (referential integrity enforced at the application layer).

CREATE TABLE IF NOT EXISTS company_onboarding_jobs (
    id                CHAR(36) NOT NULL PRIMARY KEY,
    company_code      VARCHAR(100) NOT NULL,
    connection_id     INT NULL,
    status            VARCHAR(20) NOT NULL DEFAULT 'processing',
    percent           INT NOT NULL DEFAULT 0,
    step              VARCHAR(50) NULL,
    error             TEXT NULL,
    company_profile   TEXT NULL,
    glossary_preview  JSON NULL,
    source_urls       JSON NULL,
    source_files      JSON NULL,
    created_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    completed_at      DATETIME NULL,
    INDEX idx_company_onboarding_jobs_company_code (company_code)
);
