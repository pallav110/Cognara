CREATE TABLE IF NOT EXISTS kb_pipeline_state (
    id              INT          NOT NULL AUTO_INCREMENT,
    company_code    VARCHAR(100) NOT NULL,
    connection_id   INT          NOT NULL,
    snapshot        JSON         NULL COMMENT 'Schema snapshot: {table: {count, columns[]}}',
    doc_hashes      JSON         NULL COMMENT 'Document hashes: {filename: md5_hex}',
    created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                    ON UPDATE CURRENT_TIMESTAMP,

    PRIMARY KEY (id),
    UNIQUE KEY uq_company_connection (company_code, connection_id)

) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;