"""One-shot migration: feedback_rules global Qdrant collection → per-company KB.

Reads every point from the legacy global `feedback_rules` Qdrant collection,
groups them by `company_id`, and upserts each accepted point into the
per-company `knowledge_base_{company_code}` collection with payload tag
`doc_type='feedback_rule'`.

After verifying the migrated points are retrievable from chat-path grounding,
the legacy `feedback_rules` collection can be dropped manually.

Usage:
    python -m scripts.migrate_feedback_rules_qdrant [--dry-run]

The script is idempotent — point UUIDs are derived deterministically from
(company_code, qdrant_point_id), so re-running just upserts to the same point.
"""
from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional

logger = logging.getLogger("migrate_feedback_rules_qdrant")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


def _scroll_legacy_points(client, collection: str, batch_size: int = 256):
    next_offset: Optional[str] = None
    while True:
        try:
            points, next_offset = client.scroll(
                collection_name=collection,
                limit=batch_size,
                with_payload=True,
                with_vectors=False,
                offset=next_offset,
            )
        except Exception as exc:
            logger.error("Failed to scroll %s: %s", collection, exc)
            return
        if not points:
            return
        for p in points:
            yield p
        if next_offset is None:
            return


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Read-only — log only, no writes")
    parser.add_argument("--legacy-collection", default="feedback_rules")
    args = parser.parse_args()

    try:
        from services.vector_db import (
            _context_kb_collection_name,
            get_qdrant_client,
            upsert_context_rule,
        )
    except Exception as exc:
        logger.error("Cannot import vector_db helpers: %s", exc)
        return 1

    client = get_qdrant_client()
    if not client.collection_exists(args.legacy_collection):
        logger.info("Legacy collection %s does not exist — nothing to migrate.", args.legacy_collection)
        return 0

    migrated = 0
    skipped = 0
    failed = 0

    for point in _scroll_legacy_points(client, args.legacy_collection):
        payload = point.payload or {}
        company_code = (
            payload.get("company_id")
            or payload.get("company_code")
            or ""
        )
        if not company_code:
            logger.warning("Skipping point %s: no company_id in payload", point.id)
            skipped += 1
            continue

        connection_id = payload.get("connection_id")
        if connection_id is None:
            logger.warning("Skipping point %s (company=%s): missing connection_id", point.id, company_code)
            skipped += 1
            continue

        # Only migrate accepted / active rules — declined or inactive rules are
        # not reused at retrieval time anyway.
        is_active = bool(payload.get("is_active", True))
        if not is_active:
            skipped += 1
            continue

        rule_id = str(point.id)
        rule_text = payload.get("rule_text", "") or ""
        source_question = payload.get("original_query", "") or ""
        approved_sql = payload.get("proposed_sql") or payload.get("original_sql") or ""
        if isinstance(approved_sql, list):
            approved_sql = approved_sql[0] if approved_sql else ""

        target_collection = _context_kb_collection_name(company_code)
        logger.info(
            "Migrating point %s → %s (company=%s, connection=%s)",
            rule_id, target_collection, company_code, connection_id,
        )

        if args.dry_run:
            migrated += 1
            continue

        try:
            extra_payload = {
                "doc_type": "feedback_rule",
                "sourceagent": "legacy_migration",
                "feedback_id": payload.get("feedback_id"),
                "user_question": source_question,
                "approved_sql": approved_sql,
                "original_sql": payload.get("original_sql"),
                "user_comment": payload.get("user_comment"),
                "session_id": payload.get("session_id"),
                "message_id": payload.get("message_id"),
            }
            upsert_context_rule(
                company_code=company_code,
                connection_id=int(connection_id),
                rule_id=rule_id,
                rule_text=rule_text,
                source_question=source_question,
                sql_query=str(approved_sql) if approved_sql else "",
                extra_payload=extra_payload,
            )
            migrated += 1
        except Exception as exc:
            logger.error("Failed to migrate point %s: %s", rule_id, exc)
            failed += 1

    logger.info(
        "Migration finished. migrated=%d skipped=%d failed=%d (dry_run=%s)",
        migrated, skipped, failed, args.dry_run,
    )
    if failed:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
