-- Migration: 20260429_027_kb_pipeline_artifacts_progress_columns
-- Description: Add pipeline progress tracking columns to kb_pipeline_artifacts
--              to persist progress state across server restarts.

ALTER TABLE kb_pipeline_artifacts
    ADD COLUMN pipeline_percent  TINYINT   NOT NULL DEFAULT 0  COMMENT 'Last known pipeline completion percentage (0-100)',
    ADD COLUMN pipeline_step     SMALLINT  NOT NULL DEFAULT 0  COMMENT 'Last known pipeline step number',
    ADD COLUMN started_at        DATETIME  NULL                COMMENT 'Timestamp when the pipeline run started',
    ADD COLUMN completed_at      DATETIME  NULL                COMMENT 'Timestamp when the pipeline run completed or failed';
