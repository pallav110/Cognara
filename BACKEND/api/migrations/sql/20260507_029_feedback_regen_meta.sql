-- Migration: feedback regeneration metadata
-- Backs the auto-regeneration loop documented in REGEN_PLAN.md.
-- Already applied manually on the dev DB on 2026-05-07; this file exists so a
-- fresh bootstrap of the schema picks the columns up via run_sql_migrations.py.
--
-- Columns:
--   accepted_sql_index   — admin's chosen candidate index (0..N-1) on accept
--   regenerated_at       — last successful candidate-set regeneration timestamp
--   regeneration_status  — pending | running | done | failed | skipped
--   regeneration_error   — exception text captured by the Celery handler on failure
--
-- All columns are NULL-able so existing rows pre-migration stay valid (legacy
-- feedback rows behave as if no regeneration has ever run for them).

ALTER TABLE feedback
    ADD COLUMN accepted_sql_index  INT          NULL AFTER proposed_sql,
    ADD COLUMN regenerated_at      DATETIME     NULL AFTER accepted_sql_index,
    ADD COLUMN regeneration_status VARCHAR(20)  NULL AFTER regenerated_at,
    ADD COLUMN regeneration_error  TEXT         NULL AFTER regeneration_status;
