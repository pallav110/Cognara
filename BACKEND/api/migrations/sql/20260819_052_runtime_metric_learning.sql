-- Structured runtime metric proposals captured from user clarifications.
-- They remain non-authoritative until reviewed and promoted to kb_knowledge_rules.

ALTER TABLE learning_intents
    ADD COLUMN proposal_json TEXT NULL AFTER extracted_rule,
    ADD COLUMN applied_record_key VARCHAR(512) NULL AFTER proposal_json;

CREATE INDEX idx_learning_intents_applied_record_key
    ON learning_intents (applied_record_key(191));
