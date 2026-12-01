-- Migration: dashboard cover image URL
-- Adds a nullable field to store dashboard cover image S3 link.

ALTER TABLE dashboards
    ADD COLUMN dashboard_cover_url VARCHAR(500) NULL;
