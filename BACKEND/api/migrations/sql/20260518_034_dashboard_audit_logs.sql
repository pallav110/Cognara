-- Migration: dashboard audit logs
-- Stores a human-readable activity trail for every dashboard:
-- creation, updates, widget adds/removes, permission changes, reverts, deletions.
--
-- dashboard_id / user_id use SET NULL on delete so log history survives
-- after a dashboard or user is removed.

CREATE TABLE IF NOT EXISTS dashboard_logs (
    id              INT             NOT NULL AUTO_INCREMENT,
    dashboard_id    INT             NULL COMMENT 'FK to dashboards; NULL after dashboard deleted',
    dashboard_name  VARCHAR(255)    NOT NULL COMMENT 'Snapshot of dashboard name at log time',
    user_id         INT             NULL COMMENT 'FK to users; NULL after user deleted',
    user_name       VARCHAR(100)    NOT NULL COMMENT 'Snapshot of username at log time',

    -- Action type key (e.g. dashboard_created, widget_added, …)
    action          VARCHAR(50)     NOT NULL,

    -- Human-readable sentence shown in the UI activity feed
    action_label    VARCHAR(500)    NOT NULL,

    -- JSON snapshots of state before and after the action (NULL where not applicable)
    before_state    LONGTEXT        NULL,
    after_state     LONGTEXT        NULL,

    created_at      DATETIME(6)     NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    PRIMARY KEY (id),
    INDEX idx_dashboard_logs_dashboard_id (dashboard_id),
    INDEX idx_dashboard_logs_user_id      (user_id),
    INDEX idx_dashboard_logs_action       (action),
    INDEX idx_dashboard_logs_created_at   (created_at),

    CONSTRAINT fk_dashboard_logs_dashboard
        FOREIGN KEY (dashboard_id) REFERENCES dashboards(id) ON DELETE SET NULL,
    CONSTRAINT fk_dashboard_logs_user
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
);
