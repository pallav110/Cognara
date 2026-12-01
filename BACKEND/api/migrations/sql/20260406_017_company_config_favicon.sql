-- Add favicon asset URL to company config records.

ALTER TABLE company_configs
    ADD COLUMN favicon_url VARCHAR(500) NULL AFTER og_image_url;
