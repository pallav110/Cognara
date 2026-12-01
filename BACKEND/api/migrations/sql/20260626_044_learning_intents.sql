-- =============================================================================
-- Migration 044 -- Learning intents review queue
-- Date: 2026-06-26
-- =============================================================================
--
-- Stores teaching / is_learning messages captured at runtime for admin review.
-- Approved rows are pushed into feedback_instruction_{company} via the review API;
-- nothing is written to the KB until an admin accepts.

CREATE TABLE learning_intents (
    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_id VARCHAR(50) NOT NULL,
    connection_id INT NOT NULL,
    user_id INT NOT NULL,
    session_id INT NULL,
    message_id INT NULL,
    original_query TEXT NOT NULL,
    learning_type VARCHAR(50) NOT NULL DEFAULT 'none',
    extracted_rule TEXT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    instruction_point_id VARCHAR(36) NOT NULL,
    reviewed_by_user_id INT NULL,
    reviewed_at DATETIME NULL,
    review_notes TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_learning_intents_company_id (company_id),
    INDEX idx_learning_intents_connection_id (connection_id),
    INDEX idx_learning_intents_user_id (user_id),
    INDEX idx_learning_intents_status (status),
    UNIQUE INDEX uq_learning_intents_instruction_point_id (instruction_point_id),
    INDEX idx_learning_intents_created_at (created_at)
);
