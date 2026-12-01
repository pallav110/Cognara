-- Generic task orchestration layer
-- Additive migration only. Does not alter existing tables.

CREATE TABLE IF NOT EXISTS work_tasks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    title VARCHAR(255) NOT NULL,
    description TEXT NULL,
    task_type VARCHAR(100) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    priority VARCHAR(32) NOT NULL DEFAULT 'medium',
    approval_state VARCHAR(32) NOT NULL DEFAULT 'not_required',
    category_id INT NULL,
    department_id INT NULL,
    assignee_user_id INT NULL,
    created_by_user_id INT NOT NULL,
    source_type VARCHAR(100) NULL,
    source_id VARCHAR(100) NULL,
    context_json LONGTEXT NULL,
    metadata_json LONGTEXT NULL,
    result_json LONGTEXT NULL,
    tags_json LONGTEXT NULL,
    due_at DATETIME NULL,
    started_at DATETIME NULL,
    completed_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_work_tasks_company_code (company_code),
    KEY idx_work_tasks_task_type (task_type),
    KEY idx_work_tasks_status (status),
    KEY idx_work_tasks_priority (priority),
    KEY idx_work_tasks_approval_state (approval_state),
    KEY idx_work_tasks_category_id (category_id),
    KEY idx_work_tasks_department_id (department_id),
    KEY idx_work_tasks_assignee_user_id (assignee_user_id),
    KEY idx_work_tasks_created_by_user_id (created_by_user_id),
    KEY idx_work_tasks_source_type (source_type),
    KEY idx_work_tasks_source_id (source_id),
    KEY idx_work_tasks_company_updated (company_code, updated_at),
    CONSTRAINT fk_work_tasks_category
        FOREIGN KEY (category_id) REFERENCES work_categories(id),
    CONSTRAINT fk_work_tasks_department
        FOREIGN KEY (department_id) REFERENCES work_departments(id),
    CONSTRAINT fk_work_tasks_assignee_user
        FOREIGN KEY (assignee_user_id) REFERENCES users(id),
    CONSTRAINT fk_work_tasks_created_by_user
        FOREIGN KEY (created_by_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS task_activities (
    id INT AUTO_INCREMENT PRIMARY KEY,
    task_id INT NOT NULL,
    company_code VARCHAR(50) NOT NULL,
    actor_user_id INT NULL,
    event_type VARCHAR(50) NOT NULL,
    note TEXT NULL,
    payload_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_task_activities_task_id (task_id),
    KEY idx_task_activities_company_code (company_code),
    KEY idx_task_activities_actor_user_id (actor_user_id),
    KEY idx_task_activities_event_type (event_type),
    KEY idx_task_activities_task_created (task_id, created_at),
    CONSTRAINT fk_task_activities_task
        FOREIGN KEY (task_id) REFERENCES work_tasks(id) ON DELETE CASCADE,
    CONSTRAINT fk_task_activities_actor_user
        FOREIGN KEY (actor_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
