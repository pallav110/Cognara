-- Queue golden-evaluation reruns caused by governed schema changes.
CREATE TABLE IF NOT EXISTS kb_evaluation_rerun_queue (
    id                           BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code                 VARCHAR(100) NOT NULL,
    connection_id                INT NOT NULL,
    run_id                       VARCHAR(64) NOT NULL,
    impacted_record_keys_json    LONGTEXT NOT NULL,
    affected_tables_json         LONGTEXT NOT NULL,
    affected_columns_json        LONGTEXT NOT NULL,
    affected_relationships_json  LONGTEXT NOT NULL,
    invalidated_example_ids_json LONGTEXT NOT NULL,
    status                       VARCHAR(20) NOT NULL DEFAULT 'pending',
    attempts                     INT NOT NULL DEFAULT 0,
    result_json                  LONGTEXT NULL,
    last_error_json              TEXT NULL,
    locked_at                    DATETIME NULL,
    next_attempt_at              DATETIME NULL,
    processed_at                 DATETIME NULL,
    created_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_kb_eval_rerun_run (run_id),
    KEY idx_kb_eval_rerun_sched (status, created_at),
    KEY idx_kb_eval_rerun_connection (company_code, connection_id),
    CONSTRAINT fk_kb_eval_rerun_connection
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
