-- =============================================================================
-- Migration 048 -- Durable connection refresh health / circuit breaker
-- Date: 2026-08-03
-- =============================================================================

ALTER TABLE connections
    ADD COLUMN health_status VARCHAR(32) NOT NULL DEFAULT 'unknown';

ALTER TABLE connections
    ADD COLUMN consecutive_refresh_failures INT NOT NULL DEFAULT 0;

ALTER TABLE connections
    ADD COLUMN next_refresh_retry_at DATETIME NULL;

ALTER TABLE connections
    ADD COLUMN refresh_paused_reason_code VARCHAR(64) NULL;

ALTER TABLE connections
    ADD COLUMN refresh_paused_reason_safe VARCHAR(255) NULL;

ALTER TABLE connections
    ADD COLUMN refresh_auto_paused_at DATETIME NULL;

ALTER TABLE connections
    ADD COLUMN refresh_manual_paused_at DATETIME NULL;

ALTER TABLE connections
    ADD COLUMN last_health_checked_at DATETIME NULL;

ALTER TABLE connections
    ADD COLUMN last_health_success_at DATETIME NULL;

ALTER TABLE connections
    ADD COLUMN health_version INT NOT NULL DEFAULT 0;

CREATE INDEX idx_connections_health_retry
    ON connections (health_status, next_refresh_retry_at, is_deleted);
