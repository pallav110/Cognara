-- Migration: per-dashboard and per-widget auto-refresh intervals
-- Adds opt-in scheduled refresh at the dashboard or individual widget level,
-- independent of the connection-level refresh_frequency.
--
-- Refresh hierarchy (most specific wins):
--   1. DashboardWidget.refresh_interval_minutes  (widget override)
--   2. Dashboard.refresh_interval_minutes        (dashboard default)
--   3. Connection.refresh_frequency              (existing connection schedule)
--
-- Minimum enforced by the API layer: 15 minutes.
-- NULL means "no schedule at this level" — not "inherit from above".
-- The scheduler resolves inheritance at query time.

ALTER TABLE dashboards
    ADD COLUMN refresh_interval_minutes INT          NULL COMMENT 'Auto-refresh interval in minutes. NULL = manual only.',
    ADD COLUMN next_refresh_at          DATETIME(6)  NULL COMMENT 'Next scheduled refresh (UTC). NULL = not scheduled.',
    ADD INDEX  idx_dashboards_next_refresh_at (next_refresh_at);

ALTER TABLE dashboard_widgets
    ADD COLUMN refresh_interval_minutes INT          NULL COMMENT 'Widget-level refresh override. NULL = inherit dashboard interval.',
    ADD COLUMN next_refresh_at          DATETIME(6)  NULL COMMENT 'Next scheduled refresh (UTC). NULL = not scheduled.',
    ADD INDEX  idx_dashboard_widgets_next_refresh_at (next_refresh_at);
