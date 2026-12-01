-- Add the missing widgets_snapshot column to dashboard_versions table
-- This fixes the "Unknown column 'dashboard_versions.widgets_snapshot'" error

ALTER TABLE dashboard_versions 
ADD COLUMN widgets_snapshot TEXT NULL;

-- Update existing records to have a default empty JSON array
UPDATE dashboard_versions 
SET widgets_snapshot = '[]' 
WHERE widgets_snapshot IS NULL;

-- Verify the column was added
DESCRIBE dashboard_versions;
