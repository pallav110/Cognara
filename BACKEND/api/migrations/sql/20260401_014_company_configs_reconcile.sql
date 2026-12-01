-- Repair migration for older company_configs tables where the richer company
-- profile fields were not added successfully by 20260331_013.
-- This stays focused on the missing profile columns so it does not duplicate
-- the earlier prompt-layer migration.

ALTER TABLE company_configs
    ADD COLUMN industry_name VARCHAR(255) NULL AFTER technical_prompt;

ALTER TABLE company_configs
    ADD COLUMN website VARCHAR(500) NULL AFTER industry_name;

ALTER TABLE company_configs
    ADD COLUMN address VARCHAR(500) NULL AFTER website;
