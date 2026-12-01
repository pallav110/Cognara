-- =============================================================================
-- Migration: 20260909_061_fix_connections_company_code_collation.sql
-- Description: Align connections.company_code collation with MetaKB catalog
--              tables (utf8mb4_unicode_ci). MySQL 8 defaults added columns to
--              utf8mb4_0900_ai_ci when the ALTER did not specify COLLATE,
--              breaking joins such as metakb_databases.company_code =
--              connections.company_code in the due-run claimer.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

ALTER TABLE connections
    MODIFY COLUMN company_code VARCHAR(50)
        CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NULL;
