-- Migration: feedback connection summary
-- One derived aggregate per (company_code, connection_id) covering all live
-- admin-approved feedback rules for that connection. Rebuilt on accept /
-- decline / supersede. Read by feedback_node alongside top-k retrieval.

CREATE TABLE IF NOT EXISTS feedback_connection_summary (
    company_code    VARCHAR(50)  NOT NULL,
    connection_id   INT          NOT NULL,
    summary_text    MEDIUMTEXT   NULL,
    feedback_ids    JSON         NULL,
    feedback_count  INT          NOT NULL DEFAULT 0,
    status          VARCHAR(32)  NOT NULL DEFAULT 'none',
    error           TEXT         NULL,
    updated_at      DATETIME     NULL,
    PRIMARY KEY (company_code, connection_id),
    CONSTRAINT fk_feedback_connection_summary_connection
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE,
    INDEX idx_feedback_connection_summary_status (status),
    INDEX idx_feedback_connection_summary_connection (connection_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
