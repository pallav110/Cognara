import re
from typing import Any, Optional


# ---------------------------------------------------------------------------
# LangChain DB Registry (for schema cache fallback)
# ---------------------------------------------------------------------------
_db_registry: dict[int, Any] = {}
# Shared across connection_ids that point at the same physical datasource.
_datasource_sql_db_cache: dict[tuple, Any] = {}


def sql_database_cache_key(
    datasource_key: str,
    *,
    schema: Optional[str],
    include_tables: Optional[list],
    lazy_table_reflection: bool,
) -> tuple:
    tables_key = tuple(sorted(str(name) for name in include_tables)) if include_tables else ()
    return (
        datasource_key,
        schema or "",
        tables_key,
        bool(lazy_table_reflection),
    )


def get_cached_sql_database(cache_key: tuple) -> Optional[Any]:
    return _datasource_sql_db_cache.get(cache_key)


def cache_sql_database(cache_key: tuple, langchain_db: Any) -> None:
    _datasource_sql_db_cache[cache_key] = langchain_db


def register_langchain_db(connection_id: int, langchain_db: Any) -> None:
    """Register a langchain_db instance for a connection (called by router)."""
    _db_registry[connection_id] = langchain_db


def get_langchain_db(connection_id: int) -> Optional[Any]:
    """Retrieve the langchain_db instance for a connection (used by executor step-functions)."""
    return _db_registry.get(connection_id)


def invalidate_langchain_db_cache(
    *,
    connection_id: Optional[int] = None,
    datasource_key: Optional[str] = None,
) -> None:
    """Drop cached SQLDatabase wrappers when schema/pool state is stale."""
    if connection_id is not None:
        _db_registry.pop(connection_id, None)

    resolved_datasource_key = datasource_key
    if resolved_datasource_key is None and connection_id is not None:
        try:
            from core.connection_pool import connection_pool

            resolved_datasource_key = connection_pool.connection_keys.get(connection_id)
        except Exception:
            resolved_datasource_key = None

    if not resolved_datasource_key:
        return

    stale_keys = [
        key for key in _datasource_sql_db_cache
        if key and key[0] == resolved_datasource_key
    ]
    for key in stale_keys:
        _datasource_sql_db_cache.pop(key, None)


# ---------------------------------------------------------------------------
# DDL Parser Helper (used by executor's _run_kb_retrieval)
# ---------------------------------------------------------------------------
def parse_column_map_from_ddl(schema_ddl: str) -> dict[str, list[str]]:
    """Parse column names from DDL text. Handles two formats:
    1. 'Table: table_name\nColumns:\n- col_name type ...'
    2. 'CREATE TABLE table_name (col_name type, ...)'
    """
    column_map: dict[str, list[str]] = {}
    current_table: str | None = None
    in_comment = False

    for line in schema_ddl.splitlines():
        line = line.strip()

        # Skip /* ... */ comment blocks (contain sample row data that would pollute column map)
        if "/*" in line:
            in_comment = True
        if "*/" in line:
            in_comment = False
            continue
        if in_comment:
            continue
        
        # Format 1: "Table: table_name"
        if line.startswith("Table:"):
            current_table = line.replace("Table:", "").strip()
            column_map[current_table] = []
            continue
        
        # Format 1: "Columns:" header (skip)
        if line.lower() == "columns:":
            continue
        
        # Format 1: "- col_name type ..."
        if current_table and line.startswith("-"):
            col_def = line[1:].strip()
            col_match = re.match(r'^`?(\w+)`?\s+', col_def)
            if col_match:
                col_name = col_match.group(1)
                if col_name.lower() not in ("primary", "foreign", "unique", "check", "constraint"):
                    column_map[current_table].append(col_name)
            continue
        
        # Format 2: "CREATE TABLE table_name"
        tbl_match = re.match(r"CREATE\s+TABLE\s+[`\"]?(\w+)[`\"]?", line, re.IGNORECASE)
        if tbl_match:
            current_table = tbl_match.group(1)
            column_map[current_table] = []
            continue
        
        # Format 2: Column definition inside CREATE TABLE
        if current_table and line and not line.startswith("CREATE") and not line.startswith(")"):
            col_match = re.match(r'^`?(\w+)`?\s+(?:\w+(?:\([^)]*\))?)', line, re.IGNORECASE)
            if col_match:
                col_name = col_match.group(1)
                if col_name.lower() not in ("primary", "foreign", "unique", "check", "constraint", "references"):
                    column_map[current_table].append(col_name)
    
    return column_map


async def fetch_live_schema_for_tables(
    connection_id: Any,
    tables: list[str],
    langchain_db: Any,
    user_id: Any = None,
) -> tuple[str, dict[str, list[str]]]:
    """Fetch DDL + per-table column names from the live DB when Qdrant KB is empty."""
    from services.schema_cache import get_cached_table_schema

    if not tables or langchain_db is None:
        return "", {}
    conn_id_int = int(connection_id) if str(connection_id).isdigit() else 0
    if not conn_id_int:
        return "", {}
    uid = int(user_id) if user_id is not None and str(user_id).isdigit() else None
    ddl = await get_cached_table_schema(conn_id_int, tables, langchain_db, uid)
    column_map = parse_column_map_from_ddl(ddl or "")
    return ddl or "", {t: column_map[t] for t in tables if column_map.get(t)}
