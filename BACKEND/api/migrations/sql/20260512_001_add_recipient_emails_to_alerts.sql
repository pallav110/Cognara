-- Migration: Add recipient_emails column to alert_definitions table
-- Purpose: Store additional email recipients for alert notifications
-- Date: 2026-05-12
-- Description: Allows alerts to be sent to multiple recipients beyond the owner's notification email

ALTER TABLE alert_definitions 
ADD COLUMN recipient_emails VARCHAR(1000) NULL COMMENT 'JSON array of additional email recipients for this alert';

-- Create index for faster lookups if needed
CREATE INDEX idx_alert_recipient_emails ON alert_definitions(recipient_emails(100));
