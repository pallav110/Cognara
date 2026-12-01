-- Migration: KB pipeline artifacts table
-- Stores kboutput, final_graph, and issues_log artifacts produced by the KB
-- pipeline, replacing the previous file-based storage in knowledge_base/results/.
-- One row per (company_code, connection_id) pair; upserted on each pipeline run.
--
-- Note: intentionally omits DB-level FOREIGN KEY on connection_id to avoid
-- metadata lock stalls on heavily-used tables (project convention).

CREATE TABLE kb_pipeline_artifacts (
    id              INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    company_code    VARCHAR(100) NOT NULL,
    connection_id   INT NOT NULL DEFAULT 0,
    kb_records      LONGTEXT NULL     COMMENT 'JSON array: accepted knowledgebase records',
    graph_data      LONGTEXT NULL     COMMENT 'JSON: serialized graph (final_graph)',
    issues_log      MEDIUMTEXT NULL   COMMENT 'JSON: {issueslog, review_records, validation_summary}',
    record_count    INT NOT NULL DEFAULT 0,
    rejected_count  INT NOT NULL DEFAULT 0,
    pipeline_status VARCHAR(50) NOT NULL DEFAULT 'success',
    schema_version  VARCHAR(20) NOT NULL DEFAULT '1.0',
    created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_kb_company_connection (company_code, connection_id),
    INDEX idx_kb_company_code (company_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
