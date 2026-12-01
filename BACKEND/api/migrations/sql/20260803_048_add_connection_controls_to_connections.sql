-- Add TLS/SSL mode, read-only enforcement, and query statement timeout columns to connections table
ALTER TABLE connections
  ADD COLUMN ssl_mode VARCHAR(50) NULL DEFAULT 'prefer',
  ADD COLUMN is_read_only INT NULL DEFAULT 1,
  ADD COLUMN statement_timeout_ms INT NULL DEFAULT 30000;
