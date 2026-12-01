-- Durable agent workflow state for queue-backed agentic pipelines.

CREATE TABLE IF NOT EXISTS agent_runs (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_code VARCHAR(50) NOT NULL,
    user_id INT NOT NULL,
    connection_id INT NULL,
    surface_type VARCHAR(50) NOT NULL DEFAULT 'chat',
    pipeline_key VARCHAR(100) NOT NULL DEFAULT 'default',
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    current_stage VARCHAR(50) NULL,
    priority VARCHAR(32) NOT NULL DEFAULT 'medium',
    source_type VARCHAR(100) NULL,
    source_id VARCHAR(100) NULL,
    prompt LONGTEXT NULL,
    input_json LONGTEXT NULL,
    context_json LONGTEXT NULL,
    output_json LONGTEXT NULL,
    error_json LONGTEXT NULL,
    started_at DATETIME NULL,
    completed_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_agent_runs_company_code (company_code),
    KEY idx_agent_runs_user_id (user_id),
    KEY idx_agent_runs_connection_id (connection_id),
    KEY idx_agent_runs_surface_type (surface_type),
    KEY idx_agent_runs_pipeline_key (pipeline_key),
    KEY idx_agent_runs_status (status),
    KEY idx_agent_runs_current_stage (current_stage),
    KEY idx_agent_runs_priority (priority),
    KEY idx_agent_runs_source_type (source_type),
    KEY idx_agent_runs_source_id (source_id),
    KEY idx_agent_runs_company_updated (company_code, updated_at),
    CONSTRAINT fk_agent_runs_user
        FOREIGN KEY (user_id) REFERENCES users(id),
    CONSTRAINT fk_agent_runs_connection
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_steps (
    id INT AUTO_INCREMENT PRIMARY KEY,
    run_id INT NOT NULL,
    company_code VARCHAR(50) NOT NULL,
    step_key VARCHAR(100) NOT NULL,
    stage_key VARCHAR(50) NOT NULL,
    queue_name VARCHAR(100) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    step_order INT NOT NULL DEFAULT 1,
    attempt_count INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    blocking_task_id INT NULL,
    input_json LONGTEXT NULL,
    result_json LONGTEXT NULL,
    error_json LONGTEXT NULL,
    scheduled_at DATETIME NULL,
    started_at DATETIME NULL,
    completed_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_agent_steps_run_step_key (run_id, step_key),
    UNIQUE KEY uq_agent_steps_run_step_order (run_id, step_order),
    KEY idx_agent_steps_company_code (company_code),
    KEY idx_agent_steps_stage_key (stage_key),
    KEY idx_agent_steps_queue_name (queue_name),
    KEY idx_agent_steps_status (status),
    KEY idx_agent_steps_blocking_task_id (blocking_task_id),
    CONSTRAINT fk_agent_steps_run
        FOREIGN KEY (run_id) REFERENCES agent_runs(id) ON DELETE CASCADE,
    CONSTRAINT fk_agent_steps_blocking_task
        FOREIGN KEY (blocking_task_id) REFERENCES work_tasks(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_events (
    id INT AUTO_INCREMENT PRIMARY KEY,
    run_id INT NOT NULL,
    step_id INT NULL,
    company_code VARCHAR(50) NOT NULL,
    actor_type VARCHAR(32) NOT NULL DEFAULT 'system',
    actor_user_id INT NULL,
    event_type VARCHAR(64) NOT NULL,
    message TEXT NULL,
    payload_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_agent_events_run_id (run_id),
    KEY idx_agent_events_step_id (step_id),
    KEY idx_agent_events_company_code (company_code),
    KEY idx_agent_events_actor_user_id (actor_user_id),
    KEY idx_agent_events_event_type (event_type),
    KEY idx_agent_events_run_created (run_id, created_at),
    CONSTRAINT fk_agent_events_run
        FOREIGN KEY (run_id) REFERENCES agent_runs(id) ON DELETE CASCADE,
    CONSTRAINT fk_agent_events_step
        FOREIGN KEY (step_id) REFERENCES agent_steps(id) ON DELETE CASCADE,
    CONSTRAINT fk_agent_events_actor_user
        FOREIGN KEY (actor_user_id) REFERENCES users(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
