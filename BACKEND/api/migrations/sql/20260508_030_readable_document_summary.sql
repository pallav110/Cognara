-- Migration: readable document summary
-- Adds per-document natural-language summaries plus a per-company aggregate
-- consumed by the human-readable export endpoint.
--
-- Per-document columns on company_config_documents:
--   readable_summary             — plain-English summary of the file's content
--   readable_summary_status      — none | pending | ready | failed | unsupported
--   readable_summary_error       — exception text from the worker on failure
--   readable_summary_updated_at  — last successful summarization timestamp
--
-- New aggregate table company_readable_summary holds the company-level
-- markdown that the export endpoint serves directly.

ALTER TABLE company_config_documents
    ADD COLUMN readable_summary             TEXT         NULL AFTER context_updated_at,
    ADD COLUMN readable_summary_status      VARCHAR(32)  NULL AFTER readable_summary,
    ADD COLUMN readable_summary_error       TEXT         NULL AFTER readable_summary_status,
    ADD COLUMN readable_summary_updated_at  DATETIME     NULL AFTER readable_summary_error;

CREATE TABLE IF NOT EXISTS company_readable_summary (
    company_code VARCHAR(50) NOT NULL PRIMARY KEY,
    markdown     TEXT        NULL,
    updated_at   DATETIME    NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
