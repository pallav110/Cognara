-- =============================================================================
-- Migration 042 -- Roles unique per company, not globally per name
-- Date: 2026-06-22
-- =============================================================================
--
-- Legacy schema enforced UNIQUE(roles.name) via ix_roles_name, which blocks the
-- same role tag (e.g. "sales") in different companies. Application logic and
-- Role ORM expect UNIQUE(company_code, name) instead.

ALTER TABLE roles
    DROP INDEX ix_roles_name;

CREATE INDEX ix_roles_name
    ON roles (name);

ALTER TABLE roles
    ADD UNIQUE KEY _company_role_uc (company_code, name);
