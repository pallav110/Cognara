"""Smoke test: feedback connection summary rebuild + read path.

Provisions a minimal schema if missing (local docker MySQL is often incomplete),
inserts one live accepted feedback, rebuilds the summary (LLM mocked by default),
and verifies get_connection_feedback_summary.

Usage (in api container):
    python -m scripts.smoke_feedback_connection_summary
    python -m scripts.smoke_feedback_connection_summary --live-llm
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from unittest.mock import AsyncMock, patch

from sqlalchemy import text


async def _ensure_minimal_schema(db) -> None:
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS connections (
            id INT PRIMARY KEY AUTO_INCREMENT,
            connection_name VARCHAR(255) NULL,
            user_id INT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS feedback (
            id INT PRIMARY KEY AUTO_INCREMENT,
            qdrant_point_id VARCHAR(36) NOT NULL,
            company_id VARCHAR(50) NOT NULL,
            connection_id INT NOT NULL,
            user_id INT NOT NULL DEFAULT 1,
            session_id INT NULL,
            message_id INT NULL,
            feedback_type VARCHAR(20) NOT NULL,
            user_comment TEXT NULL,
            original_query TEXT NULL,
            original_sql TEXT NULL,
            proposed_sql TEXT NULL,
            accepted_sql_index INT NULL,
            regenerated_at DATETIME NULL,
            regeneration_status VARCHAR(20) NULL,
            regeneration_error TEXT NULL,
            rule_text TEXT NULL,
            relevance_score INT NULL,
            is_migrated INT NOT NULL DEFAULT 0,
            is_active INT NOT NULL DEFAULT 0,
            review_status VARCHAR(20) NOT NULL DEFAULT 'pending',
            reviewed_by_user_id INT NULL,
            reviewed_at DATETIME NULL,
            review_notes TEXT NULL,
            created_at DATETIME NULL,
            updated_at DATETIME NULL,
            INDEX idx_feedback_smoke_lookup (company_id, connection_id, review_status, is_active)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS feedback_connection_summary (
            company_code VARCHAR(50) NOT NULL,
            connection_id INT NOT NULL,
            summary_text MEDIUMTEXT NULL,
            feedback_ids JSON NULL,
            feedback_count INT NOT NULL DEFAULT 0,
            status VARCHAR(32) NOT NULL DEFAULT 'none',
            error TEXT NULL,
            updated_at DATETIME NULL,
            PRIMARY KEY (company_code, connection_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    await db.commit()


async def _run(*, live_llm: bool, company: str, connection_id: int) -> int:
    from config.database import db_manager
    from models import Feedback
    from services.feedback_summary_service import (
        SUMMARY_STATUS_READY,
        get_connection_feedback_summary,
        rebuild_connection_feedback_summary,
    )

    await db_manager.initialize_connection()
    failures: list[str] = []

    print("[SMOKE] 1) imports OK")

    async with db_manager.SessionLocal() as db:
        print("[SMOKE] 2) ensure minimal schema")
        await _ensure_minimal_schema(db)

        # Seed connection row (ignore if exists)
        await db.execute(
            text(
                "INSERT IGNORE INTO connections (id, connection_name, user_id) "
                "VALUES (:id, :name, 1)"
            ),
            {"id": connection_id, "name": "smoke-feedback-summary"},
        )

        point_id = str(uuid.uuid4())
        fb = Feedback(
            qdrant_point_id=point_id,
            company_id=company,
            connection_id=connection_id,
            user_id=1,
            feedback_type="not_satisfied",
            original_query="top 15 most sold products",
            rule_text="WHEN asking top sold products, DO use products / DO NOT use customers.",
            is_active=1,
            review_status="accepted",
        )
        db.add(fb)
        await db.commit()
        await db.refresh(fb)
        print(f"[SMOKE] 3) seeded live feedback id={fb.id} company={company} connection_id={connection_id}")

        fake_summary = (
            "MUST:\n- Use products for top sold product questions\n\n"
            "NEVER:\n- Use customers for product ranking\n\n"
            "FILTERS / JOINS:\n- none\n\n"
            "CONFLICTS:\n- none\n\n"
            "NOTES:\n- smoke test summary"
        )

        print(f"[SMOKE] 4) rebuild (live_llm={live_llm})")
        if live_llm:
            row = await rebuild_connection_feedback_summary(
                db, company_code=company, connection_id=connection_id,
            )
        else:
            with patch(
                "services.feedback_summary_service._llm_summarize",
                new=AsyncMock(return_value=fake_summary),
            ):
                row = await rebuild_connection_feedback_summary(
                    db, company_code=company, connection_id=connection_id,
                )
        await db.commit()
        print(
            f"[SMOKE] 4) rebuild result status={row.status!r} "
            f"count={row.feedback_count} chars={len(row.summary_text or '')}"
        )
        if row.status != SUMMARY_STATUS_READY:
            failures.append(f"expected status=ready got {row.status!r} error={row.error!r}")
        if fb.id not in (row.feedback_ids or []):
            failures.append(f"feedback id {fb.id} missing from feedback_ids={row.feedback_ids!r}")
        if not (row.summary_text or "").strip():
            failures.append("summary_text empty after rebuild")

        print("[SMOKE] 5) get_connection_feedback_summary")
        payload = await get_connection_feedback_summary(
            db, company_code=company, connection_id=connection_id,
        )
        if not payload:
            failures.append("get returned None")
        else:
            print(
                f"[SMOKE] 5) get hit count={payload.get('feedback_count')} "
                f"chars={len(payload.get('summary_text') or '')} "
                f"preview={(payload.get('summary_text') or '')[:120]!r}"
            )
            if fb.id not in (payload.get("feedback_ids") or []):
                failures.append("get payload missing seeded feedback id")

        # Cleanup seeded feedback + summary for this smoke company/connection
        await db.execute(
            text(
                "DELETE FROM feedback WHERE id = :id"
            ),
            {"id": fb.id},
        )
        await db.execute(
            text(
                "DELETE FROM feedback_connection_summary "
                "WHERE company_code = :c AND connection_id = :cid"
            ),
            {"c": company, "cid": connection_id},
        )
        await db.commit()
        print("[SMOKE] 6) cleaned seeded rows")

    print("[SMOKE] 7) dispatch + job handler import")
    from services.job_dispatcher import dispatch_feedback_summary_rebuild
    from services.background_job_handlers import run_feedback_summary_rebuild_job
    assert callable(dispatch_feedback_summary_rebuild)
    assert callable(run_feedback_summary_rebuild_job)
    print("[SMOKE] 7) OK")

    if failures:
        print("[SMOKE] FAILED:")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("[SMOKE] PASSED")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-llm", action="store_true", help="Call real Gemini lite instead of mock")
    parser.add_argument("--company", default="SMOKE_FB_SUMMARY")
    parser.add_argument("--connection-id", type=int, default=91001)
    args = parser.parse_args(argv)
    try:
        return asyncio.run(
            _run(live_llm=args.live_llm, company=args.company, connection_id=args.connection_id)
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[SMOKE] ERROR: {exc!r}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
