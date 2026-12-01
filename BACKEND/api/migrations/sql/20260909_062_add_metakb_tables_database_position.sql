-- =============================================================================
-- Migration: 20260909_062_add_metakb_tables_database_position.sql
-- Description: Backfill metakb_tables.database_position for databases where
--              20260908_060 ran CREATE TABLE IF NOT EXISTS against an older
--              metakb_tables definition that predated this column.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

ALTER TABLE metakb_tables
    ADD COLUMN IF NOT EXISTS database_position INT NOT NULL DEFAULT 0 AFTER entity_type;
