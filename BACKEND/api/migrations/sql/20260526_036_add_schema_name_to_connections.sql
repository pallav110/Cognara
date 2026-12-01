-- Add schema_name column to connections table for Postgres/schema-specific connection support
ALTER TABLE connections ADD COLUMN schema_name VARCHAR(255) NULL;
