-- Roles started with a global unique index on name (ix_roles_name). Adding the
-- company_code column and SQLAlchemy's composite constraint to the model did not
-- alter existing databases, so two companies could not use the same role name.
--
-- Keep name indexed for lookups, but enforce uniqueness per company instead.
ALTER TABLE roles
    DROP INDEX ix_roles_name;

ALTER TABLE roles
    ADD UNIQUE INDEX _company_role_uc (company_code, name);

ALTER TABLE roles
    ADD INDEX ix_roles_name (name);
