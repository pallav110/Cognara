-- Add is_playground flag to chat_sessions to distinguish playground sessions from regular chat sessions
ALTER TABLE chat_sessions
    ADD COLUMN is_playground TINYINT(1) NOT NULL DEFAULT 0,
    ADD INDEX idx_chat_sessions_is_playground (is_playground);
