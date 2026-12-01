-- =============================================================================
-- Migration 048 -- Auth sessions, token_version, security_events (AUTH-001)
-- Date: 2026-08-04
-- =============================================================================
--
-- Stateless JWTs (sub+exp only) cannot be revoked mid-TTL. Add:
--   * users.token_version — global kill switch (disable / password reset / logout-all)
--   * auth_sessions — per-device session rows keyed by jti
--   * security_events — auth revocation / denied-use audit trail
--

ALTER TABLE users
    ADD COLUMN token_version INT NOT NULL DEFAULT 0 AFTER can_give_feedback;

CREATE TABLE IF NOT EXISTS auth_sessions (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    user_id INT NOT NULL,
    token_version_at_issue INT NOT NULL DEFAULT 0,
    refresh_jti VARCHAR(36) NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME NULL,
    revoke_reason VARCHAR(64) NULL,
    user_agent VARCHAR(512) NULL,
    ip VARCHAR(64) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at DATETIME NULL,
    CONSTRAINT fk_auth_sessions_user
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX uq_auth_sessions_refresh_jti ON auth_sessions (refresh_jti);
CREATE INDEX ix_auth_sessions_user_id ON auth_sessions (user_id);
CREATE INDEX ix_auth_sessions_expires_at ON auth_sessions (expires_at);
CREATE INDEX ix_auth_sessions_revoked_at ON auth_sessions (revoked_at);

CREATE TABLE IF NOT EXISTS security_events (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NULL,
    event_type VARCHAR(64) NOT NULL,
    detail TEXT NULL,
    ip VARCHAR(64) NULL,
    request_id VARCHAR(36) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_security_events_user
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX ix_security_events_user_id ON security_events (user_id);
CREATE INDEX ix_security_events_event_type ON security_events (event_type);
CREATE INDEX ix_security_events_created_at ON security_events (created_at);
