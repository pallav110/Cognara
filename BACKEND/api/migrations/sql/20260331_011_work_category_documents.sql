-- Category-linked uploaded files for persona/category management.

CREATE TABLE IF NOT EXISTS work_category_documents (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    category_id INT NOT NULL,
    file_name VARCHAR(255) NOT NULL,
    file_url VARCHAR(500) NOT NULL,
    file_key VARCHAR(700) NOT NULL,
    context TEXT NULL,
    context_status VARCHAR(32) NULL DEFAULT 'none',
    context_error TEXT NULL,
    context_updated_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_work_category_documents_company_code (company_code),
    KEY idx_work_category_documents_category_id (category_id),
    CONSTRAINT fk_work_category_documents_category
        FOREIGN KEY (category_id) REFERENCES work_categories(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
