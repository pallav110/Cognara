-- Widen users.company_id from VARCHAR(10) to VARCHAR(50) so it can hold
-- KB pipeline company codes longer than 10 characters (e.g. "MavenNewDemo").
-- A truncated company_id would silently query the wrong Qdrant collection.
ALTER TABLE users MODIFY COLUMN company_id VARCHAR(50) NULL;
