-- Migration: dashboard scheduled email delivery + execution run log
--
-- dashboard_email_schedules: stores periodic PDF-email schedules for dashboards.
--   Users specify recipients, frequency (daily/weekly/monthly), time, and timezone.
--   On CREATE/UPDATE the API enqueues a Celery task with eta=next_run_at so the
--   worker executes off the API container at exactly the right moment.
--   After each send the worker self-schedules the next run by re-enqueuing with
--   a new ETA — no APScheduler polling in the API process.
--
-- schedule_run_logs: append-only execution log for both report and dashboard
--   email schedules.  Written by the Celery worker at task start (status='running')
--   and updated to 'success', 'failed', or 'skipped' on completion.

CREATE TABLE IF NOT EXISTS dashboard_email_schedules (
    id               INT          NOT NULL AUTO_INCREMENT,
    dashboard_id     INT          NOT NULL,
    user_id          INT          NOT NULL,
    recipient_emails LONGTEXT     NOT NULL            COMMENT 'JSON array of email strings',
    include_sender   TINYINT(1)   NOT NULL DEFAULT 1  COMMENT '1 = add owner email to recipients',
    frequency        VARCHAR(20)  NOT NULL            COMMENT 'daily | weekly | monthly',
    schedule_time    VARCHAR(10)  NOT NULL            COMMENT 'HH:MM 24-hour local time',
    day_of_week      INT          NULL                COMMENT '0-6 (Mon-Sun) for weekly schedules',
    day_of_month     INT          NULL                COMMENT '1-31 for monthly schedules',
    timezone         VARCHAR(50)  NOT NULL DEFAULT 'UTC',
    custom_subject   VARCHAR(200) NULL,
    custom_message   VARCHAR(500) NULL,
    is_active        TINYINT(1)   NOT NULL DEFAULT 1,
    last_sent_at     DATETIME     NULL,
    next_run_at      DATETIME     NULL                COMMENT 'UTC naive; used as Celery ETA',
    created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    INDEX ix_des_dashboard_id (dashboard_id),
    INDEX ix_des_user_id      (user_id),
    INDEX ix_des_next_run_at  (next_run_at),
    CONSTRAINT fk_des_dashboard FOREIGN KEY (dashboard_id) REFERENCES dashboards (id),
    CONSTRAINT fk_des_user      FOREIGN KEY (user_id)      REFERENCES users (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;


CREATE TABLE IF NOT EXISTS schedule_run_logs (
    id                   INT         NOT NULL AUTO_INCREMENT,
    schedule_type        VARCHAR(20) NOT NULL  COMMENT 'report | dashboard',
    schedule_id          INT         NOT NULL  COMMENT 'FK into report_email_schedules or dashboard_email_schedules',
    status               VARCHAR(20) NOT NULL  COMMENT 'running | success | failed | skipped',
    run_at               DATETIME    NOT NULL  COMMENT 'The ETA / triggered_at value the task was enqueued with',
    started_at           DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at          DATETIME    NULL,
    recipient_count      INT         NULL,
    error_message        TEXT        NULL,
    next_run_enqueued_at DATETIME    NULL      COMMENT 'ETA of the next task enqueued after this run',
    PRIMARY KEY (id),
    INDEX ix_srl_schedule_id   (schedule_id),
    INDEX ix_srl_type_id       (schedule_type, schedule_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
