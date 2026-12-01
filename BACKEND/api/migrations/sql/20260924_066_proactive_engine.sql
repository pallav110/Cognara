-- =============================================================================
-- Migration 066 — Proactive Engine: unified multi-source chat
-- Date: 2026-09-24
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================
--
-- Additive only. Apply BEFORE deploying the matching backend build: the ORM
-- selects chat_sessions.session_kind / parent_session_id on every chat query.
--
-- chat_sessions.session_kind      standard | unified
-- chat_sessions.parent_session_id hidden per-source branch sessions of a
--                                 unified session (excluded from chat lists)
-- chat_session_sources            sources attached to a unified session
-- engine_memory                   answered clarifications reused on later turns
-- doc_intel_ingest_jobs.*         document semantic profile + enrichment status
--
-- New tables deliberately have no FOREIGN KEYs: creating an FK takes a
-- metadata lock on the parent (connections / chat_sessions are hot on shared
-- DBs and an idle transaction there queues every other query behind the DDL).
-- The engine drops orphaned source rows itself.

SET SESSION lock_wait_timeout = 5;

ALTER TABLE chat_sessions
  ADD COLUMN session_kind VARCHAR(16) NOT NULL DEFAULT 'standard',
  ADD COLUMN parent_session_id INT NULL;

CREATE INDEX ix_chat_sessions_parent_session_id
  ON chat_sessions (parent_session_id);

CREATE TABLE IF NOT EXISTS chat_session_sources (
    id INT NOT NULL AUTO_INCREMENT,
    session_id INT NOT NULL,
    source_kind VARCHAR(16) NOT NULL,
    connection_id INT NULL,
    group_id INT NULL,
    branch_session_id INT NULL,
    pending_interrupt TINYINT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    INDEX ix_chat_session_sources_session_id (session_id),
    INDEX ix_chat_session_sources_connection_id (connection_id),
    INDEX ix_chat_session_sources_group_id (group_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS engine_memory (
    id INT NOT NULL AUTO_INCREMENT,
    company_code VARCHAR(50) NOT NULL,
    user_id INT NULL,
    source_signature VARCHAR(255) NOT NULL DEFAULT '',
    question_text TEXT NOT NULL,
    question_terms TEXT NOT NULL,
    clarification_question TEXT NULL,
    answer_text TEXT NOT NULL,
    hits INT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at DATETIME NULL,
    PRIMARY KEY (id),
    INDEX ix_engine_memory_company_code (company_code),
    INDEX ix_engine_memory_user_id (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE doc_intel_ingest_jobs
  ADD COLUMN semantic_profile_json JSON NULL,
  ADD COLUMN enrich_status VARCHAR(20) NULL;
