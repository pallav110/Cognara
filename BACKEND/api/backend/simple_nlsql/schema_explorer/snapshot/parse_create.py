"""In-memory CREATE TABLE parser (no persisted typed snapshot until Phase 7)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name

CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:`([^`]+)`|\"([^\"]+)\"|([^\s(]+))\s*\(",
    re.IGNORECASE | re.DOTALL,
)
COLUMN_LINE_RE = re.compile(
    r"^\s*(?:`([^`]+)`|\"([^\"]+)\"|([^\s]+))\s+(.+)$",
)
PRIMARY_KEY_RE = re.compile(
    r"PRIMARY\s+KEY\s*\(([^)]+)\)",
    re.IGNORECASE,
)
FOREIGN_KEY_RE = re.compile(
    r"FOREIGN\s+KEY\s*\(([^)]+)\)\s+REFERENCES\s+(?:`([^`]+)`|\"([^\"]+)\"|([^\s(]+))\s*\(([^)]+)\)",
    re.IGNORECASE,
)
COMMENT_RE = re.compile(r"COMMENT\s+'((?:[^'\\]|\\.)*)'", re.IGNORECASE)
INDEX_LINE_RE = re.compile(
    r"(?:UNIQUE\s+)?(?:KEY|INDEX)\s+(?:`([^`]+)`|\"([^\"]+)\"|([^\s(]+))\s*\(([^)]+)\)",
    re.IGNORECASE,
)
ENUM_RE = re.compile(r"^enum\((.+)\)$", re.IGNORECASE)


@dataclass
class ParsedColumn:
    name: str
    data_type: str
    nullable: bool = True
    comment: str | None = None


@dataclass
class ParsedForeignKey:
    columns: list[str]
    referenced_table: str
    referenced_columns: list[str]


@dataclass
class ParsedCreateTable:
    table_name: str
    columns: list[ParsedColumn] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    foreign_keys: list[ParsedForeignKey] = field(default_factory=list)
    raw_ddl: str = ""


def _split_identifiers(raw: str) -> list[str]:
    parts = [part.strip() for part in raw.split(",")]
    cleaned: list[str] = []
    for part in parts:
        part = part.strip().strip("`").strip('"')
        if part:
            cleaned.append(part)
    return cleaned


def _extract_table_name(match: re.Match[str]) -> str:
    return next(group for group in match.groups() if group)


def parse_create_table(ddl: str) -> ParsedCreateTable | None:
    """Parse a CREATE TABLE block into columns, PK, and declared FKs."""
    text = ddl.strip()
    if not text:
        return None

    header_match = CREATE_TABLE_RE.search(text)
    if not header_match:
        return None

    table_name = canonical_table_name(_extract_table_name(header_match))
    body_start = header_match.end()
    body_end = text.rfind(");")
    if body_end == -1:
        body_end = len(text)
    body = text[body_start:body_end]

    columns: list[ParsedColumn] = []
    primary_key: list[str] = []
    foreign_keys: list[ParsedForeignKey] = []

    for raw_line in body.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.startswith("--"):
            continue

        pk_match = PRIMARY_KEY_RE.search(line)
        if pk_match:
            primary_key = _split_identifiers(pk_match.group(1))
            continue

        fk_match = FOREIGN_KEY_RE.search(line)
        if fk_match:
            foreign_keys.append(
                ParsedForeignKey(
                    columns=_split_identifiers(fk_match.group(1)),
                    referenced_table=next(
                        group for group in fk_match.groups()[1:4] if group
                    ),
                    referenced_columns=_split_identifiers(fk_match.group(5)),
                )
            )
            continue

        if line.upper().startswith(("KEY ", "UNIQUE ", "CONSTRAINT ", "INDEX ", "CHECK ")):
            continue

        col_match = COLUMN_LINE_RE.match(line)
        if not col_match:
            continue

        col_name = next(group for group in col_match.groups()[:3] if group)
        remainder = col_match.group(4).strip()
        comment_match = COMMENT_RE.search(remainder)
        comment = comment_match.group(1) if comment_match else None
        if comment_match:
            remainder = remainder[: comment_match.start()].strip()

        nullable = "NOT NULL" not in remainder.upper()
        columns.append(
            ParsedColumn(
                name=col_name,
                data_type=remainder,
                nullable=nullable,
                comment=comment,
            )
        )

    return ParsedCreateTable(
        table_name=table_name,
        columns=columns,
        primary_key=primary_key,
        foreign_keys=foreign_keys,
        raw_ddl=text,
    )


def extract_indexes(create_ddl: str) -> list[tuple[str, list[str]]]:
    """Return (index_name, column_names) pairs from KEY/INDEX lines in DDL."""
    indexes: list[tuple[str, list[str]]] = []
    for match in INDEX_LINE_RE.finditer(create_ddl):
        index_name = next(group for group in match.groups()[:3] if group)
        columns = _split_identifiers(match.group(4))
        if columns:
            indexes.append((index_name, columns))
    return indexes
