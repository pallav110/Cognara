-- Default all system-managed available tables to selected so AI sees the full schema.
-- This preserves explicit user curation (`selection_source = 'user'`).

UPDATE connection_table_preferences
SET
    is_selected = 1,
    updated_at = UTC_TIMESTAMP()
WHERE is_available = 1
  AND is_selected = 0
  AND COALESCE(selection_source, 'system') = 'system';
