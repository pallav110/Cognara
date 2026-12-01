#!/usr/bin/env python3
"""
Run checked-in SQL migration files explicitly, outside application startup.

This keeps schema mutation out of runtime boot while still giving local/devops
an easy one-shot command to bring an environment up to date.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
from pathlib import Path

from sqlalchemy import text


APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent
# Prefer repo-relative path; fall back to compose-mounted /migrations/sql.
_CANDIDATE_MIGRATION_DIRS = (
    REPO_ROOT / "migrations" / "sql",
    Path("/migrations/sql"),
    APP_DIR / "migrations" / "sql",
)
MIGRATIONS_DIR = next((p for p in _CANDIDATE_MIGRATION_DIRS if p.is_dir()), _CANDIDATE_MIGRATION_DIRS[0])

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


from config.database import Base, db_manager  # noqa: E402


SCHEMA_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    id INT AUTO_INCREMENT PRIMARY KEY,
    file_name VARCHAR(255) NOT NULL UNIQUE,
    checksum VARCHAR(64) NOT NULL,
    applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Apply checked-in SQL migration files to the configured app database.",
    )
    parser.add_argument(
        "--create-model-tables",
        action="store_true",
        help="Run SQLAlchemy Base.metadata.create_all() first. Use only for blank local databases.",
    )
    parser.add_argument(
        "--start-at",
        metavar="FILE_NAME",
        help=(
            "Apply and validate migrations starting at this exact file name. "
            "Use this only when earlier migrations are already recorded in the target database."
        ),
    )
    return parser.parse_args()


def _select_migration_files(
    migration_files: list[Path],
    start_at: str | None,
) -> list[Path]:
    if not start_at:
        return migration_files

    available_names = {path.name for path in migration_files}
    if start_at not in available_names:
        raise RuntimeError(
            f"Migration start file {start_at!r} was not found in {MIGRATIONS_DIR}"
        )
    return [path for path in migration_files if path.name >= start_at]


def _split_sql_statements(raw_sql: str) -> list[str]:
    statements: list[str] = []
    buffer: list[str] = []

    for line in raw_sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buffer.append(line)

    flattened = "\n".join(buffer)
    for chunk in flattened.split(";"):
        statement = chunk.strip()
        if statement:
            statements.append(statement)
    return statements


def _checksum_for_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_expected_already_applied_error(exc: Exception) -> bool:
    message = str(exc).lower()
    expected_tokens = (
        "duplicate column name",
        "duplicate key name",
        "duplicate foreign key constraint name",
        "already exists",
    )
    return any(token in message for token in expected_tokens)


async def _ensure_schema_migrations_table(conn) -> None:
    await conn.execute(text(SCHEMA_MIGRATIONS_TABLE_SQL))


async def _get_applied_migrations(conn) -> dict[str, str]:
    result = await conn.execute(
        text("SELECT file_name, checksum FROM schema_migrations ORDER BY id ASC")
    )
    return {row.file_name: row.checksum for row in result.fetchall()}


async def _apply_migration_file(conn, path: Path) -> tuple[int, int]:
    applied_statement_count = 0
    skipped_statement_count = 0
    raw_sql = path.read_text(encoding="utf-8")
    for statement in _split_sql_statements(raw_sql):
        try:
            await conn.execute(text(statement))
            applied_statement_count += 1
        except Exception as exc:
            if _is_expected_already_applied_error(exc):
                skipped_statement_count += 1
                print(
                    "[MIGRATIONS] SKIP STATEMENT "
                    f"file={path.name} reason={str(exc).splitlines()[0]}"
                )
                continue
            raise
    return applied_statement_count, skipped_statement_count


async def main() -> int:
    args = parse_args()
    migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not migration_files:
        raise RuntimeError(f"No SQL migration files found in {MIGRATIONS_DIR}")
    migration_files = _select_migration_files(migration_files, args.start_at)

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    applied_count = 0
    skipped_count = 0

    try:
        async with db_manager.engine.begin() as conn:
            if args.create_model_tables:
                await conn.run_sync(Base.metadata.create_all)
                print("[MIGRATIONS] Base.metadata.create_all() completed")

            await _ensure_schema_migrations_table(conn)
            applied_map = await _get_applied_migrations(conn)

            for path in migration_files:
                file_name = path.name
                checksum = _checksum_for_file(path)
                existing_checksum = applied_map.get(file_name)

                if existing_checksum:
                    if existing_checksum != checksum:
                        raise RuntimeError(
                            f"Migration {file_name} was already applied with a different checksum. "
                            "Create a new migration file instead of modifying an applied one."
                        )
                    skipped_count += 1
                    print(f"[MIGRATIONS] SKIP {file_name} (already applied)")
                    continue

                applied_statements, skipped_statements = await _apply_migration_file(conn, path)
                await conn.execute(
                    text(
                        """
                        INSERT INTO schema_migrations (file_name, checksum)
                        VALUES (:file_name, :checksum)
                        """
                    ),
                    {
                        "file_name": file_name,
                        "checksum": checksum,
                    },
                )
                applied_count += 1
                print(
                    f"[MIGRATIONS] APPLY {file_name} "
                    f"applied_statements={applied_statements} "
                    f"skipped_statements={skipped_statements}"
                )
    finally:
        if db_manager.engine is not None:
            await db_manager.engine.dispose()

    print(
        f"[MIGRATIONS] complete applied={applied_count} skipped={skipped_count} "
        f"directory={MIGRATIONS_DIR}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
