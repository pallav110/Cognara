-- Migration: Add record_counts column to kb_pipeline_state
-- Purpose: Enable persistent agent record ID generation across runs
-- Date: 2026-05-27
-- Description: Stores agent record counts {agent1: 10, agent2: 50, ...} to ensure
--              agent IDs (a1-001, a2-001, etc.) continue from previous runs instead
--              of resetting on each pipeline execution.

ALTER TABLE kb_pipeline_state 
ADD COLUMN record_counts JSON NULL AFTER doc_hashes;

-- Verification query (run after migration):
-- SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT 
-- FROM INFORMATION_SCHEMA.COLUMNS 
-- WHERE TABLE_NAME = 'kb_pipeline_state' AND TABLE_SCHEMA = DATABASE()
-- ORDER BY ORDINAL_POSITION;
