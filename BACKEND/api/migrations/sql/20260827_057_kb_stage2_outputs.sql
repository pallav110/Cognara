ALTER TABLE kb_pipeline_runs
    ADD COLUMN stage2_output_json LONGTEXT NULL AFTER blocking_reason,
    ADD COLUMN discovery_summary_json TEXT NULL AFTER stage2_output_json;
