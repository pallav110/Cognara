CREATE TABLE IF NOT EXISTS global_runtime_settings (
    id INT NOT NULL AUTO_INCREMENT,
    setting_key VARCHAR(128) NOT NULL,
    encrypted_value TEXT NOT NULL,
    updated_by INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_global_runtime_settings_key (setting_key),
    KEY ix_global_runtime_settings_updated_by (updated_by),
    CONSTRAINT fk_global_runtime_settings_updated_by
        FOREIGN KEY (updated_by) REFERENCES users (id)
        ON DELETE SET NULL
        ON UPDATE CASCADE
);
