"""
KB Pipeline State Helpers

All reads and writes to the `kb_pipeline_state` DB table flow through here.
One row per (company_code, connection_id) holds:
  - snapshot   : {table_name: {count, columns[]}} — schema as of last successful run
  - doc_hashes : {filename: md5_hex}              — documents processed so far
"""
from __future__ import annotations

import hashlib
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Low-level upsert
# ---------------------------------------------------------------------------

async def _upsert_state_row(
    company_code: str,
    connection_id: int,
    snapshot: Dict[str, Any],
    doc_hashes: Dict[str, str],
    record_counts: Dict[str, int] = None,
    db=None,
    doc_record_map: Dict[str, Any] = None,
) -> None:
    """INSERT … ON DUPLICATE KEY UPDATE — the single write path for kb_pipeline_state."""
    if record_counts is None:
        record_counts = {}
    if doc_record_map is None:
        doc_record_map = {}

    print(f"\n[_upsert_state_row DEBUG] ========== START ==========")
    print(f"[_upsert_state_row DEBUG] company_code={company_code}")
    print(f"[_upsert_state_row DEBUG] connection_id={connection_id}")
    print(f"[_upsert_state_row DEBUG] snapshot type: {type(snapshot)}, tables: {len(snapshot) if snapshot else 0}")
    print(f"[_upsert_state_row DEBUG] doc_hashes type: {type(doc_hashes)}, count: {len(doc_hashes) if doc_hashes else 0}")
    print(f"[_upsert_state_row DEBUG] record_counts type: {type(record_counts)}, count: {len(record_counts) if record_counts else 0}")
    print(f"[_upsert_state_row DEBUG] doc_record_map type: {type(doc_record_map)}, count: {len(doc_record_map) if doc_record_map else 0}")
    logger.info(f"[_upsert_state_row DEBUG] ========== START ==========")
    logger.info(f"[_upsert_state_row DEBUG] company_code={company_code}")
    logger.info(f"[_upsert_state_row DEBUG] connection_id={connection_id}")
    logger.info(f"[_upsert_state_row DEBUG] snapshot type: {type(snapshot)}, tables: {len(snapshot) if snapshot else 0}")
    logger.info(f"[_upsert_state_row DEBUG] doc_hashes type: {type(doc_hashes)}, count: {len(doc_hashes) if doc_hashes else 0}")
    logger.info(f"[_upsert_state_row DEBUG] record_counts type: {type(record_counts)}, count: {len(record_counts) if record_counts else 0}")
    logger.info(f"[_upsert_state_row DEBUG] doc_record_map type: {type(doc_record_map)}, count: {len(doc_record_map) if doc_record_map else 0}")

    try:
        snapshot_json = json.dumps(snapshot)
        doc_hashes_json = json.dumps(doc_hashes)
        record_counts_json = json.dumps(record_counts)
        doc_record_map_json = json.dumps(doc_record_map)
        print(f"[_upsert_state_row DEBUG] JSON serialization successful")
        print(f"[_upsert_state_row DEBUG] snapshot_json length: {len(snapshot_json)} chars")
        print(f"[_upsert_state_row DEBUG] doc_hashes_json length: {len(doc_hashes_json)} chars")
        print(f"[_upsert_state_row DEBUG] record_counts_json length: {len(record_counts_json)} chars")
        print(f"[_upsert_state_row DEBUG] doc_record_map_json length: {len(doc_record_map_json)} chars")
        logger.info(f"[_upsert_state_row DEBUG] JSON serialization successful")
        logger.info(f"[_upsert_state_row DEBUG] snapshot_json length: {len(snapshot_json)} chars")
        logger.info(f"[_upsert_state_row DEBUG] doc_hashes_json length: {len(doc_hashes_json)} chars")
        logger.info(f"[_upsert_state_row DEBUG] record_counts_json length: {len(record_counts_json)} chars")
        logger.info(f"[_upsert_state_row DEBUG] doc_record_map_json length: {len(doc_record_map_json)} chars")

        print(f"[_upsert_state_row DEBUG] Executing INSERT ... ON DUPLICATE KEY UPDATE query")
        logger.info(f"[_upsert_state_row DEBUG] Executing INSERT ... ON DUPLICATE KEY UPDATE query")

        await db.execute(
            text("""
                INSERT INTO kb_pipeline_state (company_code, connection_id, snapshot, doc_hashes, record_counts, doc_record_map)
                VALUES (:company_code, :connection_id, :snapshot, :doc_hashes, :record_counts, :doc_record_map)
                ON DUPLICATE KEY UPDATE
                    snapshot       = VALUES(snapshot),
                    doc_hashes     = VALUES(doc_hashes),
                    record_counts  = VALUES(record_counts),
                    doc_record_map = VALUES(doc_record_map),
                    updated_at     = NOW()
            """),
            {
                "company_code":   company_code,
                "connection_id":  connection_id,
                "snapshot":       snapshot_json,
                "doc_hashes":     doc_hashes_json,
                "record_counts":  record_counts_json,
                "doc_record_map": doc_record_map_json,
            },
        )
        print(f"[_upsert_state_row DEBUG] Query executed successfully")
        logger.info(f"[_upsert_state_row DEBUG] Query executed successfully")

        print(f"[_upsert_state_row DEBUG] Committing transaction...")
        logger.info(f"[_upsert_state_row DEBUG] Committing transaction...")
        await db.commit()
        print(f"[_upsert_state_row DEBUG] Transaction committed successfully")
        logger.info(f"[_upsert_state_row DEBUG] Transaction committed successfully")
        print(f"[_upsert_state_row DEBUG] ========== END (SUCCESS) ==========\n")
        logger.info(f"[_upsert_state_row DEBUG] ========== END (SUCCESS) ==========")

    except Exception as exc:
        print(f"[_upsert_state_row DEBUG] EXCEPTION: {type(exc).__name__}: {exc}")
        logger.error(f"[_upsert_state_row DEBUG] EXCEPTION: {type(exc).__name__}: {exc}", exc_info=True)
        print(f"[_upsert_state_row DEBUG] ========== END (FAILED) ==========\n")
        logger.info(f"[_upsert_state_row DEBUG] ========== END (FAILED) ==========")
        raise


# ---------------------------------------------------------------------------
# Shared builder helpers
# ---------------------------------------------------------------------------

def _build_snapshot(parsed_tables: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build a full snapshot dict from the current parsed table list.
    Always rebuilt from scratch — never partially merged.
    columns stored as {name: type} so type changes are detectable on the next diff.
    """
    return {
        t["table_name"]: {
            "count":   len(t.get("columns", [])),
            "columns": {c["name"]: c.get("type", "") for c in t.get("columns", [])},
        }
        for t in parsed_tables
    }


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

async def _load_state_row(company_code: str, connection_id: int, db) -> Optional[Any]:
    """Load the single state row for this connection. Returns None if first run.
    Opens its own session when db=None (worker always passes None).
    Returns a SimpleNamespace(snapshot, doc_hashes) — plain Python objects extracted
    while the session is still open, so callers are never touching a detached ORM instance.
    """
    from models import KBPipelineState
    from sqlalchemy import select
    from config.database import db_manager

    print(f"\n[_load_state_row DEBUG] ========== START ==========")
    print(f"[_load_state_row DEBUG] company_code={company_code}")
    print(f"[_load_state_row DEBUG] connection_id={connection_id}")
    print(f"[_load_state_row DEBUG] db parameter provided: {db is not None}")
    logger.info(f"[_load_state_row DEBUG] ========== START ==========")
    logger.info(f"[_load_state_row DEBUG] company_code={company_code}")
    logger.info(f"[_load_state_row DEBUG] connection_id={connection_id}")
    logger.info(f"[_load_state_row DEBUG] db parameter provided: {db is not None}")

    async def _query(session):
        print(f"[_load_state_row DEBUG] Executing query with session: {type(session)}")
        logger.info(f"[_load_state_row DEBUG] Executing query with session: {type(session)}")

        try:
            print(f"[_load_state_row DEBUG] Building SELECT query...")
            logger.info(f"[_load_state_row DEBUG] Building SELECT query...")

            query = select(KBPipelineState).where(
                KBPipelineState.company_code  == company_code,
                KBPipelineState.connection_id == connection_id,
            )
            print(f"[_load_state_row DEBUG] Query built successfully")
            logger.info(f"[_load_state_row DEBUG] Query built successfully")

            print(f"[_load_state_row DEBUG] Executing query...")
            logger.info(f"[_load_state_row DEBUG] Executing query...")
            result = await session.execute(query)
            print(f"[_load_state_row DEBUG] Query executed successfully")
            logger.info(f"[_load_state_row DEBUG] Query executed successfully")

            print(f"[_load_state_row DEBUG] Fetching result...")
            logger.info(f"[_load_state_row DEBUG] Fetching result...")
            row = result.scalar_one_or_none()
            print(f"[_load_state_row DEBUG] Result fetched: row is None = {row is None}")
            logger.info(f"[_load_state_row DEBUG] Result fetched: row is None = {row is None}")

            if row is None:
                print(f"[_load_state_row DEBUG] No row found in database for company_code={company_code}, connection_id={connection_id}")
                logger.info(f"[_load_state_row DEBUG] No row found in database for company_code={company_code}, connection_id={connection_id}")
                return None

            print(f"[_load_state_row DEBUG] Row found! Extracting columns...")
            logger.info(f"[_load_state_row DEBUG] Row found! Extracting columns...")

            # Extract column values while session is open — avoids DetachedInstanceError
            # after the caller-supplied or self-opened session closes.
            snapshot = row.snapshot
            doc_hashes = row.doc_hashes
            record_counts = getattr(row, "record_counts", None)
            doc_record_map = getattr(row, "doc_record_map", None)

            print(f"[_load_state_row DEBUG] Raw snapshot type: {type(snapshot)}")
            print(f"[_load_state_row DEBUG] Raw snapshot value: {snapshot}")
            print(f"[_load_state_row DEBUG] Raw doc_hashes type: {type(doc_hashes)}")
            print(f"[_load_state_row DEBUG] Raw doc_hashes value: {doc_hashes}")
            print(f"[_load_state_row DEBUG] Raw record_counts type: {type(record_counts)}")
            print(f"[_load_state_row DEBUG] Raw record_counts value: {record_counts}")
            logger.info(f"[_load_state_row DEBUG] Raw snapshot type: {type(snapshot)}")
            logger.info(f"[_load_state_row DEBUG] Raw snapshot value: {snapshot}")
            logger.info(f"[_load_state_row DEBUG] Raw doc_hashes type: {type(doc_hashes)}")
            logger.info(f"[_load_state_row DEBUG] Raw doc_hashes value: {doc_hashes}")
            logger.info(f"[_load_state_row DEBUG] Raw record_counts type: {type(record_counts)}")
            logger.info(f"[_load_state_row DEBUG] Raw record_counts value: {record_counts}")

            # Deserialize JSON if it comes back as a string
            if isinstance(snapshot, str):
                print(f"[_load_state_row DEBUG] Snapshot is a STRING, attempting to deserialize...")
                logger.info(f"[_load_state_row DEBUG] Snapshot is a STRING, attempting to deserialize...")
                try:
                    snapshot = json.loads(snapshot)
                    print(f"[_load_state_row DEBUG] Snapshot deserialized successfully. Type now: {type(snapshot)}")
                    logger.info(f"[_load_state_row DEBUG] Snapshot deserialized successfully. Type now: {type(snapshot)}")
                except (json.JSONDecodeError, TypeError) as e:
                    print(f"[_load_state_row DEBUG] ERROR deserializing snapshot: {type(e).__name__}: {e}")
                    logger.warning(f"[_load_state_row DEBUG] ERROR deserializing snapshot: {type(e).__name__}: {e}")
                    snapshot = None
            else:
                print(f"[_load_state_row DEBUG] Snapshot is already a {type(snapshot).__name__}, no deserialization needed")
                logger.info(f"[_load_state_row DEBUG] Snapshot is already a {type(snapshot).__name__}, no deserialization needed")

            if isinstance(doc_hashes, str):
                print(f"[_load_state_row DEBUG] doc_hashes is a STRING, attempting to deserialize...")
                logger.info(f"[_load_state_row DEBUG] doc_hashes is a STRING, attempting to deserialize...")
                try:
                    doc_hashes = json.loads(doc_hashes)
                    print(f"[_load_state_row DEBUG] doc_hashes deserialized successfully. Type now: {type(doc_hashes)}")
                    logger.info(f"[_load_state_row DEBUG] doc_hashes deserialized successfully. Type now: {type(doc_hashes)}")
                except (json.JSONDecodeError, TypeError) as e:
                    print(f"[_load_state_row DEBUG] ERROR deserializing doc_hashes: {type(e).__name__}: {e}")
                    logger.warning(f"[_load_state_row DEBUG] ERROR deserializing doc_hashes: {type(e).__name__}: {e}")
                    doc_hashes = None
            else:
                print(f"[_load_state_row DEBUG] doc_hashes is already a {type(doc_hashes).__name__}, no deserialization needed")
                logger.info(f"[_load_state_row DEBUG] doc_hashes is already a {type(doc_hashes).__name__}, no deserialization needed")

            if isinstance(record_counts, str):
                print(f"[_load_state_row DEBUG] record_counts is a STRING, attempting to deserialize...")
                logger.info(f"[_load_state_row DEBUG] record_counts is a STRING, attempting to deserialize...")
                try:
                    record_counts = json.loads(record_counts)
                    print(f"[_load_state_row DEBUG] record_counts deserialized successfully. Type now: {type(record_counts)}")
                    logger.info(f"[_load_state_row DEBUG] record_counts deserialized successfully. Type now: {type(record_counts)}")
                except (json.JSONDecodeError, TypeError) as e:
                    print(f"[_load_state_row DEBUG] ERROR deserializing record_counts: {type(e).__name__}: {e}")
                    logger.warning(f"[_load_state_row DEBUG] ERROR deserializing record_counts: {type(e).__name__}: {e}")
                    record_counts = None
            else:
                print(f"[_load_state_row DEBUG] record_counts is already a {type(record_counts).__name__}, no deserialization needed")
                logger.info(f"[_load_state_row DEBUG] record_counts is already a {type(record_counts).__name__}, no deserialization needed")

            if isinstance(doc_record_map, str):
                try:
                    doc_record_map = json.loads(doc_record_map)
                except (json.JSONDecodeError, TypeError):
                    doc_record_map = None

            print(f"[_load_state_row DEBUG] Returning SimpleNamespace with snapshot, doc_hashes, record_counts, doc_record_map")
            logger.info(f"[_load_state_row DEBUG] Returning SimpleNamespace with snapshot, doc_hashes, record_counts, doc_record_map")
            return SimpleNamespace(
                snapshot=snapshot,
                doc_hashes=doc_hashes,
                record_counts=record_counts,
                doc_record_map=doc_record_map,
            )

        except Exception as exc:
            print(f"[_load_state_row DEBUG] EXCEPTION in _query: {type(exc).__name__}: {exc}")
            logger.error(f"[_load_state_row DEBUG] EXCEPTION in _query: {type(exc).__name__}: {exc}", exc_info=True)
            raise

    try:
        if db is not None:
            print(f"[_load_state_row DEBUG] Using provided db session")
            logger.info(f"[_load_state_row DEBUG] Using provided db session")
            return await _query(db)
        else:
            print(f"[_load_state_row DEBUG] Opening new session from db_manager.SessionLocal()")
            logger.info(f"[_load_state_row DEBUG] Opening new session from db_manager.SessionLocal()")
            async with db_manager.SessionLocal() as _own_db:
                print(f"[_load_state_row DEBUG] Session opened successfully: {type(_own_db)}")
                logger.info(f"[_load_state_row DEBUG] Session opened successfully: {type(_own_db)}")
                return await _query(_own_db)
    except Exception as exc:
        print(f"[_load_state_row DEBUG] EXCEPTION in _load_state_row: {type(exc).__name__}: {exc}")
        logger.error(
            "[_load_state_row DEBUG] EXCEPTION in _load_state_row — company=%s connection_id=%s error=%s: %s",
            company_code, connection_id, type(exc).__name__, exc, exc_info=True
        )
        print(f"[_load_state_row DEBUG] ========== END (FAILED) ==========\n")
        logger.info(f"[_load_state_row DEBUG] ========== END (FAILED) ==========")
        return None


async def _load_snapshot(company_code: str, connection_id: int, db) -> Dict[str, Any]:
    """Return the stored snapshot dict, or {} if no row exists."""
    row = await _load_state_row(company_code, connection_id, db)
    snapshot = dict((row.snapshot or {}) if row else {})

    # Print snapshot for debugging
    print(f"\n[SNAPSHOT DEBUG] company_code={company_code}, connection_id={connection_id}")
    print(f"[SNAPSHOT DEBUG] Loaded snapshot type: {type(snapshot)}")
    print(f"[SNAPSHOT DEBUG] Snapshot content: {json.dumps(snapshot, indent=2)}")
    print(f"[SNAPSHOT DEBUG] Snapshot table count: {len(snapshot)}\n")

    logger.info(f"[SNAPSHOT DEBUG] company_code={company_code}, connection_id={connection_id}")
    logger.info(f"[SNAPSHOT DEBUG] Loaded snapshot type: {type(snapshot)}")
    logger.info(f"[SNAPSHOT DEBUG] Snapshot content: {json.dumps(snapshot, indent=2)}")
    logger.info(f"[SNAPSHOT DEBUG] Snapshot table count: {len(snapshot)}")

    return snapshot


async def _fetch_stored_doc_hashes(company_code: str, connection_id: int, db) -> Dict[str, str]:
    """Return the doc_hashes dict from the stored row, or {} if no row exists."""
    row = await _load_state_row(company_code, connection_id, db)
    return dict((row.doc_hashes or {}) if row else {})


async def _load_record_counts(company_code: str, connection_id: int, db) -> Dict[str, int]:
    """Return the record_counts dict from the stored row, or {} if no row exists.
    
    record_counts format: {agent1: 10, agent2: 50, agent3: 25, ...}
    """
    row = await _load_state_row(company_code, connection_id, db)
    return dict((row.record_counts or {}) if row else {})


async def _update_record_counts(
    company_code: str,
    connection_id: int,
    delta_counts: Dict[str, int],
    db,
    kb_log=None,
    overwrite: bool = False,
) -> None:
    """Persist agent record counts to kb_pipeline_state.

    overwrite=True  (fresh run)       — replace stored counts entirely with delta_counts.
    overwrite=False (ddl/doc update)  — add each delta on top of the stored value.
    Carries forward existing snapshot, doc_hashes, and doc_record_map unchanged.
    """
    if not delta_counts:
        return

    if kb_log is None:
        kb_log = logging.getLogger(f"kb_run.{company_code}")

    row = await _load_state_row(company_code, connection_id, db)
    snapshot = dict((row.snapshot or {}) if row else {})
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    stored_counts = dict((row.record_counts or {}) if row else {})
    doc_record_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})

    kb_log.info(
        "[UPDATE_RECORD_COUNTS] ENTER — company=%s  connection_id=%s  mode=%s",
        company_code, connection_id, "overwrite" if overwrite else "additive",
    )
    kb_log.info(
        "[UPDATE_RECORD_COUNTS] CURRENT counts in DB: %s",
        stored_counts or "(empty)",
    )
    kb_log.info(
        "[UPDATE_RECORD_COUNTS] %s: %s",
        "NEW counts (full replace)" if overwrite else "DELTA (new records this run)",
        delta_counts,
    )

    if overwrite:
        # Fresh run — replace stored counts entirely with what this run produced,
        # but keep value-sampling provenance (lives under a reserved key).
        from knowledge_base.agents.value_fingerprint import VALUE_SAMPLING_META_KEY
        preserved = stored_counts.get(VALUE_SAMPLING_META_KEY)
        updated_counts = dict(delta_counts)
        if preserved is not None and VALUE_SAMPLING_META_KEY not in updated_counts:
            updated_counts[VALUE_SAMPLING_META_KEY] = preserved
        for agent, count in updated_counts.items():
            if agent == VALUE_SAMPLING_META_KEY:
                continue
            before = stored_counts.get(agent, 0)
            kb_log.info(
                "[UPDATE_RECORD_COUNTS]   %s: %d → %d (overwrite)",
                agent, before, count,
            )
    else:
        # Incremental run — add delta on top of stored value for each updated agent
        updated_counts = dict(stored_counts)
        for agent, delta in delta_counts.items():
            if not isinstance(delta, (int, float)):
                updated_counts[agent] = delta
                continue
            before = updated_counts.get(agent, 0)
            if not isinstance(before, (int, float)):
                before = 0
            updated_counts[agent] = before + delta
            kb_log.info(
                "[UPDATE_RECORD_COUNTS]   %s: %d + %d = %d",
                agent, before, delta, updated_counts[agent],
            )

    kb_log.info(
        "[UPDATE_RECORD_COUNTS] UPDATED counts to persist: %s",
        updated_counts,
    )

    await _upsert_state_row(company_code, connection_id, snapshot, doc_hashes, updated_counts, db, doc_record_map=doc_record_map)
    logger.info(
        "_update_record_counts: %s counts for %d agent(s) (connection_id=%s): %s",
        "overwrote" if overwrite else "added delta for",
        len(delta_counts), connection_id, delta_counts,
    )
    kb_log.info(
        "[UPDATE_RECORD_COUNTS] DONE — successfully persisted updated record_counts",
    )


async def _write_value_sampling_meta(
    company_code: str,
    connection_id: int,
    meta: Dict[str, Any],
    db,
) -> None:
    """Persist value-sampling fingerprint / count / sampled_at / source_version.

    Stored under record_counts[_value_sampling] to avoid a schema migration.
    """
    from knowledge_base.agents.value_fingerprint import VALUE_SAMPLING_META_KEY

    row = await _load_state_row(company_code, connection_id, db)
    snapshot = dict((row.snapshot or {}) if row else {})
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    record_counts = dict((row.record_counts or {}) if row else {})
    doc_record_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})
    record_counts[VALUE_SAMPLING_META_KEY] = meta
    await _upsert_state_row(
        company_code, connection_id, snapshot, doc_hashes, record_counts, db,
        doc_record_map=doc_record_map,
    )
    logger.info(
        "[VALUE_UPDATE][meta] wrote record_counts.%s company=%s connection_id=%s "
        "fingerprint=%s count=%s sampled_at=%s source_version=%s tables=%s",
        VALUE_SAMPLING_META_KEY, company_code, connection_id,
        (str(meta.get("fingerprint") or "")[:16] + "…") if meta.get("fingerprint") else None,
        meta.get("count"), meta.get("sampled_at"), meta.get("source_version"),
        list((meta.get("tables") or {}).keys()),
    )


async def _write_snapshot_fresh(
    company_code: str,
    connection_id: int,
    parsed_tables: List[Dict[str, Any]],
    db,
) -> None:
    """Called after a successful fresh run. Writes the initial snapshot.
    doc_hashes starts empty — documents are stored separately via _write_processed_doc.
    record_counts starts empty — will be populated as agents generate records.
    """
    snapshot = _build_snapshot(parsed_tables)
    # Carry forward any existing doc_hashes, record_counts, and doc_record_map
    row = await _load_state_row(company_code, connection_id, db)
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    record_counts = dict((row.record_counts or {}) if row else {})
    doc_record_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})
    await _upsert_state_row(company_code, connection_id, snapshot, doc_hashes, record_counts, db, doc_record_map=doc_record_map)
    logger.info(
        "_write_snapshot_fresh: upserted snapshot with %d tables for connection_id=%s",
        len(snapshot), connection_id,
    )


async def _update_snapshot_ddl(
    company_code: str,
    connection_id: int,
    snapshot: Dict[str, Any],
    new_table_names: List[str],
    deleted_table_names: List[str],
    new_columns: Dict[str, List[str]],
    deleted_columns: Dict[str, List[str]],
    parsed_tables: List[Dict[str, Any]],
    db,
) -> None:
    """Called after a successful ddl_update run.
    Rebuilds the full snapshot from the current parsed table list (not a partial merge).
    Carries forward existing doc_hashes, record_counts, and doc_record_map.
    """
    new_snapshot = _build_snapshot(parsed_tables)
    row = await _load_state_row(company_code, connection_id, db)
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    record_counts = dict((row.record_counts or {}) if row else {})
    doc_record_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})
    await _upsert_state_row(company_code, connection_id, new_snapshot, doc_hashes, record_counts, db, doc_record_map=doc_record_map)
    logger.info(
        "_update_snapshot_ddl: snapshot updated — %d tables, +%d added, -%d deleted",
        len(new_snapshot), len(new_table_names), len(deleted_table_names),
    )


async def _write_processed_doc(
    company_code: str,
    connection_id: int,
    filename: str,
    doc_hash: str,
    db,
) -> None:
    """Merge {filename: doc_hash} into doc_hashes and upsert.
    Called after a successful doc_update or ddl_update run that processed a new SOP.
    The snapshot, record_counts, and doc_record_map columns are carried forward unchanged.
    """
    row = await _load_state_row(company_code, connection_id, db)
    snapshot = dict((row.snapshot or {}) if row else {})
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    record_counts = dict((row.record_counts or {}) if row else {})
    doc_record_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})
    doc_hashes[filename] = doc_hash
    await _upsert_state_row(company_code, connection_id, snapshot, doc_hashes, record_counts, db, doc_record_map=doc_record_map)
    logger.info(
        "_write_processed_doc: stored hash for '%s' (connection_id=%s)", filename, connection_id
    )


async def _write_processed_docs_bulk(
    company_code: str,
    connection_id: int,
    new_hashes: Dict[str, str],
    db,
) -> None:
    """Merge multiple {filename: hash} pairs into doc_hashes in one upsert.
    Carries forward the existing snapshot, record_counts, and doc_record_map unchanged.
    """
    if not new_hashes:
        return
    row = await _load_state_row(company_code, connection_id, db)
    snapshot = dict((row.snapshot or {}) if row else {})
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    record_counts = dict((row.record_counts or {}) if row else {})
    doc_record_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})
    doc_hashes.update(new_hashes)
    await _upsert_state_row(company_code, connection_id, snapshot, doc_hashes, record_counts, db, doc_record_map=doc_record_map)
    logger.info(
        "_write_processed_docs_bulk: stored hashes for %d file(s) %s (connection_id=%s)",
        len(new_hashes), list(new_hashes.keys()), connection_id,
    )


async def _write_doc_record_map(
    company_code: str,
    connection_id: int,
    new_map: Dict[str, Any],
    db,
    merge: bool = False,
) -> None:
    """Write or merge a doc_record_map into kb_pipeline_state.

    merge=False (default, fresh run) — replace the stored map entirely with new_map.
    merge=True  (doc_update run)     — merge new_map entries into the existing map
                                       (new doc hashes are added; existing are untouched).
    All other columns are carried forward unchanged.
    """
    if not new_map:
        return
    row = await _load_state_row(company_code, connection_id, db)
    snapshot = dict((row.snapshot or {}) if row else {})
    doc_hashes = dict((row.doc_hashes or {}) if row else {})
    record_counts = dict((row.record_counts or {}) if row else {})
    existing_map = dict((getattr(row, "doc_record_map", None) or {}) if row else {})

    if merge:
        existing_map.update(new_map)
        combined_map = existing_map
    else:
        combined_map = new_map

    await _upsert_state_row(company_code, connection_id, snapshot, doc_hashes, record_counts, db, doc_record_map=combined_map)
    logger.info(
        "_write_doc_record_map: %s doc_record_map — %d doc(s) tracked (connection_id=%s)",
        "merged into" if merge else "wrote",
        len(combined_map), connection_id,
    )


def _fetch_doc_record_map(state_row) -> Dict[str, Any]:
    """Return the doc_record_map from a loaded state row, or {} if absent."""
    return dict(getattr(state_row, "doc_record_map", None) or {})
