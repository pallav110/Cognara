-- Legacy startup DDL moved out of application runtime.
-- Run this explicitly before deploying the build that disables startup schema mutations.

ALTER TABLE connections
    ADD COLUMN is_deleted TINYINT(1) NOT NULL DEFAULT 0;

ALTER TABLE charts
    ADD COLUMN is_frozen TINYINT(1) NOT NULL DEFAULT 0;

ALTER TABLE shopify_installations
    MODIFY COLUMN scope TEXT NULL;

CREATE TABLE IF NOT EXISTS shopify_ingestions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    installation_id INT NOT NULL,
    schema_name VARCHAR(255) NOT NULL,
    status VARCHAR(50) DEFAULT 'pending',
    airbyte_source_id VARCHAR(255) NULL,
    airbyte_destination_id VARCHAR(255) NULL,
    airbyte_connection_id VARCHAR(255) NULL,
    airbyte_last_job_id VARCHAR(255) NULL,
    last_dbt_job_id VARCHAR(255) NULL,
    last_sync_at DATETIME NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_installation_id (installation_id),
    CONSTRAINT fk_ing_installation FOREIGN KEY (installation_id) REFERENCES shopify_installations(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE shopify_ingestions
    ADD COLUMN airbyte_connection_id VARCHAR(255) NULL;

ALTER TABLE shopify_ingestions
    ADD COLUMN airbyte_source_id VARCHAR(255) NULL;

ALTER TABLE shopify_ingestions
    ADD COLUMN airbyte_destination_id VARCHAR(255) NULL;

ALTER TABLE shopify_ingestions
    ADD COLUMN airbyte_last_job_id VARCHAR(255) NULL;

ALTER TABLE shopify_ingestions
    ADD COLUMN last_dbt_job_id VARCHAR(255) NULL;

ALTER TABLE company_configs
    ADD COLUMN config_file_url VARCHAR(500) NULL;

ALTER TABLE company_configs
    ADD COLUMN config_file_context TEXT NULL;

ALTER TABLE company_configs
    ADD COLUMN config_file_context_status VARCHAR(32) NULL DEFAULT 'none';

ALTER TABLE company_configs
    ADD COLUMN config_file_context_error TEXT NULL;

ALTER TABLE company_configs
    ADD COLUMN config_file_context_updated_at DATETIME NULL;

ALTER TABLE company_configs
    MODIFY COLUMN config_file_context LONGTEXT NULL;
