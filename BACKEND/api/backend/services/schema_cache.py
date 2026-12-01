"""
Redis caching layer for database table names and schema.

Eliminates repeated DB introspection calls (get_usable_table_names,
get_table_info) during text-to-SQL generation, reducing latency by
serving cached results for 1 week.
"""
import asyncio
import hashlib
import json
from collections import defaultdict
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text

from services.cache import redis_manager
from config.settings import (
    CACHE_PREFIX_TABLE_NAMES,
    CACHE_PREFIX_TABLE_SCHEMA,
    CACHE_TTL_TABLE_NAMES,
    CACHE_TTL_TABLE_SCHEMA,
)

_WARMING_KEY_PREFIX = "schema_warming"
_WARMING_TTL = 1800  # 30 minutes

_FP_KEY_PREFIX = "schema_fp"        # stores last-known fingerprint (no TTL)
_FP_TS_KEY_PREFIX = "schema_fp_ts"  # throttle key — presence means "checked recently"
_FP_CHECK_INTERVAL = 1            # seconds between fingerprint DB queries (5 min)


def _table_names_cache_key(connection_id: int, user_id: Optional[int] = None) -> str:
    if user_id is None:
        return f"{CACHE_PREFIX_TABLE_NAMES}{connection_id}"
    return f"{CACHE_PREFIX_TABLE_NAMES}{user_id}:{connection_id}"


def _schema_cache_key(
    connection_id: int,
    table_names: List[str],
    user_id: Optional[int] = None,
) -> str:
    """Deterministic cache key for a specific set of tables."""
    sorted_names = sorted(table_names)
    names_hash = hashlib.md5(",".join(sorted_names).encode()).hexdigest()[:12]
    if user_id is None:
        return f"{CACHE_PREFIX_TABLE_SCHEMA}{connection_id}:{names_hash}"
    return f"{CACHE_PREFIX_TABLE_SCHEMA}{user_id}:{connection_id}:{names_hash}"


def _load_table_names_from_db(langchain_db) -> List[str]:
    if langchain_db is None:
        raise RuntimeError("Live DB table-name lookup is unavailable because no LangChain DB adapter was provided.")
    tables = list(langchain_db.get_usable_table_names())
    if not tables:
        try:
            from sqlalchemy import inspect
            engine = getattr(langchain_db, "_engine", None) or getattr(langchain_db, "engine", None)
            if engine:
                inspector = inspect(engine)
                schema = getattr(langchain_db, "_schema", None) or getattr(langchain_db, "schema", None)
                all_schemas = inspector.get_schema_names()
                db_name = getattr(engine.url, "database", None)
                
                raw_tables = inspector.get_table_names(schema=schema)
                raw_views = inspector.get_view_names(schema=schema)
                
                msg = (
                    f"No tables returned by Langchain SQLDatabase. "
                    f"Database: '{db_name}', schema: '{schema or 'default'}'. "
                    f"SQLAlchemy found {len(raw_tables)} tables and {len(raw_views)} views in this schema. "
                    f"Available schemas in DB: {all_schemas}."
                )
                raise RuntimeError(msg)
        except Exception as e:
            if "No tables returned" in str(e):
                raise
            raise RuntimeError(f"No tables found in database. Introspection failed: {e}")
    return tables


def _looks_like_view_schema_permission_error(error: Exception) -> bool:
    message = str(error or "").lower()
    return any(
        token in message
        for token in (
            "show view command denied",
            "show create table",
            "show create view",
            "access denied",
        )
    )


def _build_schema_fragment_from_information_schema(langchain_db, table_name: str) -> Optional[str]:
    engine = getattr(langchain_db, "_engine", None) or getattr(langchain_db, "engine", None)
    if engine is None:
        return None

    dialect = str(getattr(getattr(engine, "dialect", None), "name", "") or "").lower()
    schema_name = getattr(langchain_db, "_schema", None) or getattr(langchain_db, "schema", None)

    if dialect == "mysql":
        database_name = schema_name or getattr(getattr(engine, "url", None), "database", None)
        if not database_name:
            return None
        query = text(
            """
            SELECT
                cols.COLUMN_NAME AS column_name,
                cols.DATA_TYPE AS data_type,
                cols.IS_NULLABLE AS is_nullable,
                cols.COLUMN_DEFAULT AS column_default,
                NULLIF(cols.COLUMN_COMMENT, '') AS column_comment,
                COALESCE(NULLIF(tbl.TABLE_TYPE, ''), 'BASE TABLE') AS object_type
            FROM information_schema.COLUMNS cols
            LEFT JOIN information_schema.TABLES tbl
                ON tbl.TABLE_SCHEMA = cols.TABLE_SCHEMA
                AND tbl.TABLE_NAME = cols.TABLE_NAME
            WHERE cols.TABLE_SCHEMA = :database_name
              AND cols.TABLE_NAME = :table_name
            ORDER BY cols.ORDINAL_POSITION
            """
        )
        params = {"database_name": database_name, "table_name": table_name}
    elif dialect == "postgresql":
        resolved_schema = schema_name or "public"
        query = text(
            """
            SELECT
                cols.column_name AS column_name,
                cols.data_type AS data_type,
                cols.is_nullable AS is_nullable,
                cols.column_default AS column_default,
                NULL::text AS column_comment,
                COALESCE(tbl.table_type, 'BASE TABLE') AS object_type
            FROM information_schema.columns cols
            LEFT JOIN information_schema.tables tbl
                ON tbl.table_schema = cols.table_schema
                AND tbl.table_name = cols.table_name
            WHERE cols.table_schema = :schema_name
              AND cols.table_name = :table_name
            ORDER BY cols.ordinal_position
            """
        )
        params = {"schema_name": resolved_schema, "table_name": table_name}
    else:
        return None

    with engine.connect() as pool_conn:
        rows = pool_conn.execute(query, params).mappings().all()

    if not rows:
        return None

    object_type = str(rows[0].get("object_type") or "BASE TABLE")
    lines = [f"Table: {table_name}", f"Type: {object_type}", "Columns:"]
    for row in rows:
        nullable = "NULL" if str(row.get("is_nullable") or "").upper() == "YES" else "NOT NULL"
        default = row.get("column_default")
        default_text = f" DEFAULT {default}" if default is not None else ""
        comment = row.get("column_comment")
        comment_text = f" -- {comment}" if comment else ""
        lines.append(
            f"- {row.get('column_name')} {row.get('data_type')} {nullable}{default_text}{comment_text}"
        )
    return "\n".join(lines)


def _safe_schema_fragment_from_live_metadata(langchain_db, table_name: str, error: Exception) -> Optional[str]:
    if not _looks_like_view_schema_permission_error(error):
        return None
    try:
        return _build_schema_fragment_from_information_schema(langchain_db, table_name)
    except Exception:
        return None


def _load_all_schemas_bulk(
    engine,
    db_type: str,
    schema_name: Optional[str] = None,
) -> Dict[str, str]:
    """
    Single bulk query to information_schema to fetch schema for ALL tables at once.

    This replaces the equivalent of 'mysqldump --no-data' / 'pg_dump --schema-only'
    without requiring external binaries. One SQL round-trip instead of N per-table calls.

    Returns dict of {table_name: schema_str} in Table:/Columns: format (compatible
    with info_format_to_ddl used by the KB pipeline).
    """
    dialect = db_type.lower()

    if dialect == "mysql":
        database_name = schema_name or getattr(getattr(engine, "url", None), "database", None)
        if not database_name:
            return {}
        query = text(
            """
            SELECT
                cols.TABLE_NAME AS table_name,
                cols.COLUMN_NAME AS column_name,
                cols.DATA_TYPE AS data_type,
                cols.IS_NULLABLE AS is_nullable,
                cols.COLUMN_DEFAULT AS column_default,
                NULLIF(cols.COLUMN_COMMENT, '') AS column_comment,
                COALESCE(NULLIF(tbl.TABLE_TYPE, ''), 'BASE TABLE') AS object_type
            FROM information_schema.COLUMNS cols
            LEFT JOIN information_schema.TABLES tbl
                ON tbl.TABLE_SCHEMA = cols.TABLE_SCHEMA
                AND tbl.TABLE_NAME = cols.TABLE_NAME
            WHERE cols.TABLE_SCHEMA = :schema
            ORDER BY cols.TABLE_NAME, cols.ORDINAL_POSITION
            """
        )
        params = {"schema": database_name}
    elif dialect == "postgresql":
        resolved_schema = schema_name or "public"
        query = text(
            """
            SELECT
                cols.table_name AS table_name,
                cols.column_name AS column_name,
                cols.data_type AS data_type,
                cols.is_nullable AS is_nullable,
                cols.column_default AS column_default,
                NULL::text AS column_comment,
                COALESCE(tbl.table_type, 'BASE TABLE') AS object_type
            FROM information_schema.columns cols
            LEFT JOIN information_schema.tables tbl
                ON tbl.table_schema = cols.table_schema
                AND tbl.table_name = cols.table_name
            WHERE cols.table_schema = :schema
            ORDER BY cols.table_name, cols.ordinal_position
            """
        )
        params = {"schema": resolved_schema}
    else:
        return {}

    try:
        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings().all()
    except Exception as exc:
        print(f"⚠️  Bulk information_schema query failed: {exc}")
        return {}

    table_rows: Dict[str, list] = defaultdict(list)
    table_types: Dict[str, str] = {}
    for row in rows:
        tn = str(row["table_name"])
        table_rows[tn].append(row)
        if tn not in table_types:
            table_types[tn] = str(row.get("object_type") or "BASE TABLE")

    result: Dict[str, str] = {}
    for table_name, cols in table_rows.items():
        lines = [f"Table: {table_name}", f"Type: {table_types[table_name]}", "Columns:"]
        for row in cols:
            nullable = "NULL" if str(row.get("is_nullable") or "").upper() == "YES" else "NOT NULL"
            default = row.get("column_default")
            default_text = f" DEFAULT {default}" if default is not None else ""
            comment = row.get("column_comment")
            comment_text = f" -- {comment}" if comment else ""
            lines.append(
                f"- {row['column_name']} {row['data_type']} {nullable}{default_text}{comment_text}"
            )
        result[table_name] = "\n".join(lines)

    return result


def _load_table_schema_fragments_from_db(
    langchain_db,
    table_names: Sequence[str],
) -> Tuple[str, List[Tuple[str, str]], List[Tuple[str, str]]]:
    if langchain_db is None:
        raise RuntimeError("Live DB schema lookup is unavailable because no LangChain DB adapter was provided.")

    fragments: List[Tuple[str, str]] = []
    failures: List[Tuple[str, str]] = []

    for raw_table_name in table_names:
        table_name = str(raw_table_name or "").strip()
        if not table_name:
            continue
        try:
            schema_str = langchain_db.get_table_info(table_names=[table_name])
        except Exception as exc:
            fallback_schema = _safe_schema_fragment_from_live_metadata(langchain_db, table_name, exc)
            if fallback_schema:
                fragments.append((table_name, fallback_schema))
                continue
            failures.append((table_name, str(exc)))
            continue
        if schema_str:
            fragments.append((table_name, schema_str))

    if not fragments and failures:
        failure_summary = "; ".join(f"{table}: {error}" for table, error in failures[:3])
        raise RuntimeError(f"Failed to load schema from DB for requested tables. {failure_summary}")

    combined_schema = "\n\n".join(schema_str for _, schema_str in fragments)
    if failures:
        unavailable_tables = ", ".join(table_name for table_name, _ in failures)
        combined_schema = (
            f"{combined_schema}\n\nUnavailable tables during schema lookup: {unavailable_tables}"
            if combined_schema else
            f"Unavailable tables during schema lookup: {unavailable_tables}"
        )

    return combined_schema, fragments, failures


# -------------------------------------------------------------------------
# Table Names
# -------------------------------------------------------------------------
async def get_cached_table_names(
    connection_id: int,
    langchain_db,
    user_id: Optional[int] = None,
) -> List[str]:
    """
    Return the list of usable table names for a connection.
    Serves from Redis when available; otherwise queries the DB and caches.
    """
    cache_key = _table_names_cache_key(connection_id, user_id)

    # 1. Try Redis
    if redis_manager.redis_client:
        try:
            raw = await asyncio.wait_for(redis_manager.redis_client.get(cache_key), timeout=5.0)
            if raw:
                table_names = json.loads(raw)
                print(f"✅ Table names cache HIT for connection {connection_id} ({len(table_names)} tables)")
                return table_names
            else:
                print(f"❌ Table names cache MISS for connection {connection_id}")
        except asyncio.TimeoutError:
            print(f"⚠️  Redis GET timeout (table names) for connection {connection_id} — falling back to DB")
        except asyncio.CancelledError:
            print(f"⚠️  Redis GET cancelled (table names) for connection {connection_id}")
            raise
        except Exception as e:
            print(f"⚠️  Redis GET error (table names): {e}")

    # 2. Fallback to DB introspection
    print(f"↻ Loading table names from DB for connection {connection_id} due to cache miss")
    table_names = await asyncio.to_thread(_load_table_names_from_db, langchain_db)

    # 3. Store in Redis
    if redis_manager.redis_client:
        try:
            await redis_manager.redis_client.setex(
                cache_key,
                CACHE_TTL_TABLE_NAMES,
                json.dumps(table_names),
            )
            print(f"   ✅ Cached {len(table_names)} table names for connection {connection_id} (TTL={CACHE_TTL_TABLE_NAMES}s)")
        except Exception as e:
            print(f"⚠️  Redis SET error (table names): {e}")

    return table_names


def _parse_columns_from_schema(schema_text: str) -> List[str]:
    """Extract column names from cached schema text (CREATE TABLE or info-schema format)."""
    import re
    columns: List[str] = []
    in_create = False
    _DDL_SKIP = {'PRIMARY', 'UNIQUE', 'KEY', 'INDEX', 'CONSTRAINT', 'FOREIGN', 'CHECK', 'FULLTEXT'}
    for line in schema_text.splitlines():
        stripped = line.strip()
        if 'CREATE TABLE' in stripped.upper():
            in_create = True
            continue
        if in_create:
            if stripped.startswith(')'):
                in_create = False
                continue
            m = re.match(r'^`?(\w+)`?\s+\w', stripped)
            if m and m.group(1).upper() not in _DDL_SKIP:
                columns.append(m.group(1))
        elif stripped.startswith('- '):
            m = re.match(r'^-\s+(\w+)\s', stripped)
            if m:
                columns.append(m.group(1))
    return columns


async def get_cached_columns_for_connection(
    connection_id: int,
    table_names: List[str],
    user_id: Optional[int] = None,
) -> List[dict]:
    """Return [{table, column}] from Redis schema cache without hitting the DB.

    Tries user-scoped key first, falls back to global connection key.
    Returns empty list when Redis unavailable or schemas not yet cached.
    """
    if not redis_manager.redis_client or not table_names:
        return []

    async def _fetch_one(table: str) -> Tuple[str, Optional[str]]:
        try:
            keys = []
            if user_id is not None:
                keys.append(_schema_cache_key(connection_id, [table], user_id))
            keys.append(_schema_cache_key(connection_id, [table]))
            for key in keys:
                raw = await asyncio.wait_for(redis_manager.redis_client.get(key), timeout=2.0)
                if raw:
                    return table, raw.decode('utf-8') if isinstance(raw, bytes) else str(raw)
        except Exception:
            pass
        return table, None

    fetched = await asyncio.gather(*[_fetch_one(t) for t in table_names])
    columns: List[dict] = []
    for table, schema_text in fetched:
        if not schema_text:
            continue
        for col in _parse_columns_from_schema(schema_text):
            columns.append({'table': table, 'column': col})
    return columns


# -------------------------------------------------------------------------
# Table Schema
# -------------------------------------------------------------------------
async def get_cached_table_schema(
    connection_id: int,
    table_names: List[str],
    langchain_db,
    user_id: Optional[int] = None,
) -> str:
    """
    Return the DDL / schema info for the given tables.

    Lookup order:
    1. Combined key (exact match for the requested table set)
    2. Individual per-table keys stitched together (concurrent Redis fetch)
    3. Wait if warm-up is in progress (avoid double DB hit)
    4. DB fallback — parallel per-table fetches with semaphore
    """
    combined_key = _schema_cache_key(connection_id, table_names, user_id)

    # Defined here so it's available inside the warming-wait loop even if Step 1/2 raised
    async def _fetch_individual_key(table: str) -> Optional[str]:
        key = _schema_cache_key(connection_id, [table], user_id)
        try:
            r = await asyncio.wait_for(redis_manager.redis_client.get(key), timeout=2.0)
            return r.decode("utf-8") if isinstance(r, bytes) else (str(r) if r else None)
        except Exception:
            return None

    if redis_manager.redis_client:
        try:
            # --- Step 1: Try the combined key ---
            raw = await asyncio.wait_for(redis_manager.redis_client.get(combined_key), timeout=5.0)
            if raw:
                schema_str = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                print(
                    f"✅ Table schema cache HIT (combined) for connection {connection_id}, "
                    f"tables={table_names}"
                )
                return schema_str

            # --- Step 2: Concurrent fetch of individual per-table keys ---
            fetched_parts = await asyncio.gather(*[_fetch_individual_key(t) for t in table_names])

            if all(p is not None for p in fetched_parts):
                schema_str = "\n\n".join(fetched_parts)  # type: ignore[arg-type]
                print(
                    f"✅ Table schema cache HIT (assembled from {len(table_names)} individual entries) "
                    f"for connection {connection_id}"
                )
                try:
                    await asyncio.wait_for(
                        redis_manager.redis_client.setex(combined_key, CACHE_TTL_TABLE_SCHEMA, schema_str),
                        timeout=5.0,
                    )
                except Exception:
                    pass
                return schema_str

            print(f"❌ Table schema cache MISS for connection {connection_id}, tables={table_names}")

        except asyncio.TimeoutError:
            print(f"⚠️  Redis GET timeout (table schema) for connection {connection_id} — falling back to DB")
        except asyncio.CancelledError:
            print(f"⚠️  Redis GET cancelled (table schema) for connection {connection_id}")
            raise
        except Exception as e:
            print(f"⚠️  Redis GET error (table schema): {e}")

        # --- Step 3: If warm-up is running, wait for it instead of double-hitting the DB ---
        warming_key = f"{_WARMING_KEY_PREFIX}:{connection_id}"
        try:
            is_warming = bool(
                await asyncio.wait_for(redis_manager.redis_client.exists(warming_key), timeout=2.0)
            )
            if is_warming:
                print(
                    f"⏳ Schema warm-up in progress for connection {connection_id} — "
                    f"waiting instead of hitting DB"
                )
                for _ in range(120):  # max 20 minutes
                    await asyncio.sleep(10)

                    # Re-check combined key
                    try:
                        raw = await asyncio.wait_for(
                            redis_manager.redis_client.get(combined_key), timeout=5.0
                        )
                        if raw:
                            return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                    except Exception:
                        pass

                    # Re-check individual keys concurrently
                    try:
                        parts = await asyncio.gather(*[_fetch_individual_key(t) for t in table_names])
                        if all(p is not None for p in parts):
                            return "\n\n".join(parts)  # type: ignore[arg-type]
                    except Exception:
                        pass

                    # Check if warm-up finished
                    try:
                        still_warming = bool(
                            await asyncio.wait_for(
                                redis_manager.redis_client.exists(warming_key), timeout=2.0
                            )
                        )
                        if not still_warming:
                            break
                    except Exception:
                        break

                print(f"⚠️  Warm-up wait ended for connection {connection_id} — falling through to DB")
        except Exception:
            pass

    # --- Step 4: DB fallback — parallel per-table fetches ---
    print(
        f"↻ Loading schema from DB for connection {connection_id} "
        f"due to cache miss, tables={table_names}"
    )

    _sem = asyncio.Semaphore(20)

    async def _fetch_table_from_db(table_name: str) -> Tuple[str, Optional[str], Optional[str]]:
        async with _sem:
            try:
                result = await asyncio.to_thread(
                    langchain_db.get_table_info, table_names=[table_name]
                )
                return (table_name, result, None)
            except Exception as exc:
                fallback = await asyncio.to_thread(
                    _safe_schema_fragment_from_live_metadata, langchain_db, table_name, exc
                )
                if fallback:
                    return (table_name, fallback, None)
                return (table_name, None, str(exc))

    db_results = await asyncio.gather(*[_fetch_table_from_db(t) for t in table_names])
    schema_fragments: List[Tuple[str, str]] = [(t, s) for t, s, e in db_results if s]
    failures: List[Tuple[str, str]] = [(t, e) for t, s, e in db_results if e]  # type: ignore[misc]

    if not schema_fragments and failures:
        failure_summary = "; ".join(f"{t}: {e}" for t, e in failures[:3])
        raise RuntimeError(f"Failed to load schema from DB for requested tables. {failure_summary}")

    schema_str = "\n\n".join(s for _, s in schema_fragments)
    if failures:
        unavailable = ", ".join(t for t, _ in failures)
        schema_str = (
            f"{schema_str}\n\nUnavailable tables during schema lookup: {unavailable}"
            if schema_str else
            f"Unavailable tables during schema lookup: {unavailable}"
        )

    # Cache combined + individual table keys
    if redis_manager.redis_client:
        try:
            await redis_manager.redis_client.setex(combined_key, CACHE_TTL_TABLE_SCHEMA, schema_str)
            print(
                f"   ✅ Cached schema for connection {connection_id} "
                f"tables={table_names} (TTL={CACHE_TTL_TABLE_SCHEMA}s)"
            )
        except Exception as e:
            print(f"⚠️  Redis SET error (table schema): {e}")

        for table_name, individual_schema in schema_fragments:
            try:
                await redis_manager.redis_client.setex(
                    _schema_cache_key(connection_id, [table_name], user_id),
                    CACHE_TTL_TABLE_SCHEMA,
                    individual_schema,
                )
            except Exception as e:
                print(f"⚠️  Redis SET error (individual table schema {table_name}): {e}")

    if failures:
        print(
            f"⚠️  Partial schema fallback for connection {connection_id}; "
            f"failed_tables={[t for t, _ in failures]}"
        )

    return schema_str


# -------------------------------------------------------------------------
# Cache Invalidation
# -------------------------------------------------------------------------
async def invalidate_table_names_cache(connection_id: int, user_id: Optional[int] = None) -> None:
    """Delete the cached table-names list for a connection."""
    if not redis_manager.redis_client:
        return
    try:
        if user_id is not None:
            deleted = await redis_manager.redis_client.delete(
                _table_names_cache_key(connection_id, user_id)
            )
            if deleted:
                print(
                    f"   ✅ Deleted table names cache for connection {connection_id} user_id={user_id}"
                )
            return

        keys_to_delete = []
        async for key in redis_manager.redis_client.scan_iter(
            match=f"{CACHE_PREFIX_TABLE_NAMES}*:{connection_id}"
        ):
            keys_to_delete.append(key)
        keys_to_delete.append(_table_names_cache_key(connection_id))
        if keys_to_delete:
            deleted = await redis_manager.redis_client.delete(*keys_to_delete)
            if deleted:
                print(f"   ✅ Deleted table names cache entries for connection {connection_id}")
    except Exception as e:
        print(f"⚠️  Redis DELETE error (table names): {e}")


async def invalidate_table_schema_cache(connection_id: int, user_id: Optional[int] = None) -> None:
    """Delete all cached table-schema entries for a connection."""
    if not redis_manager.redis_client:
        return
    try:
        keys_to_delete = []
        if user_id is not None:
            pattern = f"{CACHE_PREFIX_TABLE_SCHEMA}{user_id}:{connection_id}:*"
            async for key in redis_manager.redis_client.scan_iter(match=pattern):
                keys_to_delete.append(key)
        else:
            patterns = [
                f"{CACHE_PREFIX_TABLE_SCHEMA}{connection_id}:*",
                f"{CACHE_PREFIX_TABLE_SCHEMA}*:{connection_id}:*",
            ]
            for pattern in patterns:
                async for key in redis_manager.redis_client.scan_iter(match=pattern):
                    keys_to_delete.append(key)
        if keys_to_delete:
            deleted = await redis_manager.redis_client.delete(*keys_to_delete)
            print(f"   ✅ Deleted {deleted} table schema cache entries for connection {connection_id}")
    except Exception as e:
        print(f"⚠️  Redis DELETE error (table schema pattern): {e}")


# -------------------------------------------------------------------------
# Schema Freshness / Change Detection
# -------------------------------------------------------------------------

def _compute_schema_fingerprint(
    engine,
    db_type: str,
    schema_name: Optional[str] = None,
) -> Optional[str]:
    """
    Lightweight fingerprint of the DB schema: one query against information_schema
    returns per-column (table_name, column_name, data_type) rows.

    Detects: new/dropped tables, added/dropped columns, column renames, type changes.

    Returns MD5 hex string, or None on failure.
    """
    dialect = db_type.lower()

    if dialect == "mysql":
        database_name = schema_name or getattr(getattr(engine, "url", None), "database", None)
        if not database_name:
            return None
        query = text(
            """
            SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = :schema
            ORDER BY TABLE_NAME, ORDINAL_POSITION
            """
        )
        params = {"schema": database_name}
    elif dialect == "postgresql":
        resolved_schema = schema_name or "public"
        query = text(
            """
            SELECT table_name AS "TABLE_NAME", column_name AS "COLUMN_NAME", data_type AS "DATA_TYPE"
            FROM information_schema.columns
            WHERE table_schema = :schema
            ORDER BY table_name, ordinal_position
            """
        )
        params = {"schema": resolved_schema}
    else:
        return None

    try:
        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings().all()
    except Exception as exc:
        print(f"⚠️  Schema fingerprint query failed: {exc}")
        return None

    fp_parts = ",".join(f"{row['TABLE_NAME']}.{row['COLUMN_NAME']}:{row['DATA_TYPE']}" for row in rows)
    return hashlib.md5(fp_parts.encode()).hexdigest()


async def ensure_schema_fresh(
    connection_id: int,
    db_engine,
    db_type: str,
    schema_name: Optional[str] = None,
    user_id: Optional[int] = None,
) -> bool:
    """
    Detect whether the user's DB schema has changed since the last pipeline run
    and, if so, invalidate the Redis cache and trigger a background re-warm.

    Throttled: the DB is only queried when the ``schema_fp_ts:{connection_id}``
    key is absent (i.e., more than _FP_CHECK_INTERVAL seconds have passed).

    Returns True if the schema was stale and the cache was invalidated,
    False if fresh or if the check could not be performed.
    """
    if not redis_manager.redis_client:
        return False

    fp_ts_key = f"{_FP_TS_KEY_PREFIX}:{connection_id}"
    fp_key = f"{_FP_KEY_PREFIX}:{connection_id}"

    # Skip if we checked recently
    try:
        recently_checked = bool(
            await asyncio.wait_for(redis_manager.redis_client.exists(fp_ts_key), timeout=2.0)
        )
        if recently_checked:
            print(f"✅ Schema freshness skipped (checked <{_FP_CHECK_INTERVAL}s ago) for connection {connection_id}")
            return False
    except Exception:
        pass

    # Compute current fingerprint from DB
    print(f"🔍 Checking schema freshness for connection {connection_id}...")
    current_fp = await asyncio.to_thread(_compute_schema_fingerprint, db_engine, db_type, schema_name)

    if current_fp is None:
        print(f"⚠️  Schema fingerprint unavailable for connection {connection_id} — skipping check")
        return False

    # Stamp the throttle key so we skip the DB for the next _FP_CHECK_INTERVAL seconds
    try:
        await asyncio.wait_for(
            redis_manager.redis_client.setex(fp_ts_key, _FP_CHECK_INTERVAL, "1"),
            timeout=2.0,
        )
    except Exception:
        pass

    # Compare to stored fingerprint
    stored_fp: Optional[str] = None
    try:
        raw = await asyncio.wait_for(redis_manager.redis_client.get(fp_key), timeout=2.0)
        stored_fp = raw.decode("utf-8") if isinstance(raw, bytes) else (str(raw) if raw else None)
    except Exception:
        pass

    if stored_fp == current_fp:
        print(f"✅ Schema unchanged for connection {connection_id} (fp={current_fp[:8]}...)")
        return False

    # Persist new fingerprint
    try:
        await asyncio.wait_for(
            redis_manager.redis_client.set(fp_key, current_fp),
            timeout=2.0,
        )
    except Exception as exc:
        print(f"⚠️  Failed to store schema fingerprint for connection {connection_id}: {exc}")

    if stored_fp is None:
        # First time we've seen this connection — store fingerprint but don't invalidate
        print(f"📝 Stored initial schema fingerprint for connection {connection_id} (fp={current_fp[:8]}...)")
        return False

    # Schema has changed since last run — invalidate and re-warm
    print(
        f"⚠️  Schema change detected for connection {connection_id} "
        f"(was={stored_fp[:8]}... now={current_fp[:8]}...) — invalidating cache"
    )
    await invalidate_table_names_cache(connection_id, user_id)
    await invalidate_table_schema_cache(connection_id, user_id)

    # Set the warming lock before spawning the background task so that
    # get_cached_table_schema will wait rather than fall through to a direct DB call.
    warming_key = f"{_WARMING_KEY_PREFIX}:{connection_id}"
    try:
        await asyncio.wait_for(
            redis_manager.redis_client.setex(warming_key, _WARMING_TTL, "1"),
            timeout=2.0,
        )
    except Exception:
        pass

    try:
        asyncio.create_task(
            warm_schema_cache(connection_id, db_engine, db_type, schema_name, user_id)
        )
        print(f"🔥 Triggered background schema re-warm for connection {connection_id}")
    except Exception as exc:
        print(f"⚠️  Failed to spawn schema re-warm task for connection {connection_id}: {exc}")
        # Remove warming lock we just set so get_cached_table_schema doesn't wait forever
        try:
            await redis_manager.redis_client.delete(warming_key)
        except Exception:
            pass

    return True


# -------------------------------------------------------------------------
# Eager Cache Warm-Up
# -------------------------------------------------------------------------
async def warm_schema_cache(
    connection_id: int,
    db_engine,
    db_type: str,
    schema_name: str = None,
    user_id: Optional[int] = None,
) -> None:
    """
    Pre-populate Redis with all table names AND per-table schema for a connection.

    Called as a background task immediately after a DB connection is established.
    Sets a Redis warming lock so that concurrent callers wait rather than
    issuing duplicate DB queries.

    Fast path: single bulk information_schema query (one round-trip for all tables).
    Slow-path fallback: parallel per-table fetches with a 20-slot semaphore.
    """
    if str(db_type or "").lower() == "mongodb":
        return

    if not redis_manager.redis_client:
        print(f"⚠️  Redis not available — skipping schema warm-up for connection {connection_id}")
        return

    warming_key = f"{_WARMING_KEY_PREFIX}:{connection_id}"
    await redis_manager.redis_client.setex(warming_key, _WARMING_TTL, "1")
    print(f"🔥 Starting schema cache warm-up for connection {connection_id}...")

    try:
        from langchain_community.utilities import SQLDatabase

        # Phase 1 (sync thread): build SQLDatabase + get usable table names
        def _create_db_and_get_tables():
            kwargs = {"view_support": True, "sample_rows_in_table_info": 0}
            is_pg = db_type.lower() == "postgresql"
            is_mysql = db_type.lower() == "mysql"
            schema = schema_name if (is_pg or is_mysql) and schema_name else ("public" if is_pg else None)

            if schema:
                ldb = SQLDatabase(engine=db_engine, schema=schema, **kwargs)
            else:
                ldb = SQLDatabase(engine=db_engine, **kwargs)
            return ldb, list(ldb.get_usable_table_names())

        langchain_db, all_tables = await asyncio.to_thread(_create_db_and_get_tables)
        print(f"   Found {len(all_tables)} tables for connection {connection_id}")

        # Phase 2a: bulk information_schema query — one round-trip for all tables
        bulk_schemas = await asyncio.to_thread(
            _load_all_schemas_bulk, db_engine, db_type, schema_name
        )
        coverage = sum(1 for t in all_tables if t in bulk_schemas)
        print(
            f"   Bulk schema query covered {coverage}/{len(all_tables)} tables "
            f"for connection {connection_id}"
        )

        if coverage >= len(all_tables) * 0.9:
            # Bulk path covered ≥90% — use it directly
            per_table_schemas = {t: bulk_schemas[t] for t in all_tables if t in bulk_schemas}
        else:
            # Phase 2b fallback: parallel per-table SHOW CREATE TABLE with semaphore
            print(
                f"   ↺ Bulk coverage too low ({coverage}/{len(all_tables)}) — "
                f"falling back to parallel per-table fetch for connection {connection_id}"
            )
            _sem = asyncio.Semaphore(20)

            async def _warm_one_table(table: str) -> Tuple[str, Optional[str]]:
                async with _sem:
                    try:
                        s = await asyncio.to_thread(
                            langchain_db.get_table_info, table_names=[table]
                        )
                        return (table, s)
                    except Exception as exc:
                        fallback = await asyncio.to_thread(
                            _safe_schema_fragment_from_live_metadata, langchain_db, table, exc
                        )
                        if fallback:
                            print(f"   ↺ Used information_schema fallback for '{table}' during warm-up")
                            return (table, fallback)
                        print(f"   ⚠️  Could not fetch schema for table '{table}': {exc}")
                        return (table, None)

            warm_results = await asyncio.gather(*[_warm_one_table(t) for t in all_tables])
            per_table_schemas = {t: s for t, s in warm_results if s}

        # Phase 3: cache everything in Redis
        table_names_key = _table_names_cache_key(connection_id, user_id)
        await redis_manager.redis_client.setex(
            table_names_key,
            CACHE_TTL_TABLE_NAMES,
            json.dumps(all_tables),
        )
        print(f"   ✅ Cached {len(all_tables)} table names for connection {connection_id}")

        cached_schemas = 0
        for table, schema_str in per_table_schemas.items():
            cache_key = _schema_cache_key(connection_id, [table], user_id)
            await redis_manager.redis_client.setex(
                cache_key,
                CACHE_TTL_TABLE_SCHEMA,
                schema_str,
            )
            cached_schemas += 1

        print(
            f"   ✅ Cached schemas for {cached_schemas}/{len(all_tables)} tables "
            f"for connection {connection_id} (TTL=1 week)"
        )

    except Exception as e:
        print(f"❌ Schema warm-up failed for connection {connection_id}: {e}")
    finally:
        try:
            await redis_manager.redis_client.delete(warming_key)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Info-format → CREATE TABLE DDL converter
# ---------------------------------------------------------------------------

def _info_format_col_to_ddl(col_line: str, quote: str = "`") -> str:
    """'id bigint NOT NULL DEFAULT 0 -- comment' → '`id` bigint NOT NULL DEFAULT 0'"""
    import re as _re
    col_line = _re.sub(r"\s+--\s+.*$", "", col_line).strip()
    if not col_line:
        return ""
    
    # Clean up escaped quotes like \' to ' and \" to " in the line
    col_line = col_line.replace("\\'", "'").replace('\\"', '"')
    
    parts = col_line.split(None, 1)
    col_name = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    
    # Check if there is a DEFAULT clause and if it needs quoting
    match = _re.search(r"(\bDEFAULT\s+)(.+)$", rest, _re.IGNORECASE)
    if match:
        prefix = match.group(1)
        val = match.group(2).strip()
        
        is_quoted = (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"'))
        is_numeric = _re.match(r"^-?\d+(\.\d+)?$", val) is not None
        
        val_lower = val.lower()
        is_keyword = val_lower in (
            "null", "true", "false", "current_timestamp", "localtime", "localtimestamp", "empty"
        ) or _re.match(r"^(current_timestamp|now|uuid|today)\b", val_lower)
        
        is_introducer = _re.match(r"^_[a-z0-9]+'", val_lower) is not None
        
        if not (is_quoted or is_numeric or is_keyword or is_introducer):
            # Quote the default value
            new_val = f"'{val}'"
            rest = rest[:match.start(2)] + new_val + rest[match.end(2):]
            
    return f"{quote}{col_name}{quote} {rest}".rstrip()



def info_format_to_ddl(info_text: str, dialect: str = "mysql") -> str:
    """
    Convert the Table:/Columns: info-schema format to standard CREATE TABLE DDL.

    The info-schema format is produced by _build_schema_fragment_from_information_schema
    when SHOW CREATE TABLE is unavailable. Agent1's parse_ddl requires CREATE TABLE syntax,
    so this converter is applied in kb_creator.py before dispatching to the pipeline.

    Pass dialect="postgresql" to use double-quoted identifiers instead of backticks,
    which avoids hybrid DDL that sqlglot cannot parse (backticks + ::cast syntax).
    """
    quote = '"' if dialect == "postgresql" else "`"
    blocks: list[str] = []
    current_table: str | None = None
    col_lines: list[str] = []

    def _flush() -> None:
        if not current_table or not col_lines:
            return
        defs = [d for line in col_lines if (d := _info_format_col_to_ddl(line, quote))]
        if defs:
            blocks.append(
                f"CREATE TABLE {quote}{current_table}{quote} (\n"
                + ",\n".join(f"  {d}" for d in defs)
                + "\n);"
            )

    for line in info_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Table:"):
            _flush()
            current_table = stripped[len("Table:"):].strip()
            col_lines = []
        elif stripped.startswith("- ") and current_table is not None:
            col_lines.append(stripped[2:])
        # "Type: BASE TABLE" and "Columns:" lines are intentionally ignored

    _flush()
    return "\n\n".join(blocks)


def normalize_schema_text_to_ddl(schema_text: str, dialect: str = "mysql") -> str:
    """Return parser-ready DDL for either cached schema representation."""
    if not schema_text or not schema_text.strip():
        return ""
    if "CREATE TABLE" in schema_text.upper():
        return schema_text
    return info_format_to_ddl(schema_text, dialect=dialect)
