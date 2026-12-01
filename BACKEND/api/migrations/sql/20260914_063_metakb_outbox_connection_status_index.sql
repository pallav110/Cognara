-- =============================================================================
-- Migration: 20260914_063_metakb_outbox_connection_status_index.sql
-- Description: Index MetaKB outbox rows by connection + status for coalescing,
--              stale-claim ops queries, and per-connection admin visibility.
-- Engine: InnoDB, utf8mb4_unicode_ci
-- =============================================================================

CREATE INDEX ix_metakb_outbox_connection_status
    ON metakb_event_outbox (company_code, connection_id, status, created_at);
