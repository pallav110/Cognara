-- Add richer company profile fields for superadmin company management.

ALTER TABLE company_configs
    ADD COLUMN IF NOT EXISTS industry_name VARCHAR(255) NULL AFTER technical_prompt,
    ADD COLUMN IF NOT EXISTS website VARCHAR(500) NULL AFTER industry_name,
    ADD COLUMN IF NOT EXISTS address VARCHAR(500) NULL AFTER website;
