-- Migration: feedback review state
-- Adds explicit admin review metadata for company feedback knowledge curation.

ALTER TABLE feedback
    ADD COLUMN review_status VARCHAR(20) NOT NULL DEFAULT 'pending';

ALTER TABLE feedback
    ADD COLUMN reviewed_by_user_id INT NULL;

ALTER TABLE feedback
    ADD COLUMN reviewed_at DATETIME NULL;

ALTER TABLE feedback
    ADD COLUMN review_notes TEXT NULL;

ALTER TABLE feedback
    ADD INDEX idx_feedback_review_status (review_status);

ALTER TABLE feedback
    ADD INDEX idx_feedback_reviewed_by_user_id (reviewed_by_user_id);

ALTER TABLE feedback
    ADD CONSTRAINT fk_feedback_reviewed_by_user
    FOREIGN KEY (reviewed_by_user_id) REFERENCES users(id) ON DELETE SET NULL;

UPDATE feedback
SET
    review_status = CASE
        WHEN feedback_type = 'not_satisfied' AND is_active = 1 THEN 'accepted'
        WHEN feedback_type = 'not_satisfied' AND is_active = 0 THEN 'declined'
        ELSE 'accepted'
    END,
    reviewed_at = COALESCE(updated_at, created_at)
WHERE review_status = 'pending';
