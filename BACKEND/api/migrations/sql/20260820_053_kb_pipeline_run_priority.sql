-- =============================================================================
-- Migration: 20260820_053_kb_pipeline_run_priority.sql
-- Description: Queue priority for governed KB pipeline runs (POST /kb/runs).
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

ALTER TABLE kb_pipeline_runs
    ADD COLUMN priority INT NOT NULL DEFAULT 5 COMMENT 'Celery/RabbitMQ priority 0-10 (higher first)' AFTER connection_id;

CREATE INDEX ix_kb_pipeline_runs_priority_created
    ON kb_pipeline_runs (priority DESC, created_at ASC);
