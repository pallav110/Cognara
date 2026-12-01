-- Add prompt-layer storage for industry/category, company, and user-level prompt stacking.

ALTER TABLE company_configs
    ADD COLUMN general_prompt TEXT NULL,
    ADD COLUMN technical_prompt TEXT NULL;

ALTER TABLE work_categories
    ADD COLUMN general_prompt TEXT NULL,
    ADD COLUMN technical_prompt TEXT NULL;

ALTER TABLE user_persona_preferences
    ADD COLUMN general_prompt TEXT NULL,
    ADD COLUMN technical_prompt TEXT NULL;
