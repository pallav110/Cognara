from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from jev_nlsql.types import CatalogSnapshot, Column, ForeignKey, Table, TypeFamily

_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+[`\"]?(\w+)[`\"]?\s*\((.*?)\)\s*(?:ENGINE|;)",
    re.IGNORECASE | re.DOTALL,
)
_COLUMN_LINE_RE = re.compile(
    r"^[`\"]?(\w+)[`\"]?\s+(\w+(?:\([^)]*\))?(?:\s+\w+)*)",
    re.IGNORECASE,
)
_COMMENT_RE = re.compile(r"COMMENT\s+'((?:\\'|[^'])*)'", re.IGNORECASE)
_ENUM_VALUES_RE = re.compile(r"enum\s*\(([^)]+)\)", re.IGNORECASE)
_PRIMARY_KEY_RE = re.compile(
    r"PRIMARY\s+KEY\s*\(\s*`?([\w`,\s]+)`?\s*\)",
    re.IGNORECASE,
)
_FOREIGN_KEY_RE = re.compile(
    r"FOREIGN\s+KEY\s*\(\s*`?([\w`,\s]+)`?\s*\)\s*REFERENCES\s+[`\"]?(\w+)[`\"]?\s*\(\s*`?([\w`,\s]+)`?\s*\)",
    re.IGNORECASE,
)
_KEY_INDEX_RE = re.compile(r"^\s*(?:KEY|INDEX)\s+", re.IGNORECASE)
_CONSTRAINT_LINE_RE = re.compile(r"^\s*(?:PRIMARY|FOREIGN|UNIQUE|CONSTRAINT|KEY|INDEX|FULLTEXT)\s+", re.IGNORECASE)


def infer_type_family(sql_type: str) -> TypeFamily:
    base = re.sub(r"\([^)]*\)", "", (sql_type or "").strip().lower()).split()[0]
    if base in {"tinyint", "smallint", "mediumint", "int", "integer", "bigint", "serial", "bigserial"}:
        return "int"
    if base in {"decimal", "numeric", "float", "double", "real", "money"}:
        return "decimal"
    if base in {"date"}:
        return "date"
    if base in {"datetime", "timestamp", "time"}:
        return "time"
    if base in {"bool", "boolean", "bit"}:
        return "bool"
    if base == "uuid":
        return "uuid"
    if base in {"char", "varchar", "text", "tinytext", "mediumtext", "longtext", "enum", "set", "json"}:
        return "string"
    return "other"


def _parse_enum_values(sql_type: str) -> tuple[str, ...]:
    match = _ENUM_VALUES_RE.search(sql_type or "")
    if not match:
        return ()
    raw = match.group(1)
    values: list[str] = []
    for piece in re.findall(r"'((?:\\'|[^'])*)'", raw):
        values.append(piece.replace("\\'", "'"))
    return tuple(values)


def _split_column_list(raw: str) -> list[str]:
    return [part.strip().strip("`\"[]") for part in raw.split(",") if part.strip()]


def _parse_table_block(table_name: str, body: str) -> Table:
    table = Table(name=table_name)
    indexed_columns: set[str] = set()
    ordinal = 0

    for line in body.splitlines():
        stripped = line.strip().rstrip(",")
        if not stripped or stripped.startswith("--"):
            continue
        if _CONSTRAINT_LINE_RE.match(stripped):
            pk_match = _PRIMARY_KEY_RE.search(stripped)
            if pk_match:
                table.primary_key = tuple(_split_column_list(pk_match.group(1)))
            fk_match = _FOREIGN_KEY_RE.search(stripped)
            if fk_match:
                left_cols = tuple(_split_column_list(fk_match.group(1)))
                right_table = fk_match.group(2)
                right_cols = tuple(_split_column_list(fk_match.group(3)))
                if left_cols and right_cols:
                    table  # FK collected after all tables parsed
            if _KEY_INDEX_RE.match(stripped):
                cols = re.findall(r"`(\w+)`", stripped)
                indexed_columns.update(cols)
            continue

        col_match = _COLUMN_LINE_RE.match(stripped)
        if not col_match:
            continue
        ordinal += 1
        col_name = col_match.group(1)
        sql_type = col_match.group(2)
        nullable = "NOT NULL" not in stripped.upper()
        comment_match = _COMMENT_RE.search(stripped)
        comment = comment_match.group(1).replace("\\'", "'") if comment_match else ""
        table.columns[col_name] = Column(
            name=col_name,
            type_family=infer_type_family(sql_type),
            nullable=nullable,
            comment=comment,
            enum_values=_parse_enum_values(sql_type),
            is_indexed=col_name in indexed_columns,
            ordinal=ordinal,
        )

    if not table.primary_key:
        auto_increment_cols: list[str] = []
        id_not_null_cols: list[str] = []
        for line in body.splitlines():
            stripped = line.strip().rstrip(",")
            col_match = _COLUMN_LINE_RE.match(stripped)
            if not col_match:
                continue
            col_name = col_match.group(1)
            upper = stripped.upper()
            if "AUTO_INCREMENT" in upper:
                auto_increment_cols.append(col_name)
            if col_name.lower() == "id" and "NOT NULL" in upper:
                id_not_null_cols.append(col_name)
        if len(auto_increment_cols) == 1:
            table.primary_key = (auto_increment_cols[0],)
        elif len(id_not_null_cols) == 1 and not auto_increment_cols:
            table.primary_key = (id_not_null_cols[0],)

    if table.primary_key:
        for pk_col in table.primary_key:
            if pk_col in table.columns:
                existing = table.columns[pk_col]
                table.columns[pk_col] = Column(
                    name=existing.name,
                    type_family=existing.type_family,
                    nullable=existing.nullable,
                    comment=existing.comment,
                    enum_values=existing.enum_values,
                    is_pk=True,
                    is_indexed=existing.is_indexed or pk_col in indexed_columns,
                    ordinal=existing.ordinal,
                )
    return table


def load_catalog_from_ddl(path: str | Path, *, dialect: str = "mysql") -> CatalogSnapshot:
    text = Path(path).read_text(encoding="utf-8")
    tables: dict[str, Table] = {}
    fk_rows: list[tuple[str, tuple[str, ...], str, tuple[str, ...], str]] = []

    for table_name, body in _CREATE_TABLE_RE.findall(text):
        table = _parse_table_block(table_name, body)
        tables[table.name] = table
        for line in body.splitlines():
            fk_match = _FOREIGN_KEY_RE.search(line)
            if not fk_match:
                continue
            left_cols = tuple(_split_column_list(fk_match.group(1)))
            right_table = fk_match.group(2)
            right_cols = tuple(_split_column_list(fk_match.group(3)))
            if left_cols and right_cols:
                fk_rows.append((table.name, left_cols, right_table, right_cols, ""))

    declared: list[ForeignKey] = []
    seen_fk: set[tuple[str, tuple[str, ...], str, tuple[str, ...]]] = set()
    for left_table, left_cols, right_table, right_cols, name in fk_rows:
        key = (left_table, left_cols, right_table, right_cols)
        if key in seen_fk:
            continue
        seen_fk.add(key)
        declared.append(
            ForeignKey(
                left_table=left_table,
                left_columns=left_cols,
                right_table=right_table,
                right_columns=right_cols,
                constraint_name=name,
            )
        )

    return CatalogSnapshot(tables=tables, declared_foreign_keys=declared, dialect=dialect)


def iter_primary_keys(catalog: CatalogSnapshot) -> Iterable[tuple[str, tuple[str, ...], Table]]:
    for table_name, table in catalog.tables.items():
        if table.primary_key:
            yield table_name, table.primary_key, table
