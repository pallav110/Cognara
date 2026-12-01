-- Stage 4: keep technical truth, source meaning, AI proposals, governed working
-- meaning, and approved meaning independent. This migration is schema-only;
-- existing pre-Gate-1 ai_description values are intentionally not promoted or
-- copied into ai_proposed_description.
ALTER TABLE kb_knowledge_entities
    ADD COLUMN technical_description TEXT NULL AFTER business_name,
    ADD COLUMN ai_proposed_description TEXT NULL AFTER ai_description,
    ADD COLUMN business_description TEXT NULL AFTER ai_proposed_description,
    ADD COLUMN description_source VARCHAR(64) NULL AFTER approved_description,
    ADD COLUMN description_confidence FLOAT NULL AFTER description_source,
    ADD COLUMN evidence_ids_json LONGTEXT NULL AFTER source_claim_ids_json;
