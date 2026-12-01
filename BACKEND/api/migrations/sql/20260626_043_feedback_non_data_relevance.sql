-- =============================================================================
-- Migration 043 -- Non-data feedback relevance score
-- Date: 2026-06-26
-- =============================================================================
--
-- Backs the Non-Data Feedback workflow (company knowledge / terminology
-- corrections rather than SQL feedback). When a user's feedback is classified
-- as non-data, a lite LLM scores how relevant the correction is to the
-- company's knowledge (0-100). Accepted rows (score >= threshold) persist the
-- score so the admin review queue can display it.
--
-- The column is NULL-able so every existing feedback row (data / SQL feedback)
-- stays valid; a NULL relevance_score simply means "not a scored non-data rule".

ALTER TABLE feedback
    ADD COLUMN relevance_score INT NULL AFTER rule_text;
