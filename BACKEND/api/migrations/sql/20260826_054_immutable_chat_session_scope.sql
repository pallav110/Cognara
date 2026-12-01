-- Conversation-scope deployment is intentionally split into two phases.
--
-- This migration only makes the schema compatible with the backend. New chat
-- sessions immediately store company/connection/database/schema scope as
-- `ready`. Existing rows remain `unresolved` until the separate, restartable
-- `python -m scripts.backfill_chat_session_scope` job audits them in batches.
--
-- Do not put the legacy chat_messages audit back into this migration: joining
-- and aggregating all historical messages makes deployment slow, holds a long
-- transaction, and unnecessarily blocks the Stage 3/4 KB work. Do not repair
-- legacy sessions inside an answer request either; unresolved/mixed sessions
-- must remain quarantined until the batch audit verifies them.

ALTER TABLE chat_sessions
    ADD COLUMN company_code VARCHAR(50) NULL AFTER connection_id,
    ADD COLUMN database_name VARCHAR(255) NULL AFTER company_code,
    ADD COLUMN schema_name VARCHAR(255) NULL AFTER database_name,
    ADD COLUMN scope_status VARCHAR(32) NOT NULL DEFAULT 'unresolved' AFTER schema_name;

CREATE INDEX ix_chat_sessions_company_code
    ON chat_sessions (company_code);

CREATE INDEX ix_chat_sessions_scope_status
    ON chat_sessions (scope_status);
