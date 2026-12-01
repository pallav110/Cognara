-- =============================================================================
-- Migration 041 -- Backfill orphan roles missing company_code
-- Date: 2026-06-22
-- =============================================================================

-- Legacy dashboard/connection permission updates created roles without company_code.
-- Infer company from the first member already carrying the role tag.
UPDATE roles r
SET r.company_code = (
    SELECT u.company_id
    FROM users u
    WHERE u.company_id IS NOT NULL
      AND u.roles LIKE CONCAT('%"', r.name, '"%')
    ORDER BY u.id ASC
    LIMIT 1
)
WHERE r.company_code IS NULL
  AND r.is_system = 0;
