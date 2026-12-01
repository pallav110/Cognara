-- Migration: add AI tracking columns to dashboard_logs
-- triggered_by: "user" or "ai"
-- prompt: the user prompt that caused the AI to act (null for manual actions)
-- Also updates before_state/after_state to only store changed fields going forward
-- (existing rows are unaffected — old snapshots remain as-is)

ALTER TABLE dashboard_logs
    ADD COLUMN triggered_by VARCHAR(10)  NOT NULL DEFAULT 'user'
        COMMENT '"user" for manual actions, "ai" for AI-assistant-driven changes'
        AFTER action_label,
    ADD COLUMN prompt       LONGTEXT     NULL
        COMMENT 'The prompt that caused the AI to act; NULL for user-initiated actions'
        AFTER triggered_by;
