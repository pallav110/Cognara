"""MetaKB warehouse driver protocol and shared row types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator, Protocol


@dataclass(frozen=True, slots=True)
class DatabaseVersionInfo:
    version: str
    raw: dict[str, Any] = field(default_factory=dict)


TableIdentity = tuple[str, str]


@dataclass(frozen=True, slots=True)
class ObservedTable:
    schema_name: str
    name: str
    entity_type: str | None = None
    database_description: str | None = None
    database_position: int = 0


@dataclass(frozen=True, slots=True)
class ObservedField:
    schema_name: str
    table_name: str
    name: str
    database_type: str
    base_type: str
    database_position: int
    database_is_pk: bool = False
    database_is_nullable: bool | None = None
    database_is_generated: bool | None = None
    database_required: bool = False
    database_default: str | None = None
    database_description: str | None = None


@dataclass(frozen=True, slots=True)
class ObservedForeignKeyColumn:
    source_schema: str
    source_table: str
    source_column: str
    target_schema: str
    target_table: str
    target_column: str
    ordinal_position: int = 0


@dataclass(frozen=True, slots=True)
class ObservedForeignKey:
    constraint_name: str
    source_schema: str
    source_table: str
    target_schema: str
    target_table: str
    columns: tuple[ObservedForeignKeyColumn, ...]


@dataclass(frozen=True, slots=True)
class SampleField:
    name: str
    base_type: str
    effective_type: str | None = None


class MetaKBDriver(Protocol):
    engine: str

    def fetch_database_version(self, conn: Any) -> DatabaseVersionInfo: ...

    def fetch_database_timezone(self, conn: Any) -> str | None: ...

    def iter_tables(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
    ) -> Iterator[ObservedTable]: ...

    def iter_fields(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None = None,
        max_fields_per_table: int,
    ) -> Iterator[ObservedField]: ...

    def iter_foreign_keys(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None = None,
    ) -> Iterator[ObservedForeignKey]: ...
