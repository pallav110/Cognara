-- Migration: dashboard chat session pending alert config
-- Adds pending_alert_config column to dashboard_chat_sessions to support
-- alert creation via the Dashboard AI Assistant.
--
-- When a user asks the AI assistant to create an alert, the assistant calls
-- preview_alert_config which serialises the pending alert parameters (widget_id,
-- operator, threshold, alert_name, cooldown_seconds, send_email) as JSON into
-- this column.  On the next turn the user confirms (__CONFIRM_ALERT__) and the
-- assistant reads the column, calls the existing POST /alerts handler, then
-- clears the column.  NULL means no alert is pending for that session.

ALTER TABLE dashboard_chat_sessions
    ADD COLUMN pending_alert_config TEXT NULL AFTER focus_widget_id;
