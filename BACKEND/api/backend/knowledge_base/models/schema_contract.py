"""
Schema Contract — shared data structures used across ALL KB Creator agents.

These TypedDicts define the canonical shape of every inter-agent object.
All agents MUST produce and consume these shapes exactly.

Key rules:
- `table` field always equals `table_name` (never `full_name`)
- Join resolution depends on exact string match of `table` + `column`
- Agent 1's transient `Table.foreign_keys` is legacy DDL output only.
- Durable schema snapshots use `SchemaSnapshot.foreign_keys` at the top level.
- `aggregation` and `null_handling` are closed enums
"""
from __future__ import annotations

from typing import List, Literal, Optional
from typing_extensions import NotRequired, TypedDict

# ---------------------------------------------------------------------------
# Enums (as Literals for runtime use)
# ---------------------------------------------------------------------------

AggregationType = Literal["SUM", "COUNT", "AVG", "NONE"]
NullHandlingType = Literal["COALESCE", "IGNORE", "STRICT"]
TableType = Literal["transactional", "dimensional", "reference", "bridge", "log_event"]

# ---------------------------------------------------------------------------
# Foreign key entry (normalized — no schema prefix on ref_table)
# ---------------------------------------------------------------------------

class ForeignKeyEntry(TypedDict):
    column: str        # local column name
    ref_table: str     # referenced table name (no schema prefix)
    ref_column: str    # referenced column name


# ---------------------------------------------------------------------------
# Raw column entry (as parsed from DDL — used inside Table.columns)
# ---------------------------------------------------------------------------

class RawColumn(TypedDict):
    name: str
    type: str
    nullable: bool
    primary_key: bool
    is_unique: NotRequired[bool]
    default: NotRequired[object]
    comment: NotRequired[Optional[str]]


# ---------------------------------------------------------------------------
# Table object — Agent 1 output
# ---------------------------------------------------------------------------

class Table(TypedDict):
    table_name: str           # bare table name, no schema prefix
    schema: str               # schema/database name, empty string if none
    full_name: str            # schema.table_name or table_name if no schema
    columns: List[RawColumn]  # raw column list from DDL
    primary_key: List[str]    # list of PK column names
    foreign_keys: List[ForeignKeyEntry]  # transient Agent 1 output; normalize before persistence
    has_timestamp: bool
    has_status_column: bool
    table_type: str           # added by Agent 1B; one of TableType values


class SchemaSnapshot(TypedDict):
    schema_snapshot_version: Literal[2]
    dialect: str
    tables: dict[str, dict]
    foreign_keys: List[dict]


# ---------------------------------------------------------------------------
# Column ID format
# ---------------------------------------------------------------------------
# column_id = f"{table}.{column}"
# Created in Agent 2A. Used everywhere downstream.
# No agent should rely on (table, column) as separate keys for identity.

def make_column_id(table: str, column: str) -> str:
    """Canonical column identifier: 'table_name.column_name'"""
    return f"{table}.{column}"


# ---------------------------------------------------------------------------
# Column object — Agent 2 output
# ---------------------------------------------------------------------------

class Column(TypedDict):
    column_id: str       # REQUIRED — f"{table}.{column}", created in Agent 2A
    table: str           # MUST equal table_name (not full_name)
    column: str
    datatype: str
    nullable: bool
    is_primary: bool
    is_foreign: bool
    is_identifier: bool
    is_metric: bool
    is_temporal: bool
    aggregation: str     # one of AggregationType values
    null_handling: str   # one of NullHandlingType values


# ---------------------------------------------------------------------------
# Table annotation — Agent 1C output
# ---------------------------------------------------------------------------

class TableAnnotation(TypedDict):
    table: str                    # MUST equal table_name
    full_name: str
    business_purpose: Optional[str]
    possible_aliases: List[str]
    domain: Optional[str]
    description: Optional[str]
    confidence: float


# ---------------------------------------------------------------------------
# Column annotation — Agent 2C output
# ---------------------------------------------------------------------------

class ColumnAnnotation(TypedDict):
    column_id: str                # REQUIRED — f"{table}.{column}"
    table: str                    # MUST equal table_name
    column: str
    semantic_label: Optional[str]
    business_meaning: Optional[str]
    possible_roles: List[str]
    is_soft_delete: Optional[bool]
    is_status_flag: Optional[bool]
    confidence: float


# ---------------------------------------------------------------------------
# Required keys for validation
# ---------------------------------------------------------------------------

_TABLE_REQUIRED_KEYS = {
    "table_name", "schema", "full_name", "columns",
    "primary_key", "foreign_keys", "has_timestamp",
    "has_status_column",
}

_COLUMN_REQUIRED_KEYS = {
    "column_id", "table", "column", "datatype", "nullable",
    "is_primary", "is_foreign", "is_identifier",
    "is_metric", "is_temporal",
}

_VALID_AGGREGATIONS = {"SUM", "COUNT", "AVG", "NONE"}
_VALID_NULL_HANDLING = {"COALESCE", "IGNORE", "STRICT"}
_VALID_TABLE_TYPES = {"transactional", "dimensional", "reference", "bridge", "log_event"}

# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------

def validate_table(table: dict) -> bool:
    """
    Check that a table dict has all required keys.
    Returns True if valid, False otherwise.
    """
    if not isinstance(table, dict):
        return False
    if not _TABLE_REQUIRED_KEYS.issubset(table.keys()):
        return False
    if "table_type" in table and table["table_type"] not in _VALID_TABLE_TYPES:
        return False
    return True


def validate_column(column: dict) -> bool:
    """
    Check that a column dict has all required keys and valid enum values.
    Returns True if valid, False otherwise.
    """
    if not isinstance(column, dict):
        return False
    if not _COLUMN_REQUIRED_KEYS.issubset(column.keys()):
        return False
    if "aggregation" in column and column["aggregation"] not in _VALID_AGGREGATIONS:
        return False
    if "null_handling" in column and column["null_handling"] not in _VALID_NULL_HANDLING:
        return False
    return True


def validate_foreign_key(fk: dict) -> bool:
    """Check that a FK entry has all required normalized fields."""
    return isinstance(fk, dict) and {"column", "ref_table", "ref_column"}.issubset(fk.keys())
