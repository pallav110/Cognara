-- =============================================================================
-- Migration 045 -- Flag feedback rows brought in via dev/prod export-import
-- Date: 2026-07-02
-- =============================================================================
--
-- Export/import (services/export_import_service.py) moves feedback between our
-- own dev and prod environments. The original feedback-giver's User row from
-- the source environment almost never exists in the target environment, so
-- Feedback.user_id gets remapped to the importing admin's user_id. The admin
-- knowledge feedback list then displayed that admin's name as if they were the
-- original submitter, which is misleading. Since who ran the import is not
-- meaningful company data, imported rows are flagged so the API can show a
-- generic "Migrated" label instead of resolving a (wrong) user name.
--
-- The column is NULL-safe/defaulted so every existing feedback row (created
-- natively, not via import) defaults to not-migrated.

ALTER TABLE feedback
    ADD COLUMN is_migrated TINYINT(1) NOT NULL DEFAULT 0 AFTER relevance_score;
