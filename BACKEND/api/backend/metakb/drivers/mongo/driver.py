"""MongoDB MetaKB metadata driver (collection list + document sampling)."""

from __future__ import annotations

from typing import Any, Iterator

from metakb.constants import SYNC_MAX_FIELDS_PER_TABLE
from metakb.drivers.base import (
    DatabaseVersionInfo,
    ObservedField,
    ObservedForeignKey,
    ObservedTable,
    TableIdentity,
)
from metakb.drivers.mongo.connection import MongoWarehouseHandle
from metakb.drivers.mongo.sampling import (
    is_system_collection,
    iter_inferred_fields,
    list_authorized_collection_names,
    sample_collection_field_map,
)
from metakb.drivers.type_mapping import map_database_type_to_base_type


class MongoDriver:
    engine = "mongodb"

    def fetch_database_version(self, conn: Any) -> DatabaseVersionInfo:
        handle = self._handle(conn)
        build_info = handle.client.admin.command("buildInfo")
        version = str(build_info.get("version") or "unknown")
        return DatabaseVersionInfo(version=version, raw=dict(build_info))

    def fetch_database_timezone(self, conn: Any) -> str | None:
        return "UTC"

    def iter_tables(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
    ) -> Iterator[ObservedTable]:
        handle = self._handle(conn)
        position = 0
        for name in sorted(list_authorized_collection_names(handle.db)):
            if is_system_collection(name):
                continue
            yield ObservedTable(
                schema_name="",
                name=str(name),
                entity_type="collection",
                database_position=position,
            )
            position += 1

    def iter_fields(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None,
        max_fields_per_table: int,
    ) -> Iterator[ObservedField]:
        handle = self._handle(conn)
        allowed_tables: set[str] | None = None
        if table_identities:
            allowed_tables = {table for _, table in table_identities}

        cap = min(int(max_fields_per_table or SYNC_MAX_FIELDS_PER_TABLE), SYNC_MAX_FIELDS_PER_TABLE)
        for collection_name in sorted(list_authorized_collection_names(handle.db)):
            if is_system_collection(collection_name):
                continue
            if allowed_tables is not None and collection_name not in allowed_tables:
                continue
            collection = handle.db[collection_name]
            field_map = sample_collection_field_map(collection)
            for field_name, database_type, position in iter_inferred_fields(
                field_map,
                schema_name="",
                table_name=collection_name,
                max_fields=cap,
            ):
                base_type = map_database_type_to_base_type(self.engine, database_type)
                yield ObservedField(
                    schema_name="",
                    table_name=collection_name,
                    name=field_name[:254],
                    database_type=database_type,
                    base_type=base_type,
                    database_position=position,
                    database_is_pk=field_name == "_id",
                    database_is_nullable=True,
                    database_required=False,
                )

    def iter_foreign_keys(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None,
    ) -> Iterator[ObservedForeignKey]:
        return iter(())

    @staticmethod
    def _handle(conn: Any) -> MongoWarehouseHandle:
        if isinstance(conn, MongoWarehouseHandle):
            return conn
        raise TypeError("Mongo MetaKB driver requires MongoWarehouseHandle connection")
