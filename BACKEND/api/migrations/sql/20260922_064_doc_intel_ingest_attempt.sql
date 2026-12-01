-- =============================================================================
-- Migration 064 -- Doc intel ingest attempt token (stale-worker ownership)
-- Date: 2026-09-22
-- =============================================================================
--
-- attempt increments on claim/retry so a superseded worker cannot commit
-- status or artifacts over a newer owner.

ALTER TABLE doc_intel_ingest_jobs
    ADD COLUMN attempt INT NOT NULL DEFAULT 0 AFTER status;
