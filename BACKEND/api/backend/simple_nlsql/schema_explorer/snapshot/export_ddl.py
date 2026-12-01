"""Ingest existing DDL text fixtures into the snapshot store."""

from __future__ import annotations

import shutil
from pathlib import Path

from simple_nlsql.schema_explorer.snapshot.store import SchemaSnapshot, write_snapshot_files


def export_ddl_fixture(
    source_path: Path,
    dest_dir: Path,
    *,
    connection_id: str | int,
    company_code: str,
    dialect: str = "mysql",
    database: str = "",
    connection_name: str | None = None,
    host: str | None = None,
) -> SchemaSnapshot:
    """Copy a DDL text file into the snapshot directory and build index + meta."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_schema = dest_dir / "schema.txt"
    shutil.copyfile(source_path, dest_schema)
    schema_text = dest_schema.read_text(encoding="utf-8")
    return write_snapshot_files(
        dest_dir,
        schema_text,
        connection_id=connection_id,
        company_code=company_code,
        dialect=dialect,
        database=database,
        connection_name=connection_name,
        host=host,
    )
