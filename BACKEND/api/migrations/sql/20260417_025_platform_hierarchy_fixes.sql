-- =============================================================================
-- Migration 025 -- Platform Context Hierarchy Fixes
-- Date: 2026-04-17
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. industries
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS industries (
    id          INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
    code        VARCHAR(50)  NOT NULL,
    name        VARCHAR(255) NOT NULL,
    description TEXT         NULL,
    is_active   TINYINT      NOT NULL DEFAULT 1,
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_industry_code (code),
    KEY idx_industry_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- -----------------------------------------------------------------------------
-- 2. industry_contexts
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS industry_contexts (
    id                  INT         NOT NULL AUTO_INCREMENT PRIMARY KEY,
    industry_id         INT         NOT NULL,
    context_type        VARCHAR(32) NOT NULL DEFAULT 'general',
    content             TEXT        NOT NULL,
    is_active           TINYINT     NOT NULL DEFAULT 1,
    created_by_user_id  INT         NULL,
    created_at          DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_ic_industry_id  (industry_id),
    KEY idx_ic_context_type (context_type),
    CONSTRAINT fk_ic_industry
        FOREIGN KEY (industry_id) REFERENCES industries (id) ON DELETE CASCADE,
    CONSTRAINT fk_ic_created_by
        FOREIGN KEY (created_by_user_id) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- -----------------------------------------------------------------------------
-- 3. company_configs -- add industry_code
-- -----------------------------------------------------------------------------
ALTER TABLE company_configs
    ADD COLUMN industry_code VARCHAR(50) NULL AFTER company_code;

ALTER TABLE company_configs
    ADD INDEX idx_cc_industry_code (industry_code);

-- Back-fill: derive a slug from the existing industry_name free-text field.
-- Teams should update these to proper industries.code values after seeding.
UPDATE company_configs
SET    industry_code = LOWER(REPLACE(TRIM(industry_name), ' ', '_'))
WHERE  industry_code IS NULL
  AND  industry_name IS NOT NULL
  AND  TRIM(industry_name) <> '';

-- -----------------------------------------------------------------------------
-- 4. connections -- add company_code + back-fill from users
-- -----------------------------------------------------------------------------
ALTER TABLE connections
    ADD COLUMN company_code VARCHAR(50) NULL AFTER user_id;

ALTER TABLE connections
    ADD INDEX idx_conn_company_code (company_code);

UPDATE connections c
JOIN   users u ON u.id = c.user_id
SET    c.company_code = u.company_id
WHERE  c.company_code IS NULL
  AND  u.company_id IS NOT NULL;

-- -----------------------------------------------------------------------------
-- 5. roles -- rename company_id -> company_code, widen VARCHAR(10 -> 50)
-- -----------------------------------------------------------------------------
-- CHANGE COLUMN renames the column; MySQL automatically updates any indexes
-- that reference it, so _company_role_uc (company_id, name) becomes
-- _company_role_uc (company_code, name) without a separate DROP/ADD.
ALTER TABLE roles
    CHANGE COLUMN company_id company_code VARCHAR(50) NULL;

-- -----------------------------------------------------------------------------
-- 6. feedback -- widen company_id VARCHAR(10 -> 50)
-- -----------------------------------------------------------------------------
ALTER TABLE feedback
    MODIFY COLUMN company_id VARCHAR(50) NOT NULL;

-- -----------------------------------------------------------------------------
-- 7. admin_query_training_examples -- widen company_id VARCHAR(10 -> 50)
-- -----------------------------------------------------------------------------
ALTER TABLE admin_query_training_examples
    MODIFY COLUMN company_id VARCHAR(50) NOT NULL;

-- -----------------------------------------------------------------------------
-- 8. connection_table_preferences -- back-fill company_code for existing rows
-- -----------------------------------------------------------------------------
UPDATE connection_table_preferences ctp
JOIN   connections c ON c.id = ctp.connection_id
SET    ctp.company_code = c.company_code
WHERE  ctp.company_code IS NULL
  AND  c.company_code IS NOT NULL;
