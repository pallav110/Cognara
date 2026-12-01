-- Migration: create audit_logs table
-- Date: 2026-05-18

CREATE TABLE IF NOT EXISTS audit_logs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  user_id INT NULL,
  action_type VARCHAR(20) NOT NULL,
  resource_type VARCHAR(50) NOT NULL,
  resource_id INT NOT NULL,
  timestamp DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  before_state JSON NULL,
  after_state JSON NULL,
  module_name VARCHAR(50) NOT NULL,
  operation_status VARCHAR(20) NOT NULL DEFAULT 'SUCCESS',
  error_message TEXT NULL,
  request_metadata JSON NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX ix_audit_logs_user_id ON audit_logs (user_id);
CREATE INDEX ix_audit_logs_action_type ON audit_logs (action_type);
CREATE INDEX ix_audit_logs_resource_type ON audit_logs (resource_type);
CREATE INDEX ix_audit_logs_resource_id ON audit_logs (resource_id);
CREATE INDEX ix_audit_logs_timestamp ON audit_logs (timestamp);
CREATE INDEX ix_audit_logs_module_name ON audit_logs (module_name);
CREATE INDEX ix_audit_logs_user_resource_time ON audit_logs (user_id, resource_type, timestamp);
