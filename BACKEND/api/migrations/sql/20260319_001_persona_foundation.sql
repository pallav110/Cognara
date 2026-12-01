-- Persona foundation tables
-- Safe for MySQL 8 deployments.

CREATE TABLE IF NOT EXISTS work_categories (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    name VARCHAR(100) NOT NULL,
    code VARCHAR(100) NOT NULL,
    description TEXT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY _company_work_category_code_uc (company_code, code),
    KEY idx_work_categories_company_code (company_code),
    KEY idx_work_categories_created_by_user_id (created_by_user_id),
    CONSTRAINT fk_work_categories_created_by_user
        FOREIGN KEY (created_by_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS work_departments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    category_id INT NOT NULL,
    name VARCHAR(100) NOT NULL,
    code VARCHAR(100) NOT NULL,
    description TEXT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY _company_work_department_code_uc (company_code, code),
    KEY idx_work_departments_company_code (company_code),
    KEY idx_work_departments_category_id (category_id),
    KEY idx_work_departments_created_by_user_id (created_by_user_id),
    CONSTRAINT fk_work_departments_category
        FOREIGN KEY (category_id) REFERENCES work_categories(id),
    CONSTRAINT fk_work_departments_created_by_user
        FOREIGN KEY (created_by_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS persona_versions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    scope_type VARCHAR(20) NOT NULL,
    category_id INT NULL,
    department_id INT NULL,
    version_number INT NOT NULL,
    version_label VARCHAR(100) NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'draft',
    is_active TINYINT(1) NOT NULL DEFAULT 0,
    summary TEXT NULL,
    behavior_json TEXT NULL,
    tool_policy_json TEXT NULL,
    approval_policy_json TEXT NULL,
    memory_policy_json TEXT NULL,
    change_note TEXT NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    activated_at DATETIME NULL,
    UNIQUE KEY _category_persona_version_uc (category_id, version_number),
    UNIQUE KEY _department_persona_version_uc (department_id, version_number),
    KEY idx_persona_versions_company_code (company_code),
    KEY idx_persona_versions_scope_type (scope_type),
    KEY idx_persona_versions_category_id (category_id),
    KEY idx_persona_versions_department_id (department_id),
    KEY idx_persona_versions_created_by_user_id (created_by_user_id),
    CONSTRAINT fk_persona_versions_category
        FOREIGN KEY (category_id) REFERENCES work_categories(id),
    CONSTRAINT fk_persona_versions_department
        FOREIGN KEY (department_id) REFERENCES work_departments(id),
    CONSTRAINT fk_persona_versions_created_by_user
        FOREIGN KEY (created_by_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS user_persona_preferences (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    company_code VARCHAR(50) NOT NULL,
    preferred_department_id INT NULL,
    preferred_tone VARCHAR(100) NULL,
    approval_strictness VARCHAR(50) NULL,
    output_format VARCHAR(100) NULL,
    communication_style VARCHAR(100) NULL,
    preferences_json TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_user_persona_preferences_user_id (user_id),
    KEY idx_user_persona_preferences_company_code (company_code),
    KEY idx_user_persona_preferences_preferred_department_id (preferred_department_id),
    CONSTRAINT fk_user_persona_preferences_user
        FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT fk_user_persona_preferences_department
        FOREIGN KEY (preferred_department_id) REFERENCES work_departments(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
