-- Migration: admin query playground approved training examples
-- Stores admin-approved query patterns that can be reused as trusted AI guidance.
--
-- Note:
-- This table intentionally avoids DB-level foreign key constraints because the
-- shared runtime database frequently holds metadata locks on heavily used
-- tables like `connections` and `users`. Keeping this migration additive
-- avoids rollout stalls while still preserving the application-level joins.

CREATE TABLE admin_query_training_examples (
    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_id VARCHAR(10) NOT NULL,
    connection_id INT NOT NULL,
    created_by_user_id INT NULL,
    approved_by_user_id INT NULL,
    label VARCHAR(255) NULL,
    question TEXT NOT NULL,
    sql_query TEXT NOT NULL,
    response_type VARCHAR(50) NULL,
    response_content TEXT NULL,
    response_payload TEXT NULL,
    approval_notes TEXT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    approved_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_admin_query_training_company_id (company_id),
    INDEX idx_admin_query_training_connection_id (connection_id),
    INDEX idx_admin_query_training_created_by_user_id (created_by_user_id),
    INDEX idx_admin_query_training_approved_by_user_id (approved_by_user_id),
    INDEX idx_admin_query_training_is_active (is_active)
);
