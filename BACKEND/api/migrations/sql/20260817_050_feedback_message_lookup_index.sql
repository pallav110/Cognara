CREATE INDEX idx_feedback_message_lookup
    ON feedback (
        company_id,
        user_id,
        session_id,
        message_id,
        created_at,
        id
    );
