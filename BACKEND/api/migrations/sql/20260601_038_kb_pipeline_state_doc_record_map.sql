-- Migration: Add doc_record_map column to kb_pipeline_state
-- Purpose: Track which Qdrant point IDs and join_ids were produced by each document
-- Date: 2026-06-01
-- Description: Stores a map of {doc_hash: {agent_key: [point_id, ...] | [{point_id, join_id, ...}]}}
--              so that when a document is deleted, all associated records can be cleaned up
--              from Qdrant, connection_table_preferences.joins_json, and kb_pipeline_artifacts.graph_data.

ALTER TABLE kb_pipeline_state
ADD COLUMN doc_record_map JSON NULL AFTER record_counts;

-- Verification query (run after migration):
-- SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT
-- FROM INFORMATION_SCHEMA.COLUMNS
-- WHERE TABLE_NAME = 'kb_pipeline_state' AND TABLE_SCHEMA = DATABASE()
-- ORDER BY ORDINAL_POSITION;
