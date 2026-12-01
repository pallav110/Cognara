"""Backfill feedback_connection_summary for every connection with live accepted rules.

Usage:
    python -m scripts.backfill_feedback_connection_summaries [--company CODE] [--dry-run]

Requires the 20260814_051_feedback_connection_summary migration to be applied.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("backfill_feedback_connection_summaries")


async def _run(*, company_code: str | None, dry_run: bool) -> int:
    from config.database import db_manager
    from services.feedback_summary_service import list_connections_needing_summary
    from services.job_dispatcher import dispatch_feedback_summary_rebuild

    await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        pairs = await list_connections_needing_summary(db, company_code=company_code)

    if not pairs:
        logger.info("No connections with live accepted feedback rules.")
        return 0

    logger.info("Found %d connection(s) to rebuild%s", len(pairs), " (dry-run)" if dry_run else "")
    for company, connection_id in pairs:
        logger.info("  company=%s connection_id=%s", company, connection_id)
        if dry_run:
            continue
        result = await dispatch_feedback_summary_rebuild(company, connection_id)
        logger.info("  dispatched → %s", result)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", default=None, help="Limit to one company_code")
    parser.add_argument("--dry-run", action="store_true", help="List pairs only; do not enqueue")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(company_code=args.company, dry_run=args.dry_run))
    except Exception as exc:  # noqa: BLE001
        logger.exception("backfill failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
