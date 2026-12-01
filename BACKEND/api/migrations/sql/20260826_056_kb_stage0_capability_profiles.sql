-- Stage 0: immutable, expiring connection capability preflight profiles.

CREATE TABLE IF NOT EXISTS kb_connection_capability_profiles (
    id              BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    profile_id      VARCHAR(64) NOT NULL,
    profile_version INT NOT NULL,
    company_code    VARCHAR(100) NOT NULL,
    connection_id   INT NOT NULL,
    created_by      INT NULL,
    status          VARCHAR(32) NOT NULL,
    blocking_reason VARCHAR(64) NULL,
    profile_json    LONGTEXT NOT NULL,
    verified_at     DATETIME NOT NULL,
    expires_at      DATETIME NOT NULL,
    created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_kb_capability_profile_id (profile_id),
    KEY ix_kb_capability_profile_scope_verified (
        company_code, connection_id, verified_at
    ),
    KEY ix_kb_capability_profile_expiry (expires_at),
    CONSTRAINT fk_kb_capability_profile_connection
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
