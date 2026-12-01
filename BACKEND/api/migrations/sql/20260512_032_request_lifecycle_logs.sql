-- Migration: request lifecycle logging tables
-- Stores a complete audit trail per HTTP request:
--   request_lifecycle_logs  — one row per request (auth result, endpoint, timing)
--   request_lifecycle_events — one row per stage (auth, agent node) within that request

CREATE TABLE IF NOT EXISTS request_lifecycle_logs (
    id            INT          NOT NULL AUTO_INCREMENT,
    request_id    VARCHAR(36)  NOT NULL,
    user_id       INT          NULL,
    endpoint      VARCHAR(255) NOT NULL,
    method        VARCHAR(10)  NOT NULL,
    query         TEXT         NULL,
    company_code  VARCHAR(50)  NULL,
    ip_address    VARCHAR(45)  NULL,
    status_code   INT          NULL,
    start_time    DATETIME(6)  NOT NULL,
    end_time      DATETIME(6)  NULL,
    duration_ms   DOUBLE       NULL,
    created_at    DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    PRIMARY KEY (id),
    UNIQUE  KEY uq_request_lifecycle_logs_request_id (request_id),
    INDEX   idx_request_lifecycle_logs_user_id      (user_id),
    INDEX   idx_request_lifecycle_logs_endpoint     (endpoint),
    INDEX   idx_request_lifecycle_logs_company_code (company_code),
    INDEX   idx_request_lifecycle_logs_status_code  (status_code),
    INDEX   idx_request_lifecycle_logs_start_time   (start_time),

    CONSTRAINT fk_rll_user_id
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;


CREATE TABLE IF NOT EXISTS request_lifecycle_events (
    id               INT          NOT NULL AUTO_INCREMENT,
    request_log_id   INT          NOT NULL,
    event_type       VARCHAR(50)  NOT NULL,
    stage_name       VARCHAR(100) NOT NULL,
    sequence_order   INT          NOT NULL DEFAULT 0,
    start_time       DATETIME(6)  NOT NULL,
    end_time         DATETIME(6)  NULL,
    duration_ms      DOUBLE       NULL,
    input_json       MEDIUMTEXT   NULL,
    output_json      MEDIUMTEXT   NULL,
    status           VARCHAR(20)  NOT NULL DEFAULT 'success',
    error_message    TEXT         NULL,
    created_at       DATETIME(6)  NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    PRIMARY KEY (id),
    INDEX idx_rle_request_log_id (request_log_id),
    INDEX idx_rle_event_type     (event_type),
    INDEX idx_rle_stage_name     (stage_name),

    CONSTRAINT fk_rle_request_log_id
        FOREIGN KEY (request_log_id) REFERENCES request_lifecycle_logs (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
