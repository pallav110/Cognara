-- Stage 1: immutable run inputs and durable queue/dispatch status.

ALTER TABLE kb_pipeline_runs
    ADD COLUMN input_snapshot_version INT NULL AFTER plan_json,
    ADD COLUMN capability_config_snapshot_json LONGTEXT NULL AFTER input_snapshot_version,
    ADD COLUMN queue_name VARCHAR(64) NULL AFTER capability_config_snapshot_json,
    ADD COLUMN dispatch_status VARCHAR(32) NULL AFTER queue_name,
    ADD COLUMN queued_at DATETIME NULL AFTER dispatch_status,
    ADD COLUMN last_progress_at DATETIME NULL AFTER queued_at,
    ADD COLUMN blocking_reason VARCHAR(255) NULL AFTER last_progress_at;

UPDATE kb_pipeline_runs
SET queue_name = 'kb_build'
WHERE queue_name IS NULL;

UPDATE kb_pipeline_runs
SET queued_at = created_at
WHERE queued_at IS NULL;

UPDATE kb_pipeline_runs
SET last_progress_at = updated_at
WHERE last_progress_at IS NULL;

CREATE INDEX ix_kb_pipeline_runs_dispatch_recovery
    ON kb_pipeline_runs (workflow_state, dispatch_status, queued_at);
