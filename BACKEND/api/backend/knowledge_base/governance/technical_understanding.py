"""Deterministic Stage 2 technical-understanding outputs."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
import hashlib
import logging
import re
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

import sqlglot

from knowledge_base.agents.categorical_profiler import _DIALECT_MAP, _execute_sql
from knowledge_base.governance.schema_catalog import SchemaCatalog


logger = logging.getLogger(__name__)


REQUIRED_OUTPUTS = (
    "CatalogTable",
    "CatalogColumn",
    "SourceComment",
    "ProfileEvidence",
    "DataClassificationProposal",
    "EntityIdentityProposal",
    "RelationshipCandidate",
    "SchemaFingerprint",
)

_SENSITIVE_NAMES = re.compile(
    r"(^|_)(email|phone|mobile|ssn|password|token|secret|credit_card|card_number|tax_id|"
    r"first_name|last_name|full_name|address|birth_date|dob)(_|$)", re.IGNORECASE
)
_DATE_TYPES = ("date", "time", "timestamp")


def is_sensitive_column(column: Any) -> bool:
    return bool(column.is_sensitive or _SENSITIVE_NAMES.search(column.name))


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _sample_sql(table: str, columns: Iterable[str], dialect: str, limit: int) -> str:
    query = sqlglot.select(*(sqlglot.column(name) for name in columns)).from_(
        sqlglot.to_table(table)
    ).limit(limit)
    return query.sql(dialect=_DIALECT_MAP.get(dialect.lower(), "mysql"))


def _count_sql(table: str, dialect: str) -> str:
    return sqlglot.select(sqlglot.exp.Count(this=sqlglot.exp.Star()).as_("__row_count")).from_(
        sqlglot.to_table(table)
    ).sql(dialect=_DIALECT_MAP.get(dialect.lower(), "mysql"))


def _row_value(row: Any, key: str, index: int = 0) -> Any:
    if isinstance(row, dict):
        return row.get(key)
    if hasattr(row, "_mapping"):
        return row._mapping.get(key)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return getattr(row, key, None)


def _is_join_key_column(column: Any) -> bool:
    name = str(getattr(column, "name", "") or "").lower()
    return (
        bool(getattr(column, "is_primary_key", False))
        or bool(getattr(column, "is_unique", False))
        or name.endswith("_id")
        or name.endswith("_fk")
        or name == "id"
    )


def _profile_column_groups(
    columns: List[Any],
    *,
    wide_threshold: int,
) -> tuple[List[Any], List[Any]]:
    """Prioritize PK/join-key columns for wide tables."""
    if len(columns) <= wide_threshold:
        return columns, []

    priority = [column for column in columns if _is_join_key_column(column)]
    deferred = [column for column in columns if column not in priority]
    if not priority:
        priority = columns[:wide_threshold]
        deferred = columns[wide_threshold:]
    return priority, deferred


def _apply_sample_rows(
    profile: Dict[str, Any],
    columns: List[Any],
    rows: List[Any],
    *,
    sample_count: int,
) -> None:
    for index, column in enumerate(columns):
        values = [_row_value(row, column.name, index) for row in rows]
        non_null = [value for value in values if value is not None]
        distinct = {str(value) for value in non_null}
        evidence = {
            "sample_count": sample_count,
            "null_ratio": round((sample_count - len(non_null)) / sample_count, 6) if sample_count else None,
            "distinct_ratio": round(len(distinct) / len(non_null), 6) if non_null else None,
        }
        if any(part in column.data_type.lower() for part in _DATE_TYPES) and non_null:
            ordered = sorted(non_null)
            evidence.update({
                "date_min": _json_value(ordered[0]),
                "date_max": _json_value(ordered[-1]),
                "freshness_value": _json_value(ordered[-1]),
            })
        profile["columns"][column.name] = evidence


def _structural_evidence_complete(
    candidate: Dict[str, Any],
    *,
    left_col: Any,
    right_col: Any,
) -> bool:
    edge_type = str(candidate.get("edge_type") or candidate.get("type") or "").upper()
    origin = str(candidate.get("origin") or "").lower()
    is_fk = edge_type == "FK" or origin == "ddl"
    key_backed = bool(
        (left_col and (left_col.is_primary_key or left_col.is_unique))
        or (right_col and (right_col.is_primary_key or right_col.is_unique))
    )
    return is_fk and key_backed


async def profile_catalog(
    db_engine: Any,
    catalog: SchemaCatalog,
    *,
    timeout_seconds: float = 5.0,
    sample_limit: int = 500,
    concurrency: int = 4,
    existing_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    checkpoint_callback: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
    wide_table_column_threshold: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """Collect bounded, read-only profile evidence without persisting raw values."""
    if wide_table_column_threshold is None:
        from config.settings import KB_PROFILE_WIDE_TABLE_COLUMN_THRESHOLD
        wide_table_column_threshold = KB_PROFILE_WIDE_TABLE_COLUMN_THRESHOLD

    if db_engine is None:
        return {
            table.name: {"status": "unavailable", "reason": "source_executor_unavailable"}
            for table in catalog.tables.values()
        }

    completed = dict(existing_profiles or {})
    semaphore = asyncio.Semaphore(max(1, concurrency))
    checkpoint_lock = asyncio.Lock()

    async def profile_table(table: Any) -> tuple[str, Dict[str, Any]]:
        if table.name in completed:
            return table.name, completed[table.name]
        async with semaphore:
            all_columns = list(table.columns.values())
            columns = [column for column in all_columns if not is_sensitive_column(column)]
            skipped_sensitive = [column.name for column in all_columns if is_sensitive_column(column)]
            profile: Dict[str, Any] = {
                "status": "complete",
                "sample_limit": sample_limit,
                "row_count": None,
                "columns": {},
                "sensitive_columns_skipped": skipped_sensitive,
            }
            try:
                count_rows = await asyncio.wait_for(
                    _execute_sql(db_engine, _count_sql(table.name, catalog.dialect)),
                    timeout=timeout_seconds,
                )
                if count_rows:
                    profile["row_count"] = int(_row_value(count_rows[0], "__row_count") or 0)
            except Exception as exc:
                profile["status"] = "partial"
                profile["row_count_error"] = type(exc).__name__

            rows = []
            priority_columns, deferred_columns = _profile_column_groups(
                columns,
                wide_threshold=wide_table_column_threshold,
            )
            if profile.get("row_count") == 0:
                profile["sample_count"] = 0
                profile["sample_skipped"] = "empty_table"
                for column in columns:
                    profile["columns"][column.name] = {
                        "sample_count": 0,
                        "null_ratio": None,
                        "distinct_ratio": None,
                    }
            elif priority_columns:
                try:
                    rows = await asyncio.wait_for(
                        _execute_sql(
                            db_engine,
                            _sample_sql(
                                table.name,
                                (column.name for column in priority_columns),
                                catalog.dialect,
                                sample_limit,
                            ),
                        ),
                        timeout=timeout_seconds,
                    )
                except Exception as exc:
                    profile["status"] = "partial"
                    profile["sample_error"] = type(exc).__name__

                sample_count = len(rows)
                profile["sample_count"] = sample_count
                _apply_sample_rows(profile, priority_columns, rows, sample_count=sample_count)

                if deferred_columns and profile.get("status") != "partial":
                    try:
                        deferred_rows = await asyncio.wait_for(
                            _execute_sql(
                                db_engine,
                                _sample_sql(
                                    table.name,
                                    (column.name for column in deferred_columns),
                                    catalog.dialect,
                                    sample_limit,
                                ),
                            ),
                            timeout=timeout_seconds,
                        )
                        _apply_sample_rows(
                            profile,
                            deferred_columns,
                            deferred_rows,
                            sample_count=len(deferred_rows),
                        )
                    except Exception as exc:
                        profile["status"] = "partial"
                        profile["deferred_sample_error"] = type(exc).__name__
                        for column in deferred_columns:
                            profile["columns"][column.name] = {
                                "status": "not_sampled",
                                "reason": "wide_table_deferred_sample_failed",
                            }
                elif deferred_columns:
                    for column in deferred_columns:
                        profile["columns"][column.name] = {
                            "status": "not_sampled",
                            "reason": "wide_table_priority_only",
                        }
            for column_name in skipped_sensitive:
                profile["columns"][column_name] = {
                    "status": "blocked",
                    "reason": "sensitive_column_not_sampled",
                }
            if checkpoint_callback:
                async with checkpoint_lock:
                    await checkpoint_callback(table.name, profile)
            return table.name, profile

    return dict(await asyncio.gather(*(profile_table(table) for table in catalog.tables.values())))


def build_stage2_outputs(
    catalog: SchemaCatalog,
    *,
    schema_fingerprint: str,
    table_profiles: Dict[str, Dict[str, Any]],
    relationship_count: int,
    relationship_evidence: Optional[List[Dict[str, Any]]] = None,
    verified_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the required output manifest and a business-readable summary."""
    table_count = len(catalog.tables)
    column_count = sum(len(table.columns) for table in catalog.tables.values())
    comments = 0
    classifications = 0
    identities = 0
    profile_complete = 0
    profile_partial = 0
    profile_skipped = 0
    profile_blocked = 0
    source_comments: List[Dict[str, Any]] = []

    tables: Dict[str, Any] = {}
    for table in catalog.tables.values():
        profile = table_profiles.get(table.name, {"status": "unavailable"})
        status = str(profile.get("status") or "unavailable")
        if status == "complete":
            profile_complete += 1
        elif status == "partial":
            profile_partial += 1
        elif status == "skipped" or profile.get("reason") == "mongodb_sql_probes_skipped":
            # Intentional non-SQL sources (MongoDB): catalog metadata is enough.
            profile_skipped += 1
        else:
            profile_blocked += 1
        if table.comment:
            comments += 1
            source_comments.append(_source_comment(table.name, None, table.comment, verified_at))
        key_columns = [
            column.name for column in table.columns.values()
            if column.is_primary_key or column.is_unique
        ]
        inferred_columns = [
            column.name for column in table.columns.values()
            if not key_columns
            and (profile.get("columns") or {}).get(column.name, {}).get("null_ratio") == 0
            and (profile.get("columns") or {}).get(column.name, {}).get("distinct_ratio") == 1
        ]
        identity_columns = key_columns or inferred_columns
        if identity_columns:
            identities += 1
        column_outputs = {}
        for column in table.columns.values():
            if column.comment:
                comments += 1
                source_comments.append(_source_comment(table.name, column.name, column.comment, verified_at))
            sensitive = is_sensitive_column(column)
            classifications += int(sensitive)
            column_outputs[column.name] = {
                "catalog_column": {
                    "data_type": column.data_type,
                    "type_family": column.type_family,
                    "nullable": column.nullable,
                    "default": column.default,
                    "is_primary_key": column.is_primary_key,
                    "is_unique": column.is_unique,
                },
                "source_comment": column.comment,
                "classification_proposal": {
                    "classification": "sensitive" if sensitive else "non_sensitive",
                    "status": "proposed",
                    "confidence": 0.9 if sensitive else 0.7,
                    "evidence": ["source_metadata"] if column.is_sensitive else (["column_name_pattern"] if sensitive else []),
                },
                "profile_evidence": (profile.get("columns") or {}).get(column.name, {}),
            }
        tables[table.name] = {
            "catalog_table": {"name": table.name},
            "source_comment": table.comment,
            "profile_evidence": profile,
            "entity_identity_proposal": {
                "candidate_grain": identity_columns,
                "status": "proposed" if identity_columns else "unresolved",
                "evidence": (
                    "primary_or_unique_constraint" if key_columns
                    else "profile_unique_non_null" if inferred_columns
                    else "no_verified_identifier"
                ),
                "confidence": 1.0 if key_columns else 0.8 if inferred_columns else 0.0,
            },
            "columns": column_outputs,
        }

    counts = {
        "CatalogTable": table_count,
        "CatalogColumn": column_count,
        "SourceComment": comments,
        "ProfileEvidence": len(table_profiles),
        "DataClassificationProposal": column_count,
        "EntityIdentityProposal": table_count,
        "RelationshipCandidate": relationship_count,
        "SchemaFingerprint": 1 if schema_fingerprint else 0,
    }
    missing = []
    if not table_count:
        missing.append("CatalogTable")
    if not column_count:
        missing.append("CatalogColumn")
    if len(table_profiles) != table_count:
        missing.append("ProfileEvidence")
    if counts["DataClassificationProposal"] != column_count:
        missing.append("DataClassificationProposal")
    if counts["EntityIdentityProposal"] != table_count:
        missing.append("EntityIdentityProposal")
    if not schema_fingerprint:
        missing.append("SchemaFingerprint")
    # Only hard-fail when every table is an unexpected executor failure.
    # Catalog-only skips (Mongo) are valid ProfileEvidence for governed publish.
    all_profiles_blocked = (
        bool(table_count)
        and profile_blocked == table_count
        and profile_skipped == 0
        and profile_complete == 0
        and profile_partial == 0
    )
    if all_profiles_blocked and "ProfileEvidence" not in missing:
        missing.append("ProfileEvidence")
    complete = not missing
    return {
        "version": 1,
        "complete": complete,
        "missing_outputs": missing,
        "blocking_reason": "stage2_profiling_unavailable" if all_profiles_blocked else None,
        "counts": counts,
        "tables": tables,
        "source_comments": source_comments,
        "relationship_evidence": relationship_evidence or [],
        "schema_fingerprint": schema_fingerprint,
        "discovery_summary": {
            "title": "Technical discovery complete" if complete else "Technical discovery needs attention",
            "tables_discovered": table_count,
            "columns_discovered": column_count,
            "relationships_proposed": relationship_count,
            "tables_profiled": profile_complete,
            "profile_coverage": {
                "complete": profile_complete,
                "partial": profile_partial,
                "skipped": profile_skipped,
                "blocked": profile_blocked,
            },
            "identity_candidates": identities,
            "unresolved_identities": table_count - identities,
            "sensitive_columns_proposed": classifications,
            "source_comments_found": comments,
            "key_backed_relationships": sum(
                1 for item in (relationship_evidence or []) if item.get("key_backed")
            ),
            "inferred_relationships": sum(
                1 for item in (relationship_evidence or []) if not item.get("key_backed")
            ),
            "message": (
                f"Discovered {table_count} tables and {column_count} columns; "
                f"proposed {relationship_count} relationship candidates."
            ),
        },
    }


def _source_comment(table: str, column: Optional[str], text: str, verified_at: Optional[str]) -> Dict[str, Any]:
    locator = f"{table}.{column}" if column else table
    digest = hashlib.sha256(f"{locator}:{text}".encode("utf-8")).hexdigest()[:24]
    return {
        "evidence_id": f"src_comment_{digest}",
        "location": {"table": table, "column": column},
        "text": text,
        "source": "database_metadata",
        "verified_at": verified_at,
    }


def build_relationship_evidence(
    catalog: SchemaCatalog,
    table_profiles: Dict[str, Dict[str, Any]],
    candidates: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    evidence = []
    for candidate in candidates:
        left_table = str(candidate.get("left_table") or "")
        left_column = str(candidate.get("left_column") or "")
        right_table = str(candidate.get("right_table") or "")
        right_column = str(candidate.get("right_column") or "")
        left_spec = catalog.get_table(left_table)
        right_spec = catalog.get_table(right_table)
        left_col = left_spec.get_column(left_column) if left_spec else None
        right_col = right_spec.get_column(right_column) if right_spec else None
        left_profile = (table_profiles.get(left_table, {}).get("columns") or {}).get(left_column, {})
        right_profile = (table_profiles.get(right_table, {}).get("columns") or {}).get(right_column, {})
        key_backed = bool(
            (left_col and (left_col.is_primary_key or left_col.is_unique))
            or (right_col and (right_col.is_primary_key or right_col.is_unique))
        )
        structural_complete = _structural_evidence_complete(
            candidate,
            left_col=left_col,
            right_col=right_col,
        )
        referential_match_percent = candidate.get("referential_match_percent")
        evidence_status = (
            "complete"
            if referential_match_percent is not None or structural_complete
            else "partial"
        )
        item = {
            "left_table": left_table,
            "left_column": left_column,
            "right_table": right_table,
            "right_column": right_column,
            "endpoint_exists": bool(left_col and right_col),
            "type_compatible": bool(left_col and right_col and left_col.type_family == right_col.type_family),
            "key_backed": key_backed,
            "left_null_ratio": left_profile.get("null_ratio"),
            "right_null_ratio": right_profile.get("null_ratio"),
            "left_unique_ratio": left_profile.get("distinct_ratio"),
            "right_unique_ratio": right_profile.get("distinct_ratio"),
            "referential_match_percent": referential_match_percent,
            "fanout_impact": candidate.get("fanout_impact"),
            "evidence_status": evidence_status,
        }
        if structural_complete and referential_match_percent is None:
            item["evidence_source"] = "structural_fast_path"
        evidence.append(item)
    return evidence


async def collect_relationship_evidence(
    db_engine: Any,
    catalog: SchemaCatalog,
    table_profiles: Dict[str, Dict[str, Any]],
    candidates: Iterable[Dict[str, Any]],
    *,
    timeout_seconds: float = 5.0,
    sample_limit: int = 500,
    concurrency: Optional[int] = None,
    overall_timeout_seconds: float = 300.0,
    existing_evidence: Optional[List[Dict[str, Any]]] = None,
    progress_callback: Optional[Callable[[int, int, List[Dict[str, Any]]], Awaitable[None]]] = None,
) -> List[Dict[str, Any]]:
    """Add bounded referential/fanout evidence with no retained source values."""
    candidate_list = list(candidates)
    evidence = build_relationship_evidence(catalog, table_profiles, candidate_list)
    if db_engine is None:
        logger.warning(
            "[STAGE2] relationship evidence unavailable: source executor missing candidates=%d",
            len(evidence),
        )
        return evidence

    if concurrency is None:
        from config.settings import KB_RELATIONSHIP_EVIDENCE_CONCURRENCY
        configured_concurrency = getattr(db_engine, "_kb_max_concurrency", KB_RELATIONSHIP_EVIDENCE_CONCURRENCY)
    else:
        configured_concurrency = concurrency
    worker_count = max(1, min(int(configured_concurrency), 12))
    cache: Dict[tuple[str, str], Optional[List[Any]]] = {}
    sample_errors: Dict[tuple[str, str], str] = {}
    sensitive_skipped = 0
    timed_out = False

    existing_by_key = {
        (
            str(item.get("left_table") or ""),
            str(item.get("left_column") or ""),
            str(item.get("right_table") or ""),
            str(item.get("right_column") or ""),
        ): item
        for item in (existing_evidence or [])
        if isinstance(item, dict) and item.get("evidence_status") == "complete"
    }
    for item in evidence:
        key = (item["left_table"], item["left_column"], item["right_table"], item["right_column"])
        if key in existing_by_key:
            item.update(existing_by_key[key])

    required_columns: list[tuple[str, str]] = []
    seen_columns: set[tuple[str, str]] = set()
    for item in evidence:
        if item.get("evidence_status") == "complete":
            continue
        for key in (
            (item["left_table"], item["left_column"]),
            (item["right_table"], item["right_column"]),
        ):
            if key not in seen_columns:
                seen_columns.add(key)
                required_columns.append(key)

    logger.info(
        "[STAGE2] relationship evidence sampling start candidates=%d unique_columns=%d "
        "reused_relationships=%d concurrency=%d query_timeout_seconds=%.1f overall_budget_seconds=%.1f",
        len(evidence),
        len(required_columns),
        len(existing_by_key),
        worker_count,
        timeout_seconds,
        overall_timeout_seconds,
    )
    semaphore = asyncio.Semaphore(worker_count)
    sampling_started = time.monotonic()
    sampled_columns = 0
    sample_progress_every = max(1, min(25, len(required_columns) // 10 or 1))

    async def sample_column(table_name: str, column_name: str) -> None:
        nonlocal sampled_columns, sensitive_skipped
        key = (table_name, column_name)
        try:
            table = catalog.get_table(table_name)
            column = table.get_column(column_name) if table else None
            if not column:
                cache[key] = None
                sample_errors[key] = "endpoint_missing"
                return
            if is_sensitive_column(column):
                cache[key] = None
                sample_errors[key] = "sensitive_column_not_sampled"
                sensitive_skipped += 1
                return
            async with semaphore:
                try:
                    rows = await asyncio.wait_for(
                        _execute_sql(
                            db_engine,
                            _sample_sql(table_name, [column_name], catalog.dialect, sample_limit),
                        ),
                        timeout=timeout_seconds,
                    )
                    cache[key] = [
                        _row_value(row, column_name) for row in rows
                        if _row_value(row, column_name) is not None
                    ]
                except asyncio.TimeoutError:
                    cache[key] = None
                    sample_errors[key] = "query_timeout"
                    logger.warning(
                        "[STAGE2] relationship sample timed out table=%s column=%s timeout_seconds=%.1f",
                        table_name,
                        column_name,
                        timeout_seconds,
                    )
                except Exception as exc:
                    cache[key] = None
                    sample_errors[key] = type(exc).__name__
                    logger.warning(
                        "[STAGE2] relationship sample unavailable table=%s column=%s error_type=%s",
                        table_name,
                        column_name,
                        type(exc).__name__,
                    )
        finally:
            sampled_columns += 1
            if sampled_columns == len(required_columns) or sampled_columns % sample_progress_every == 0:
                logger.info(
                    "[STAGE2] relationship column sampling progress completed=%d/%d "
                    "available=%d unavailable=%d elapsed_seconds=%.1f",
                    sampled_columns,
                    len(required_columns),
                    sum(1 for value in cache.values() if value is not None),
                    len(sample_errors),
                    time.monotonic() - sampling_started,
                )

    if required_columns:
        try:
            await asyncio.wait_for(
                asyncio.gather(*(sample_column(*key) for key in required_columns)),
                timeout=max(0.1, overall_timeout_seconds),
            )
        except asyncio.TimeoutError:
            timed_out = True
            logger.warning(
                "[STAGE2] relationship evidence overall budget exhausted sampled=%d/%d budget_seconds=%.1f",
                len(cache),
                len(required_columns),
                overall_timeout_seconds,
            )

    total = len(evidence)
    checkpoint_every = max(1, min(50, total // 10 or 1))
    for index, item in enumerate(evidence, start=1):
        if item.get("evidence_status") != "complete":
            left_key = (item["left_table"], item["left_column"])
            right_key = (item["right_table"], item["right_column"])
            left_values = cache.get(left_key)
            right_values = cache.get(right_key)
            if left_values is None or right_values is None:
                item["evidence_reason"] = sample_errors.get(left_key) or sample_errors.get(right_key) or (
                    "overall_budget_exhausted" if timed_out else "sample_unavailable"
                )
            else:
                right_counts: Dict[str, int] = {}
                for value in right_values:
                    key = str(value)
                    right_counts[key] = right_counts.get(key, 0) + 1
                matched = sum(1 for value in left_values if str(value) in right_counts)
                match_percent = round((matched / len(left_values)) * 100, 3) if left_values else None
                fanout = (
                    round(sum(right_counts.get(str(value), 0) for value in left_values) / len(left_values), 3)
                    if left_values else None
                )
                item.update({
                    "referential_match_percent": match_percent,
                    "left_sample_size": len(left_values),
                    "right_sample_size": len(right_values),
                    "fanout_impact": fanout,
                    "evidence_status": "complete",
                    "sample_limit": sample_limit,
                })
        if progress_callback and (index == total or index % checkpoint_every == 0):
            await progress_callback(index, total, evidence)

    logger.info(
        "[STAGE2] relationship evidence sampling complete candidates=%d complete=%d partial=%d "
        "unique_columns_sampled=%d sensitive_columns_skipped=%d sample_errors=%d budget_exhausted=%s",
        total,
        sum(1 for item in evidence if item.get("evidence_status") == "complete"),
        sum(1 for item in evidence if item.get("evidence_status") != "complete"),
        sum(1 for value in cache.values() if value is not None),
        sensitive_skipped,
        len(sample_errors),
        timed_out,
    )
    return evidence
