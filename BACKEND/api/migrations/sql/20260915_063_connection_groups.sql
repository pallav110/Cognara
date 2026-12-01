-- =============================================================================
-- Migration: 20260915_063_connection_groups.sql
-- Description: Connection groups, members, join edges, and chat_sessions.group_id
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

CREATE TABLE IF NOT EXISTS connection_groups (
    id INT NOT NULL AUTO_INCREMENT,
    name VARCHAR(255) NOT NULL,
    user_id INT NOT NULL,
    company_code VARCHAR(50) NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'draft',
    pre_score FLOAT NULL,
    relatedness_score FLOAT NULL,
    last_report_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    INDEX ix_connection_groups_user_id (user_id),
    INDEX ix_connection_groups_company_code (company_code),
    INDEX ix_connection_groups_status (status),
    CONSTRAINT fk_connection_groups_user
        FOREIGN KEY (user_id) REFERENCES users (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS connection_group_members (
    id INT NOT NULL AUTO_INCREMENT,
    group_id INT NOT NULL,
    connection_id INT NOT NULL,
    role VARCHAR(32) NOT NULL DEFAULT 'secondary',
    member_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_connection_group_member (group_id, connection_id),
    INDEX ix_connection_group_members_connection_id (connection_id),
    CONSTRAINT fk_connection_group_members_group
        FOREIGN KEY (group_id) REFERENCES connection_groups (id) ON DELETE CASCADE,
    CONSTRAINT fk_connection_group_members_connection
        FOREIGN KEY (connection_id) REFERENCES connections (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS connection_group_join_edges (
    id INT NOT NULL AUTO_INCREMENT,
    group_id INT NOT NULL,
    from_connection_id INT NOT NULL,
    from_table VARCHAR(254) NOT NULL,
    from_field VARCHAR(254) NOT NULL,
    to_connection_id INT NOT NULL,
    to_table VARCHAR(254) NOT NULL,
    to_field VARCHAR(254) NOT NULL,
    direction VARCHAR(32) NOT NULL DEFAULT 'A_refers_to_B',
    confidence FLOAT NOT NULL DEFAULT 0,
    method VARCHAR(32) NOT NULL DEFAULT 'auto',
    status VARCHAR(32) NOT NULL DEFAULT 'proposed',
    evidence_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    INDEX ix_connection_group_join_edges_group_id (group_id),
    INDEX ix_connection_group_join_edges_status (group_id, status),
    CONSTRAINT fk_connection_group_join_edges_group
        FOREIGN KEY (group_id) REFERENCES connection_groups (id) ON DELETE CASCADE,
    CONSTRAINT fk_connection_group_join_edges_from_connection
        FOREIGN KEY (from_connection_id) REFERENCES connections (id) ON DELETE CASCADE,
    CONSTRAINT fk_connection_group_join_edges_to_connection
        FOREIGN KEY (to_connection_id) REFERENCES connections (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE chat_sessions
    ADD COLUMN group_id INT NULL AFTER connection_id;

ALTER TABLE chat_sessions
    ADD INDEX ix_chat_sessions_group_id (group_id);

-- Optional FK (ignore if already present / engine lacks IF NOT EXISTS for constraints)
-- Applied via application-safe pattern: only add if column exists and FK missing is ops concern.
