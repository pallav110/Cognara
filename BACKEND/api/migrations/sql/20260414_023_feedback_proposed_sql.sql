-- Migration: feedback proposed SQL
-- Adds admin-editable proposed_sql column so admins can store a corrected SQL
-- alongside the original (bad) SQL for red/green diff display in the UI.

ALTER TABLE feedback
    ADD COLUMN proposed_sql TEXT NULL AFTER original_sql;
