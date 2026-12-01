-- Organization onboarding and proactive table recommendation state
-- Additive migration only. Does not alter existing tables.

CREATE TABLE IF NOT EXISTS organization_onboarding_profiles (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    organization_description TEXT NULL,
    subscription_tier_key VARCHAR(50) NOT NULL DEFAULT 'starter',
    onboarding_status VARCHAR(32) NOT NULL DEFAULT 'completed',
    primary_admin_user_id INT NULL,
    primary_admin_email VARCHAR(255) NULL,
    welcome_email_sent_at DATETIME NULL,
    welcome_email_status VARCHAR(32) NULL,
    welcome_email_error TEXT NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_org_onboarding_profiles_company_code (company_code),
    KEY idx_org_onboarding_profiles_primary_admin_user_id (primary_admin_user_id),
    KEY idx_org_onboarding_profiles_created_by_user_id (created_by_user_id),
    CONSTRAINT fk_org_onboarding_profiles_primary_admin_user
        FOREIGN KEY (primary_admin_user_id) REFERENCES users(id),
    CONSTRAINT fk_org_onboarding_profiles_created_by_user
        FOREIGN KEY (created_by_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS connection_table_preferences (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    connection_id INT NOT NULL,
    company_code VARCHAR(50) NULL,
    database_name VARCHAR(255) NULL,
    schema_name VARCHAR(255) NULL,
    table_name VARCHAR(255) NOT NULL,
    table_comment VARCHAR(1000) NULL,
    is_available TINYINT(1) NOT NULL DEFAULT 1,
    is_recommended TINYINT(1) NOT NULL DEFAULT 0,
    is_selected TINYINT(1) NOT NULL DEFAULT 0,
    selection_source VARCHAR(32) NOT NULL DEFAULT 'system',
    relevance_score INT NOT NULL DEFAULT 0,
    recommendation_reason VARCHAR(1000) NULL,
    matched_terms_json TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY _user_connection_table_pref_uc (user_id, connection_id, table_name),
    KEY idx_connection_table_preferences_connection_id (connection_id),
    KEY idx_connection_table_preferences_company_code (company_code),
    KEY idx_connection_table_preferences_is_selected (is_selected),
    CONSTRAINT fk_connection_table_preferences_user
        FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT fk_connection_table_preferences_connection
        FOREIGN KEY (connection_id) REFERENCES connections(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
