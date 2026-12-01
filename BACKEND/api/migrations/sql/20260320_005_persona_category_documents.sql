-- Category-linked company knowledge files for persona/category creation flow.
-- Additive migration for the existing company_config_documents table.

ALTER TABLE company_config_documents
    ADD COLUMN source_type VARCHAR(50) NULL AFTER file_key;

ALTER TABLE company_config_documents
    ADD COLUMN source_id VARCHAR(100) NULL AFTER source_type;

CREATE INDEX idx_company_config_documents_source_type
    ON company_config_documents (source_type);

CREATE INDEX idx_company_config_documents_source_lookup
    ON company_config_documents (company_code, source_type, source_id);
