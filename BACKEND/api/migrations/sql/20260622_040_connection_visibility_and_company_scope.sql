-- =============================================================================
-- Migration 040 -- Connection visibility and company scope
-- Date: 2026-06-22
-- =============================================================================

ALTER TABLE connections
    ADD COLUMN visibility VARCHAR(20) NOT NULL DEFAULT 'personal';

ALTER TABLE connections
    ADD COLUMN user_permissions TEXT NULL;

UPDATE connections c
INNER JOIN users u ON u.id = c.user_id
SET c.company_code = u.company_id
WHERE c.company_code IS NULL
  AND u.company_id IS NOT NULL;

UPDATE connections
SET visibility = 'company_shared'
WHERE role_permissions IS NOT NULL
  AND role_permissions != '[]'
  AND role_permissions != '';

CREATE INDEX idx_connections_company_visibility
    ON connections (company_code, visibility, is_deleted);
