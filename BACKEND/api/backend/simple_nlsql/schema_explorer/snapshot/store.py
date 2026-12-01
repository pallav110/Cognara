"""Load and slice txt-first schema snapshots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from simple_nlsql.schema_explorer.snapshot.table_index import (
    build_table_index,
    canonical_table_name,
    load_table_index,
    resolve_table_index_key,
    write_table_index,
)


@dataclass(frozen=True)
class SnapshotMeta:
    connection_id: str | int
    company_code: str
    dialect: str
    database: str
    txt_sha256: str
    snapshot_id: str
    table_count: int
    generated_at: str
    connection_name: str | None = None
    host: str | None = None
    catalog_source: str | None = None
    pin_catalog_id: int | None = None
    pin_generation: int | None = None
    pin_snapshot_fingerprint: str | None = None
    pin_scope_fingerprint: str | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SnapshotMeta":
        pin_catalog_id = payload.get("pin_catalog_id")
        pin_generation = payload.get("pin_generation")
        return cls(
            connection_id=payload.get("connection_id", ""),
            company_code=str(payload.get("company_code") or ""),
            dialect=str(payload.get("dialect") or "mysql"),
            database=str(payload.get("database") or ""),
            txt_sha256=str(payload.get("txt_sha256") or ""),
            snapshot_id=str(payload.get("snapshot_id") or ""),
            table_count=int(payload.get("table_count") or 0),
            generated_at=str(payload.get("generated_at") or ""),
            connection_name=payload.get("connection_name"),
            host=payload.get("host"),
            catalog_source=payload.get("catalog_source"),
            pin_catalog_id=int(pin_catalog_id) if pin_catalog_id is not None else None,
            pin_generation=int(pin_generation) if pin_generation is not None else None,
            pin_snapshot_fingerprint=payload.get("pin_snapshot_fingerprint"),
            pin_scope_fingerprint=payload.get("pin_scope_fingerprint"),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "connection_id": self.connection_id,
            "company_code": self.company_code,
            "dialect": self.dialect,
            "database": self.database,
            "txt_sha256": self.txt_sha256,
            "snapshot_id": self.snapshot_id,
            "table_count": self.table_count,
            "generated_at": self.generated_at,
        }
        if self.connection_name:
            payload["connection_name"] = self.connection_name
        if self.host:
            payload["host"] = self.host
        if self.catalog_source:
            payload["catalog_source"] = self.catalog_source
        if self.pin_catalog_id is not None:
            payload["pin_catalog_id"] = self.pin_catalog_id
        if self.pin_generation is not None:
            payload["pin_generation"] = self.pin_generation
        if self.pin_snapshot_fingerprint:
            payload["pin_snapshot_fingerprint"] = self.pin_snapshot_fingerprint
        if self.pin_scope_fingerprint:
            payload["pin_scope_fingerprint"] = self.pin_scope_fingerprint
        return payload


@dataclass(frozen=True)
class SchemaSnapshot:
    schema_text: str
    table_index: dict[str, dict[str, Any]]
    meta: SnapshotMeta
    snapshot_dir: Path

    def read_table_block(self, table_name: str) -> str | None:
        index_key = resolve_table_index_key(self.table_index, table_name)
        if not index_key:
            return None
        entry = self.table_index[index_key]
        if not entry:
            return None
        lines = self.schema_text.splitlines()
        start = int(entry["start_line"]) - 1
        end = int(entry["end_line"])
        return "\n".join(lines[start:end])


def compute_txt_sha256(schema_bytes: bytes) -> str:
    return hashlib.sha256(schema_bytes).hexdigest()


def compute_snapshot_id(txt_sha256: str) -> str:
    return txt_sha256[:12]


def snapshot_dir_for(
    company_code: str,
    connection_id: str | int,
    *,
    base_dir: Path | None = None,
) -> Path:
    from simple_nlsql.settings import SIMPLE_NLSQL_SNAPSHOT_DIR

    root = base_dir or SIMPLE_NLSQL_SNAPSHOT_DIR
    return root / company_code / str(connection_id)


def write_snapshot_files(
    dest_dir: Path,
    schema_text: str,
    *,
    connection_id: str | int,
    company_code: str,
    dialect: str = "mysql",
    database: str = "",
    connection_name: str | None = None,
    host: str | None = None,
    catalog_source: str | None = None,
    pin_catalog_id: int | None = None,
    pin_generation: int | None = None,
    pin_snapshot_fingerprint: str | None = None,
    pin_scope_fingerprint: str | None = None,
) -> SchemaSnapshot:
    dest_dir.mkdir(parents=True, exist_ok=True)
    schema_path = dest_dir / "schema.txt"
    schema_bytes = schema_text.encode("utf-8")
    schema_path.write_bytes(schema_bytes)

    table_index = build_table_index(schema_text)
    write_table_index(table_index, dest_dir / "table_index.json")

    txt_sha256 = compute_txt_sha256(schema_bytes)
    meta = SnapshotMeta(
        connection_id=connection_id,
        company_code=company_code,
        dialect=dialect,
        database=database,
        txt_sha256=txt_sha256,
        snapshot_id=compute_snapshot_id(txt_sha256),
        table_count=len(table_index),
        generated_at=datetime.now(timezone.utc).isoformat(),
        connection_name=connection_name,
        host=host,
        catalog_source=catalog_source,
        pin_catalog_id=pin_catalog_id,
        pin_generation=pin_generation,
        pin_snapshot_fingerprint=pin_snapshot_fingerprint,
        pin_scope_fingerprint=pin_scope_fingerprint,
    )
    (dest_dir / "meta.json").write_text(
        json.dumps(meta.to_dict(), indent=2) + "\n",
        encoding="utf-8",
    )
    return SchemaSnapshot(
        schema_text=schema_text,
        table_index=table_index,
        meta=meta,
        snapshot_dir=dest_dir,
    )


def load_snapshot(snapshot_dir: Path) -> SchemaSnapshot:
    schema_text = (snapshot_dir / "schema.txt").read_text(encoding="utf-8")
    table_index = load_table_index(snapshot_dir / "table_index.json")
    meta_payload = json.loads((snapshot_dir / "meta.json").read_text(encoding="utf-8"))
    return SchemaSnapshot(
        schema_text=schema_text,
        table_index=table_index,
        meta=SnapshotMeta.from_dict(meta_payload),
        snapshot_dir=snapshot_dir,
    )


def slice_table_index(
    table_index: dict[str, dict[str, Any]],
    effective_tables: list[str] | set[str],
) -> dict[str, dict[str, Any]]:
    """Return only tables authorized by RBAC."""
    allowed = {canonical_table_name(str(name)) for name in effective_tables}
    allowed.discard("")
    sliced: dict[str, dict[str, Any]] = {}
    for table_name, entry in table_index.items():
        canonical = canonical_table_name(table_name)
        if canonical in allowed:
            sliced[canonical] = entry
    return sliced
