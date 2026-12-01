"""
Categorical Column Profiler Agent (Agent 2.5 / Task A1).

Executes bounded, table-batched dialect-aware AST queries via sqlglot to profile
safe, low-cardinality categorical column values.
Stores sample values in state["categorical_profiles"] and marks eligible columns as is_categorical.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple
import sqlglot
from config.settings import (
    KB_CATEGORICAL_PROFILE_CONCURRENCY,
    KB_CATEGORICAL_PROFILE_SAMPLE_LIMIT,
    KB_CATEGORICAL_PROFILE_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)

# PII pattern filters (matching word or underscore boundaries)
SKIP_PII_PATTERNS = [
    re.compile(r"(^|_|\b)email(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)phone(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)ssn(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)pass(word)?(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)token(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)secret(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)credit(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)card(_?number)?(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)tax_?id(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)first_?name(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)last_?name(_|\b)", re.IGNORECASE),
    re.compile(r"(^|_|\b)address(_|\b)", re.IGNORECASE),
]

_ELIGIBLE_DATATYPES = {
    "varchar", "char", "nvarchar", "enum", "tinyint", "smallint", "boolean", "bit",
    # Low-cardinality integer status/tier columns are often categorical.
    "int", "integer", "bigint",
}

_EXCLUDED_DATATYPES = {
    "text", "blob", "longtext", "mediumtext", "datetime", "date", "timestamp",
    "float", "double", "decimal", "numeric", "json"
}

# Dialect map for sqlglot
_DIALECT_MAP = {
    "mysql": "mysql",
    "mariadb": "mysql",
    "postgresql": "postgres",
    "postgres": "postgres",
    "sqlite": "sqlite",
    "mssql": "tsql",
    "tsql": "tsql",
    "duckdb": "duckdb",
    "oracle": "oracle",
    "snowflake": "snowflake",
}


def is_eligible_column(col: Dict[str, Any], table: Optional[Dict[str, Any]] = None) -> bool:
    """
    Layer 1 Candidate Filter:
    Check if column is eligible for categorical profiling.
    """
    col_name = (col.get("name") or col.get("column_name") or col.get("column") or "").lower()
    if not col_name:
        return False

    datatype = (col.get("type") or col.get("datatype") or "").lower()
    base_type = re.split(r"[\s(]", datatype)[0]

    # Exclude hard identifiers, but allow enum-like *_type / category / tier / status.
    if col.get("is_primary") or col.get("is_foreign") or col.get("is_identifier"):
        return False
    if col_name == "id" or col_name.endswith("_id") or col_name.endswith("_fk") or col_name.endswith("_key"):
        return False
    # *_code is often a categorical dimension (country_code etc.) — keep eligible.
    # Only skip opaque high-cardinality codes that look like surrogates.
    if col_name.endswith("_uuid") or col_name.endswith("_hash") or col_name.endswith("_token"):
        return False

    # Check PII
    for pii in SKIP_PII_PATTERNS:
        if pii.search(col_name):
            return False

    # Check data type exclusions and inclusions
    if base_type in _EXCLUDED_DATATYPES:
        return False
    if base_type not in _ELIGIBLE_DATATYPES:
        return False

    # Integer columns only when the name looks like a categorical dimension.
    if base_type in {"int", "integer", "bigint"}:
        int_hints = (
            "status", "state", "type", "tier", "level", "flag", "category",
            "rating", "priority", "channel", "mode", "kind", "rank",
        )
        if not any(h in col_name for h in int_hints):
            return False

    return True


def build_profile_sql(table_name: str, column_name: str, dialect: str = "mysql", sample_limit: int = 300) -> str:
    """
    Single-column AST Bounded Query Generation via sqlglot.
    """
    target_dialect = _DIALECT_MAP.get(dialect.lower(), "mysql")

    inner_subquery = (
        sqlglot.select(sqlglot.column(column_name))
        .from_(sqlglot.to_table(table_name))
        .where(sqlglot.column(column_name).is_(sqlglot.exp.Null()).not_())
        .limit(sample_limit)
    )

    outer_query = (
        sqlglot.select(sqlglot.column(column_name))
        .from_(inner_subquery.subquery("sub"))
        .group_by(sqlglot.column(column_name))
        .limit(51)
    )

    return outer_query.sql(dialect=target_dialect)


def build_table_profile_sql(
    table_name: str,
    column_names: List[str],
    dialect: str = "mysql",
    sample_limit: int = 300,
) -> str:
    """
    Table-Batched AST Query Generation via sqlglot.
    Fetches all eligible columns for a table in a single bounded SELECT statement.
    """
    target_dialect = _DIALECT_MAP.get(dialect.lower(), "mysql")

    cols = [sqlglot.column(c) for c in column_names]
    subquery = (
        sqlglot.select(*cols)
        .from_(sqlglot.to_table(table_name))
        .limit(sample_limit)
    )

    return subquery.sql(dialect=target_dialect)


def validate_sample_shape(distinct_vals: List[str]) -> bool:
    """
    Layer 3 Shape & Cardinality Validation:
      - 1 <= len(distinct_vals) <= 50
      - average string length <= 60 chars
    """
    if not (1 <= len(distinct_vals) <= 50):
        return False

    avg_len = sum(len(v) for v in distinct_vals) / len(distinct_vals)
    if avg_len > 60.0:
        return False

    return True


async def _execute_sql(db_engine: Any, sql: str) -> List[Any]:
    """Helper to execute SQL across different DB engine interfaces."""
    if hasattr(db_engine, "execute_query_async"):
        return await db_engine.execute_query_async(sql)
    elif hasattr(db_engine, "execute") and asyncio.iscoroutinefunction(db_engine.execute):
        return await db_engine.execute(sql)
    elif callable(db_engine):
        if asyncio.iscoroutinefunction(db_engine):
            return await db_engine(sql)
        else:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, db_engine, sql)
    elif hasattr(db_engine, "execute_query"):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, db_engine.execute_query, sql)
    else:
        raise TypeError(f"Unsupported db_engine type: {type(db_engine)}")


async def profile_categorical_column(
    db_engine: Any,
    table_name: str,
    column_name: str,
    dialect: str = "mysql",
    timeout_seconds: float = 3.0,
    sample_limit: int = 300,
) -> Optional[List[str]]:
    """
    Execute profiling query for a single column with a hard timeout limit.
    """
    sql = build_profile_sql(table_name, column_name, dialect, sample_limit=sample_limit)

    try:
        rows = await asyncio.wait_for(_execute_sql(db_engine, sql), timeout=timeout_seconds)
        distinct_vals = []
        for r in rows:
            if isinstance(r, dict):
                val = r.get(column_name)
            elif hasattr(r, "_mapping"):
                val = r._mapping.get(column_name)
            else:
                try:
                    val = r[0]
                except (IndexError, KeyError, TypeError):
                    val = getattr(r, column_name, None)
            if val is not None:
                distinct_vals.append(str(val))

        if validate_sample_shape(distinct_vals):
            return distinct_vals
        return None

    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("Categorical profiler timeout (%.1fs) on %s.%s", timeout_seconds, table_name, column_name)
        return None
    except Exception as e:
        logger.warning("Categorical profiler error on %s.%s: %s", table_name, column_name, e)
        return None


async def profile_categorical_table(
    db_engine: Any,
    table_name: str,
    column_names: List[str],
    dialect: str = "mysql",
    timeout_seconds: float = 3.0,
    sample_limit: int = 300,
) -> Dict[str, List[str]]:
    """
    Execute table-batched profiling query for multiple columns in 1 network roundtrip.
    """
    if not column_names:
        return {}

    sql = build_table_profile_sql(table_name, column_names, dialect, sample_limit=sample_limit)

    try:
        rows = await asyncio.wait_for(_execute_sql(db_engine, sql), timeout=timeout_seconds)

        # Collect unique non-null string values per column index
        col_samples: Dict[str, Set[str]] = {c: set() for c in column_names}

        for r in rows:
            if isinstance(r, dict):
                for cname in column_names:
                    val = r.get(cname)
                    if val is not None:
                        col_samples[cname].add(str(val))
            elif hasattr(r, "_mapping"):
                row_map = r._mapping
                for cname in column_names:
                    val = row_map.get(cname)
                    if val is not None:
                        col_samples[cname].add(str(val))
            else:
                for idx, cname in enumerate(column_names):
                    try:
                        val = r[idx]
                    except (IndexError, KeyError, TypeError):
                        val = getattr(r, cname, None)
                    if val is not None:
                        col_samples[cname].add(str(val))

        valid_profiles: Dict[str, List[str]] = {}
        for cname, vals_set in col_samples.items():
            vals_list = sorted(list(vals_set))
            if validate_sample_shape(vals_list):
                valid_profiles[cname] = vals_list

        return valid_profiles

    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("Categorical profiler timeout (%.1fs) on table %s", timeout_seconds, table_name)
        return {}
    except Exception as e:
        logger.warning("Categorical profiler error on table %s: %s", table_name, e)
        return {}


async def categorical_profiler_node(state: dict) -> dict:
    """
    LangGraph node for categorical profiling using table-level query batching.
    Profiles eligible columns from state["tables"] or state["columns"],
    populates state["categorical_profiles"], and marks eligible columns as categorical.
    """
    tables = state.get("tables", [])
    columns = state.get("columns", [])
    db_engine = state.get("db_engine")
    dialect = state.get("dialect", "mysql")

    profiles: Dict[str, List[str]] = {}

    if str(dialect or "").strip().lower() == "mongodb":
        logger.info("[PROFILER] dialect=mongodb — skipping SQL categorical sampling")
        state["categorical_profiles"] = state.get("categorical_profiles", {})
        return state

    if not db_engine:
        logger.info("[PROFILER] No db_engine in state — skipping live profiling")
        state["categorical_profiles"] = state.get("categorical_profiles", {})
        return state

    # Group eligible columns by table_name: {table_name: {col_name: col_dict}}
    table_eligible_map: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)

    if columns:
        for c in columns:
            tname = c.get("table") or c.get("table_name", "")
            cname = c.get("column") or c.get("name") or c.get("column_name", "")
            if tname and cname and is_eligible_column(c):
                table_eligible_map[tname][cname] = c

    if tables:
        for t in tables:
            tname = t.get("table_name") or t.get("name", "")
            if not tname:
                continue
            for c in t.get("columns", []):
                if is_eligible_column(c, t):
                    cname = c.get("column") or c.get("name") or c.get("column_name", "")
                    if cname:
                        table_eligible_map[tname][cname] = c

    if not table_eligible_map:
        logger.info(
            "[PROFILER] No eligible columns found for categorical profiling (columns=%d, tables=%d)",
            len(columns), len(tables),
        )
        state["categorical_profiles"] = state.get("categorical_profiles", {})
        return state

    logger.debug(
        "[PROFILER] Eligible columns found across %d tables: %s",
        len(table_eligible_map), {t: list(cs.keys()) for t, cs in table_eligible_map.items()},
    )

    existing_profiles = state.get("categorical_profiles") or {}
    if not isinstance(existing_profiles, dict):
        existing_profiles = {}

    # Reuse pre-cached profiles if available in state or snapshot
    snapshot_profiles = (state.get("plan").snapshot.get("categorical_profiles") if state.get("plan") and hasattr(state.get("plan"), "snapshot") and isinstance(state.get("plan").snapshot, dict) else {}) or {}
    if isinstance(snapshot_profiles, dict):
        existing_profiles = {**snapshot_profiles, **existing_profiles}

    # Filter out columns already profiled
    needed_table_eligible_map: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for tbl, col_map in table_eligible_map.items():
        for cname, c_obj in col_map.items():
            key = f"{tbl}.{cname}"
            if key in existing_profiles:
                vals = existing_profiles[key]
                profiles[key] = vals
                c_obj["is_categorical"] = True
                c_obj["categorical_values"] = vals
            else:
                needed_table_eligible_map[tbl][cname] = c_obj

    if not needed_table_eligible_map:
        logger.info("[PROFILER] All eligible columns pre-cached — skipping live DB profiling queries entirely")
        state["categorical_profiles"] = existing_profiles
        return state

    # Bound concurrent table batches for low-connection customer databases.
    semaphore = asyncio.Semaphore(KB_CATEGORICAL_PROFILE_CONCURRENCY)

    async def _profile_table(tbl: str, col_dict_map: Dict[str, Dict[str, Any]]):
        cnames = list(col_dict_map.keys())
        async with semaphore:
            tbl_profiles = await profile_categorical_table(
                db_engine,
                tbl,
                cnames,
                dialect,
                timeout_seconds=KB_CATEGORICAL_PROFILE_TIMEOUT_SECONDS,
                sample_limit=KB_CATEGORICAL_PROFILE_SAMPLE_LIMIT,
            )
            for col_name, vals in tbl_profiles.items():
                key = f"{tbl}.{col_name}"
                profiles[key] = vals
                c_obj = col_dict_map[col_name]
                c_obj["is_categorical"] = True
                c_obj["categorical_values"] = vals

    await asyncio.gather(*[_profile_table(tbl, cmap) for tbl, cmap in needed_table_eligible_map.items()])

    existing_profiles.update(profiles)
    state["categorical_profiles"] = existing_profiles

    logger.info("[PROFILER] Successfully profiled %d categorical columns across %d tables", len(profiles), len(table_eligible_map))
    return state
