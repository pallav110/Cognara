"""Value sampler — CHESS-style entity/value grounding ingestion.

Samples distinct values for filter-worthy columns from a LIVE database connection
(unlike agent1-agent12, which parse static DDL text) and embeds them into the
isolated kb_values_{company_code} Qdrant collection (see qdrant_kb_store.py).

Never touches the knowledge_base_{company_code} collection — bad/partial runs
here can't destabilize schema retrieval (grounding_node.py).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

import sqlglot

from knowledge_base.agents.agent2_columns import _base_type, _TEMPORAL_HINTS, _name_contains_any
from knowledge_base.storage.qdrant_kb_store import store_kb_values, delete_kb_values_by_table

logger = logging.getLogger(__name__)

# Bounds how many columns are sampled concurrently. langchain_db._execute is a
# synchronous, blocking call — run it in a thread pool via asyncio.to_thread so it
# never blocks this process's event loop, and cap concurrency so we don't open
# hundreds of simultaneous connections against the target DB.
MAX_CONCURRENT_SAMPLES = 5

# Per-query timeout, and a hard ceiling on total wall-clock time for one run. A KB
# pipeline run shares an event loop with other queued work (e.g. Celery task
# heartbeats/acks) — an unbounded, fully-sequential scan of hundreds of columns on a
# large schema can starve that loop long enough to trip broker ack-timeouts and take
# the whole worker down. Bounding both keeps one company's schema from doing that.
PER_QUERY_TIMEOUT_SECONDS = 10
MAX_TOTAL_RUNTIME_SECONDS = 300

# Column types worth sampling — string/enum-like. Everything else (numeric, date,
# binary, json) is skipped: numeric/date filters don't suffer the value-mismatch
# failure mode CHESS describes (typos/aliases in free-text entities like city/status).
_STRING_TYPES = frozenset({
    "varchar", "char", "text", "tinytext", "mediumtext", "longtext",
    "enum", "set", "nchar", "nvarchar",
})

# A column with more distinct values than this is treated as free-text/high-cardinality
# (e.g. customer names, addresses) — sampling it would blow up embedding cost for little
# grounding value. Mirrors CHESS's LSH pre-filter rationale, but at this schema's scale
# a hard cap + skip is enough; revisit with an LSH pre-filter if this cap is regularly hit.
DEFAULT_MAX_CARDINALITY = 2000

# Distinct-value count alone doesn't catch free-text columns (description, notes,
# HTML/JSON blobs, tokens) — a column can have <2000 distinct paragraphs and pass the
# cardinality cap while being useless for entity/value grounding (nobody types a filter
# literal that matches a whole paragraph) and expensive to embed. Length is a much
# better free-text signal: genuine categorical/entity values (city, status, SKU,
# product name) are short; skip a column if its values run long on average or at the max.
MAX_AVG_VALUE_LENGTH = 40
MAX_SINGLE_VALUE_LENGTH = 120

# Hard ceiling on total values embedded in one run, across all columns combined. Even
# with the per-column cardinality cap, a schema with many qualifying columns can still
# produce more values than can be embedded within a safe time budget (Gemini's rate
# limit is ~3000 texts/min — 100k+ values would take 30+ minutes just to embed, which
# is exactly the kind of long-running task that can trip broker ack timeouts). Columns
# are processed in the order they're discovered; once the cap is hit, remaining
# candidates are skipped and reported, never silently dropped.
MAX_TOTAL_VALUES = 20000

# Column names matching these substrings are skipped regardless of type/cardinality —
# schema-level PII/sensitive-data heuristic. This is a denylist of common patterns, not
# a real data-classification model; it catches the obvious cases so raw PII values never
# reach the embedding provider or Qdrant, but a column named e.g. "contact_info" or a
# free-text "notes" field with an embedded SSN can still slip through. Revisit once the
# platform has a real column-level classification pipeline to plug in here instead.
_SENSITIVE_NAME_HINTS: frozenset[str] = frozenset({
    "email", "e_mail", "mail", "phone", "mobile", "telephone", "fax",
    "address", "street", "zipcode", "zip_code", "postal", "postcode",
    "ssn", "social_security", "passport", "national_id", "aadhaar", "pan_number",
    "password", "passwd", "secret", "token", "api_key", "apikey", "auth",
    "credit_card", "card_number", "cvv", "iban", "account_number", "routing_number",
    "dob", "date_of_birth", "birth", "health", "medical", "diagnosis",
    "firstname", "first_name", "lastname", "last_name", "fullname", "full_name",
    "customer_name", "contact_name", "person_name",
})


def _is_string_type(datatype: str) -> bool:
    return _base_type(datatype) in _STRING_TYPES


def _is_sensitive_column(column_name: str) -> bool:
    return _name_contains_any(column_name, _SENSITIVE_NAME_HINTS)


def _is_candidate_column(col: Dict[str, Any]) -> bool:
    """Filter-worthy: string-typed, not an identifier/metric/temporal/key/sensitive column."""
    if col.get("is_primary") or col.get("is_foreign") or col.get("is_identifier"):
        return False
    if col.get("is_metric") or col.get("is_temporal"):
        return False
    column_name = col.get("column", "")
    if _name_contains_any(column_name, _TEMPORAL_HINTS):
        return False
    if _is_sensitive_column(column_name):
        return False
    return _is_string_type(col.get("datatype", ""))


# Backtick-quoted MySQL identifiers may start with a digit (e.g. "1099_type") — only
# unquoted identifiers forbid that. Since every identifier here is always backtick-quoted,
# just reject backticks/control characters that would break out of the quoting, not
# leading digits.
_IDENT_RE = re.compile(r'^[^`\x00-\x1f]+$')


def _validate_ident(name: str) -> str:
    if not name or not _IDENT_RE.match(name):
        raise ValueError(f"Unsafe identifier for value sampling: {name!r}")
    return name


def _dialect_name(langchain_db: Any) -> str:
    dialect = str(getattr(langchain_db, "dialect", "mysql") or "mysql").lower()
    return {"postgresql": "postgres", "mariadb": "mysql"}.get(dialect, dialect)


def _quote_table(name: str, dialect: str) -> str:
    _validate_ident(name)
    return sqlglot.to_table(name).sql(dialect=dialect, identify=True)


def _quote_column(name: str, dialect: str) -> str:
    _validate_ident(name)
    return sqlglot.to_identifier(name).sql(dialect=dialect, identify=True)


async def sample_distinct_values(
    langchain_db: Any,
    table: str,
    column: str,
    max_cardinality: int = DEFAULT_MAX_CARDINALITY,
    timeout: float = PER_QUERY_TIMEOUT_SECONDS,
) -> Optional[List[str]]:
    """Fetch distinct non-null values for one column, or None if skipped.

    Skipped when the column has 0 or more than max_cardinality distinct values, the
    query times out, or the query errors. Uses a LIMIT one past the cap so a single
    query both samples and bounds cardinality.

    langchain_db._execute is a synchronous, blocking DB call — always run it via
    asyncio.to_thread so it can never block this process's event loop (a blocked
    loop can starve other work sharing the process, including broker heartbeats).
    """
    dialect = _dialect_name(langchain_db)
    column_sql = _quote_column(column, dialect)
    table_sql = _quote_table(table, dialect)
    sql = (
        f"SELECT DISTINCT {column_sql} FROM {table_sql} "
        f"WHERE {column_sql} IS NOT NULL LIMIT {max_cardinality + 1}"
    )
    try:
        rows = await asyncio.wait_for(
            asyncio.to_thread(langchain_db._execute, sql, "all"), timeout=timeout
        )
    except asyncio.TimeoutError:
        logger.warning("[value_sampler] sampling %s.%s timed out after %ss", table, column, timeout)
        return None
    except Exception as e:
        logger.warning("[value_sampler] sampling %s.%s failed: %s", table, column, e)
        return None

    if not rows or len(rows) > max_cardinality:
        return None

    values: List[str] = []
    for row in rows:
        value = next(iter(row.values()), None)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            values.append(text)
    if not values:
        return None

    max_len = max(len(v) for v in values)
    avg_len = sum(len(v) for v in values) / len(values)
    if max_len > MAX_SINGLE_VALUE_LENGTH or avg_len > MAX_AVG_VALUE_LENGTH:
        logger.debug(
            "[value_sampler] %s.%s looks like free text (avg_len=%.0f max_len=%d) — skipping",
            table, column, avg_len, max_len,
        )
        return None
    return values


async def sample_and_store_values(
    langchain_db: Any,
    columns: List[Dict[str, Any]],
    company_code: str,
    connection_id: str,
    max_cardinality: int = DEFAULT_MAX_CARDINALITY,
    max_concurrent: int = MAX_CONCURRENT_SAMPLES,
    max_total_runtime: float = MAX_TOTAL_RUNTIME_SECONDS,
    max_total_values: int = MAX_TOTAL_VALUES,
    progress_callback: Optional[Any] = None,
    replace_connection: bool = False,
    replace_tables: Optional[List[str]] = None,
    previous_fingerprint: Optional[str] = None,
    previous_table_fingerprints: Optional[Dict[str, Any]] = None,
    source_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Sample candidate columns from `columns` (agent2-shaped column records) and store
    their distinct values into kb_values_{company_code}.

    columns: list of {table, column, datatype, is_primary, is_foreign, is_identifier,
             is_metric, is_temporal} — same shape agent2_columns.py produces.
    connection_id: source connection these columns were profiled from — scopes stored
             values so two connections sharing a company_code never collide.
    langchain_db: a live SQLDatabase-like handle (see services/agent_connection_utils.py
             ensure_connection_pool_and_langchain_db, or nlsql.agent_core.tools's
             get_langchain_db registry) — this module never establishes its own connection.

    Bounded by max_concurrent (parallel column samples) and max_total_runtime (hard
    wall-clock ceiling) — a large schema truncates rather than blocking the pipeline
    indefinitely. Truncation is reported in the returned dict, never silent.

    When previous_fingerprint matches the freshly sampled set, skip delete+store
    (idempotent refresh). Otherwise delete by connection/tables then upsert, and
    stamp fingerprint / count / source_version onto stored points.
    """
    import time
    from knowledge_base.agents.value_fingerprint import (
        compute_values_fingerprint,
        compute_table_fingerprints,
        tables_with_changed_fingerprints,
    )

    candidates = [c for c in columns if _is_candidate_column(c)]
    logger.info(
        "[value_sampler] %d/%d columns are sampling candidates", len(candidates), len(columns)
    )

    entries: List[Dict[str, str]] = []
    skipped: List[str] = []
    truncated = False
    start = time.monotonic()
    sem = asyncio.Semaphore(max_concurrent)

    async def _sample_one(col: Dict[str, Any]) -> None:
        table, column = col["table"], col["column"]
        try:
            async with sem:
                values = await sample_distinct_values(langchain_db, table, column, max_cardinality)
        except Exception as e:
            # One bad column (unsafe identifier, driver error, etc.) must never take
            # down the whole run — the values sampled from every other column in this
            # wave are still worth keeping.
            logger.warning("[value_sampler] %s.%s raised, skipping: %s", table, column, e)
            skipped.append(f"{table}.{column}")
            return
        if values is None:
            skipped.append(f"{table}.{column}")
            return
        for v in values:
            entries.append({"table": table, "column": column, "value": v})

    # Process in small waves so we can check the wall-clock budget between waves
    # instead of only after every single column finishes (cheap to check, bounds
    # how far over budget one run can run before we cut it off).
    wave_size = max_concurrent * 4
    for i in range(0, len(candidates), wave_size):
        over_time = time.monotonic() - start > max_total_runtime
        over_values = len(entries) >= max_total_values
        if over_time or over_values:
            truncated = True
            remaining = candidates[i:]
            skipped.extend(f"{c['table']}.{c['column']}" for c in remaining)
            logger.warning(
                "[value_sampler] %s exceeded — truncating, %d column(s) skipped",
                "runtime budget" if over_time else f"total-values cap ({max_total_values})",
                len(remaining),
            )
            break
        wave = candidates[i:i + wave_size]
        await asyncio.gather(*[_sample_one(c) for c in wave])

    if len(entries) > max_total_values:
        # A single wave can overshoot the cap (checked between waves, not per-column) —
        # trim as a hard backstop so the embedding phase is never larger than the cap.
        truncated = True
        entries = entries[:max_total_values]

    logger.info(
        "[value_sampler] sampled %d value(s) from %d column(s); skipped=%d (empty/high-cardinality/timeout); truncated=%s",
        len(entries), len(candidates) - len(skipped), len(skipped), truncated,
    )

    fingerprint = compute_values_fingerprint(entries)
    table_fingerprints = compute_table_fingerprints(entries)
    changed_tables = tables_with_changed_fingerprints(
        table_fingerprints, previous_table_fingerprints,
    )

    logger.info(
        "[value_sampler][fingerprint] company=%s connection_id=%s "
        "prev_fp=%s new_fp=%s match=%s changed_tables(%d)=%s "
        "replace_connection=%s caller_replace_tables=%s source_version=%s "
        "table_fps=%s",
        company_code, connection_id,
        (previous_fingerprint[:16] + "…") if previous_fingerprint else None,
        (fingerprint[:16] + "…") if fingerprint else None,
        bool(previous_fingerprint and previous_fingerprint == fingerprint),
        len(changed_tables), changed_tables,
        replace_connection, replace_tables, source_version,
        {t: {"count": m.get("count"), "fp": (m.get("fingerprint") or "")[:12]}
         for t, m in table_fingerprints.items()},
    )

    sampling_complete = not truncated and not skipped
    # Non-fatal column skips (empty / high-card / timeout) must not block
    # table-scoped replace for columns that did sample successfully.
    can_replace = not truncated and bool(entries)

    if sampling_complete and previous_fingerprint and previous_fingerprint == fingerprint:
        logger.info(
            "[value_sampler][fingerprint] UNCHANGED — skip delete+store "
            "company=%s connection_id=%s count=%d",
            company_code, connection_id, len(entries),
        )
        return {
            "total": len(entries),
            "stored": 0,
            "failed": 0,
            "errors": [],
            "skipped": True,
            "reason": "fingerprint_unchanged",
            "fingerprint": fingerprint,
            "count": len(entries),
            "table_fingerprints": table_fingerprints,
            "candidate_columns": len(candidates),
            "skipped_columns": skipped,
            "truncated": truncated,
            "partial": False,
        }

    # Prefer table-scoped replace when we know which tables drifted; fall back to
    # the caller's replace_tables / replace_connection flags.
    tables_to_replace = (
        changed_tables or list(replace_tables or [])
        if can_replace
        else []
    )
    if replace_connection and can_replace:
        from knowledge_base.storage.qdrant_kb_store import delete_kb_values_by_connection
        logger.info(
            "[value_sampler][delete] replace_connection=True company=%s connection_id=%s",
            company_code, connection_id,
        )
        deleted = await delete_kb_values_by_connection(company_code, connection_id)
        logger.info("[value_sampler][delete] connection delete done deleted=%s", deleted)
        tables_to_replace = sorted({e["table"] for e in entries})
    elif tables_to_replace:
        logger.info(
            "[value_sampler][delete] replace_tables=%s company=%s connection_id=%s "
            "(before upsert; removes stale values like renamed categoricals)",
            sorted(set(tables_to_replace)), company_code, connection_id,
        )
        deleted = await delete_kb_values_by_table(
            company_code, connection_id, sorted(set(tables_to_replace)),
        )
        logger.info("[value_sampler][delete] table delete done deleted=%s", deleted)
        if changed_tables:
            before_n = len(entries)
            entries = [e for e in entries if e["table"] in set(changed_tables)]
            logger.info(
                "[value_sampler][delete] scoped entries to changed_tables %s→%s",
                before_n, len(entries),
            )
    else:
        logger.warning(
            "[value_sampler][delete] NO delete — append-only upsert because sampling "
            "was truncated or empty, or no replacement scope was requested. company=%s "
            "connection_id=%s skipped=%d truncated=%s entries=%d",
            company_code, connection_id, len(skipped), truncated, len(entries),
        )

    logger.info(
        "[value_sampler][store] upserting entries=%d company=%s connection_id=%s "
        "source_version=%s tables=%s",
        len(entries), company_code, connection_id, source_version,
        sorted({e["table"] for e in entries}),
    )
    result = await store_kb_values(
        entries,
        company_code,
        connection_id,
        progress_callback=progress_callback,
        source_version=source_version,
    )
    result["candidate_columns"] = len(candidates)
    result["skipped_columns"] = skipped
    result["truncated"] = truncated
    result["partial"] = not sampling_complete
    result["skipped"] = False
    result["fingerprint"] = fingerprint
    result["count"] = result.get("total", len(entries))
    result["table_fingerprints"] = table_fingerprints
    result["replaced_tables"] = tables_to_replace
    result["sampled_at"] = result.get("sampled_at")
    logger.info(
        "[value_sampler][store] DONE stored=%s failed=%s sampled_at=%s "
        "provider_status=%s retryable=%s replaced_tables=%s fingerprint=%s…",
        result.get("stored"), result.get("failed"), result.get("sampled_at"),
        result.get("provider_status", "ready"), result.get("retryable", False),
        tables_to_replace, fingerprint[:16] if fingerprint else None,
    )
    return result


async def rebuild_values_for_table(
    langchain_db: Any,
    columns: List[Dict[str, Any]],
    company_code: str,
    connection_id: str,
    table: str,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Resample one table's values from scratch: delete its existing kb_values records
    for this connection, then sample+store fresh from `columns` filtered to `table`.

    Use after a table's schema/data changes (ddl_update) instead of a full company-wide
    resample — cheaper and doesn't touch unrelated tables' sampled values.
    """
    deleted = await delete_kb_values_by_table(company_code, connection_id, [table])
    table_columns = [c for c in columns if c.get("table") == table]
    result = await sample_and_store_values(
        langchain_db, table_columns, company_code, connection_id, **kwargs
    )
    result["deleted_before_resample"] = deleted
    return result
