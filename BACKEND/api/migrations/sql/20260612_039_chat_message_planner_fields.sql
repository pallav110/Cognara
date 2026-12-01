-- Add planner/interrupt fields and steps_log to chat_messages
-- Enables frontend to persist and restore plan data, interrupt context,
-- and the processing-steps accordion on session reload.

ALTER TABLE chat_messages
    ADD COLUMN IF NOT EXISTS interrupt_type  VARCHAR(64)  NULL AFTER thought_process,
    ADD COLUMN IF NOT EXISTS planner_payload MEDIUMTEXT   NULL AFTER interrupt_type,
    ADD COLUMN IF NOT EXISTS planner_answers MEDIUMTEXT   NULL AFTER planner_payload,
    ADD COLUMN IF NOT EXISTS steps_log       MEDIUMTEXT   NULL AFTER planner_answers;
