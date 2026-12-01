ALTER TABLE kb_vector_outbox
    ADD COLUMN next_attempt_at DATETIME NULL AFTER locked_at;

CREATE INDEX idx_kb_vo_sched
    ON kb_vector_outbox (status, next_attempt_at, created_at);
