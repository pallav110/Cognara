"""Audit legacy chat-session scope in small, restartable batches.

Run after migration 054:
    python -m scripts.backfill_chat_session_scope --batch-size 500

The last processed ID is logged after every commit. Pass it to ``--after-id``
to resume without revisiting earlier batches. Re-running a batch is safe.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from sqlalchemy import text


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("backfill_chat_session_scope")


NEXT_BATCH = text(
    """
    SELECT id
    FROM chat_sessions
    WHERE id > :after_id
    ORDER BY id
    LIMIT :batch_size
    """
)

CLASSIFY_BATCH = text(
    """
    UPDATE chat_sessions s
    LEFT JOIN connections c ON c.id = s.connection_id
    LEFT JOIN users owner ON owner.id = s.user_id
    SET s.scope_status = CASE
        WHEN c.id IS NULL
             OR COALESCE(c.company_code, owner.company_id) IS NULL
             OR NULLIF(TRIM(c.database), '') IS NULL
            THEN 'unresolved'
        WHEN EXISTS (
            SELECT 1
            FROM chat_messages m
            WHERE m.session_id = s.id
              AND m.connection_id IS NOT NULL
              AND m.connection_id <> s.connection_id
            LIMIT 1
        )
            THEN 'mixed'
        ELSE 'ready'
    END
    WHERE s.id > :after_id AND s.id <= :last_id
    """
)

POPULATE_READY_SCOPE = text(
    """
    UPDATE chat_sessions s
    JOIN connections c ON c.id = s.connection_id
    LEFT JOIN users owner ON owner.id = s.user_id
    SET s.company_code = COALESCE(c.company_code, owner.company_id),
        s.database_name = c.database,
        s.schema_name = c.schema_name
    WHERE s.id > :after_id
      AND s.id <= :last_id
      AND s.scope_status = 'ready'
    """
)

REPAIR_READY_MESSAGES = text(
    """
    UPDATE chat_messages m
    JOIN chat_sessions s ON s.id = m.session_id
    SET m.connection_id = s.connection_id
    WHERE s.id > :after_id
      AND s.id <= :last_id
      AND s.scope_status = 'ready'
      AND m.connection_id IS NULL
    """
)


async def run(*, batch_size: int, after_id: int, max_batches: int | None) -> int:
    from config.database import db_manager

    await db_manager.initialize_connection()
    batches = 0
    cursor = after_id
    try:
        async with db_manager.SessionLocal() as db:
            while max_batches is None or batches < max_batches:
                ids = list(
                    (await db.execute(NEXT_BATCH, {"after_id": cursor, "batch_size": batch_size})).scalars()
                )
                if not ids:
                    break

                last_id = int(ids[-1])
                bounds = {"after_id": cursor, "last_id": last_id}
                await db.execute(CLASSIFY_BATCH, bounds)
                await db.execute(POPULATE_READY_SCOPE, bounds)
                repaired = await db.execute(REPAIR_READY_MESSAGES, bounds)
                await db.commit()

                batches += 1
                cursor = last_id
                logger.info(
                    "batch_committed rows=%d last_id=%d repaired_messages=%d",
                    len(ids), cursor, repaired.rowcount,
                )
    finally:
        if db_manager.engine is not None:
            await db_manager.engine.dispose()

    logger.info("backfill_complete batches=%d last_id=%d", batches, cursor)
    return cursor


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--max-batches", type=int)
    args = parser.parse_args(argv)
    if args.batch_size < 1 or args.after_id < 0 or (args.max_batches is not None and args.max_batches < 1):
        parser.error("batch-size must be positive; after-id must be non-negative")
    asyncio.run(run(batch_size=args.batch_size, after_id=args.after_id, max_batches=args.max_batches))
    return 0


if __name__ == "__main__":
    sys.exit(main())
