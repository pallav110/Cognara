-- Member-to-department assignment
-- Additive migration only. Does not alter existing user rows.

CREATE TABLE IF NOT EXISTS user_department_assignments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    company_code VARCHAR(50) NOT NULL,
    department_id INT NOT NULL,
    assigned_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_user_department_assignments_user_id (user_id),
    KEY idx_user_department_assignments_company_code (company_code),
    KEY idx_user_department_assignments_department_id (department_id),
    KEY idx_user_department_assignments_assigned_by_user_id (assigned_by_user_id),
    CONSTRAINT fk_user_department_assignments_user
        FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT fk_user_department_assignments_department
        FOREIGN KEY (department_id) REFERENCES work_departments(id),
    CONSTRAINT fk_user_department_assignments_assigned_by_user
        FOREIGN KEY (assigned_by_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
