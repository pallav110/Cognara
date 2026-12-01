"""
Migration helper: Create audit_logs table

This Python helper was previously named with 'alembic' in the filename.
Renamed to avoid implying the project uses Alembic which it does not.

The file contains a conceptual upgrade/downgrade representation and is
intended as reference. Actual runtime migrations are applied via SQL
files under `migrations/sql/` and the `backend/scripts/run_sql_migrations.py`
runner.
"""

from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey
from datetime import datetime, timezone


def upgrade():
    """Forward migration (conceptual).

    Note: the project's runtime migration runner uses SQL files in
    `migrations/sql/`. This helper is kept for reference only.
    """
    # This function is intentionally a no-op reference.
    pass


def downgrade():
    """Rollback (conceptual)."""
    pass
