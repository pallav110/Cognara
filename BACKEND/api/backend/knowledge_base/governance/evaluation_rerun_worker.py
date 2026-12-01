"""Dispatch schema-impacted approved examples through the NL-SQL eval pipeline."""

from __future__ import annotations

import re
import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select

from config.database import db_manager
from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads, utcnow
from models import (
    AdminQueryTrainingExample,
    AgentRun,
    AgentStep,
    Connection,
    KBEvaluationRerunQueue,
    User,
)

logger = logging.getLogger(__name__)


def _normalize_sql(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().rstrip(";")).casefold()


async def _prepare_request(queue_id: int) -> list[int]:
    async with db_manager.SessionLocal() as db:
        row = (
            await db.execute(
                select(KBEvaluationRerunQueue)
                .where(KBEvaluationRerunQueue.id == queue_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.status not in {"pending", "in_progress"}:
            return []

        row.status = "in_progress"
        row.locked_at = utcnow()
        row.attempts = int(row.attempts or 0) + 1

        example_ids = [
            int(value)
            for value in safe_json_loads(row.invalidated_example_ids_json, [])
        ]
        examples = (
            (
                await db.execute(
                    select(AdminQueryTrainingExample).where(
                        AdminQueryTrainingExample.id.in_(example_ids),
                        AdminQueryTrainingExample.company_id == row.company_code,
                        AdminQueryTrainingExample.connection_id == row.connection_id,
                    )
                )
            )
            .scalars()
            .all()
            if example_ids
            else []
        )
        connection_owner_id = (
            await db.execute(
                select(Connection.user_id)
                .join(User, User.id == Connection.user_id)
                .where(
                    Connection.id == row.connection_id,
                    User.company_id == row.company_code,
                )
            )
        ).scalar_one_or_none()

        run_ids: list[int] = []
        step_ids: list[int] = []
        skipped_ids: list[int] = []
        for example in examples:
            source_id = f"{row.id}:{example.id}"
            run = (
                await db.execute(
                    select(AgentRun).where(
                        AgentRun.source_type == "kb_evaluation_rerun",
                        AgentRun.source_id == source_id,
                    )
                )
            ).scalar_one_or_none()
            if run is None:
                user_id = (
                    example.approved_by_user_id
                    or example.created_by_user_id
                    or connection_owner_id
                )
                if user_id is None or not (example.question or "").strip():
                    skipped_ids.append(example.id)
                    continue
                run = AgentRun(
                    company_code=row.company_code,
                    user_id=user_id,
                    connection_id=row.connection_id,
                    surface_type="evaluation",
                    pipeline_key="nl_sql",
                    status="queued",
                    current_stage="plan",
                    priority="high",
                    source_type="kb_evaluation_rerun",
                    source_id=source_id,
                    prompt=example.question.strip(),
                    input_json=safe_json_dumps(
                        {
                            "queue_id": row.id,
                            "training_example_id": example.id,
                            "expected_sql": example.sql_query,
                        }
                    ),
                )
                db.add(run)
                await db.flush()
                step = AgentStep(
                    run_id=run.id,
                    company_code=row.company_code,
                    step_key="plan",
                    stage_key="plan",
                    queue_name="agent_plan",
                    status="queued",
                    step_order=1,
                    input_json=run.input_json,
                )
                db.add(step)
                await db.flush()
            else:
                step = (
                    await db.execute(
                        select(AgentStep).where(
                            AgentStep.run_id == run.id,
                            AgentStep.stage_key == "plan",
                        )
                    )
                ).scalar_one()

            run_ids.append(run.id)
            if run.status == "queued" and step.status == "queued":
                step_ids.append(step.id)

        row.result_json = safe_json_dumps(
            {
                "agent_run_ids": run_ids,
                "skipped_example_ids": skipped_ids,
            }
        )
        row.status = "dispatched" if run_ids else "completed"
        row.processed_at = utcnow() if not run_ids else None
        row.locked_at = None
        await db.commit()
        return step_ids


def _find_generated_sql(output: Any) -> str:
    if isinstance(output, dict):
        value = output.get("generated_sql")
        if isinstance(value, str) and value.strip():
            return value
        for nested in output.values():
            found = _find_generated_sql(nested)
            if found:
                return found
    return ""


async def reconcile_evaluation_reruns() -> int:
    """Complete dispatched queue rows after all linked agent runs terminate."""
    terminal = {"completed", "failed", "cancelled"}
    completed = 0
    async with db_manager.SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(KBEvaluationRerunQueue).where(
                        KBEvaluationRerunQueue.status == "dispatched"
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            result = safe_json_loads(row.result_json, {})
            run_ids = [int(value) for value in result.get("agent_run_ids", [])]
            runs = (
                (
                    await db.execute(select(AgentRun).where(AgentRun.id.in_(run_ids)))
                )
                .scalars()
                .all()
                if run_ids
                else []
            )
            if len(runs) != len(run_ids) or any(run.status not in terminal for run in runs):
                continue

            evaluations = []
            for run in runs:
                expected = safe_json_loads(run.input_json, {}).get("expected_sql", "")
                generated = _find_generated_sql(safe_json_loads(run.output_json, {}))
                evaluations.append(
                    {
                        "agent_run_id": run.id,
                        "status": run.status,
                        "sql_match": bool(generated)
                        and _normalize_sql(generated) == _normalize_sql(expected),
                        "generated_sql": generated,
                    }
                )
            result["evaluations"] = evaluations
            row.result_json = safe_json_dumps(result)
            row.status = "completed"
            row.processed_at = utcnow()
            completed += 1
        await db.commit()
    return completed


async def _mark_dispatch_retry(queue_id: int, error: Exception) -> None:
    async with db_manager.SessionLocal() as db:
        row = (
            await db.execute(
                select(KBEvaluationRerunQueue)
                .where(KBEvaluationRerunQueue.id == queue_id)
                .with_for_update()
            )
        ).scalar_one()
        row.last_error_json = safe_json_dumps({"error": str(error)})
        if int(row.attempts or 0) >= 3:
            row.status = "failed"
            row.processed_at = utcnow()
        else:
            row.status = "pending"
            row.next_attempt_at = utcnow() + timedelta(
                minutes=2 ** max(int(row.attempts or 1) - 1, 0)
            )
        await db.commit()


async def _recover_stale_step_ids() -> list[int]:
    cutoff = utcnow() - timedelta(minutes=10)
    async with db_manager.SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(AgentStep.id)
                    .join(AgentRun, AgentRun.id == AgentStep.run_id)
                    .where(
                        AgentRun.source_type == "kb_evaluation_rerun",
                        AgentRun.status == "queued",
                        AgentStep.stage_key == "plan",
                        AgentStep.status == "queued",
                        or_(
                            AgentStep.scheduled_at.is_(None),
                            AgentStep.scheduled_at <= cutoff,
                        ),
                    )
                )
            ).scalars()
        )


async def _mark_step_scheduled(step_id: int) -> None:
    async with db_manager.SessionLocal() as db:
        step = (
            await db.execute(
                select(AgentStep).where(AgentStep.id == step_id).with_for_update()
            )
        ).scalar_one_or_none()
        if step is not None and step.status == "queued":
            step.scheduled_at = utcnow()
            await db.commit()


async def drain_evaluation_rerun_queue(batch_size: int = 20) -> dict[str, int | str]:
    """Reconcile completed evaluations, then dispatch pending rerun requests."""
    reconciled = await reconcile_evaluation_reruns()
    async with db_manager.SessionLocal() as db:
        queue_ids = (
            await db.execute(
                select(KBEvaluationRerunQueue.id)
                .where(
                    KBEvaluationRerunQueue.status == "pending",
                    or_(
                        KBEvaluationRerunQueue.next_attempt_at.is_(None),
                        KBEvaluationRerunQueue.next_attempt_at <= utcnow(),
                    ),
                )
                .order_by(KBEvaluationRerunQueue.created_at, KBEvaluationRerunQueue.id)
                .limit(batch_size)
            )
        ).scalars().all()

    dispatched = 0
    from services.job_dispatcher import dispatch_agent_step

    recovered = 0
    for step_id in await _recover_stale_step_ids():
        try:
            await dispatch_agent_step(step_id, "plan")
            await _mark_step_scheduled(step_id)
            recovered += 1
        except Exception:
            logger.warning(
                "Failed to recover evaluation rerun step_id=%s",
                step_id,
                exc_info=True,
            )

    for queue_id in queue_ids:
        try:
            step_ids = await _prepare_request(queue_id)
            for step_id in step_ids:
                await dispatch_agent_step(step_id, "plan")
                await _mark_step_scheduled(step_id)
                dispatched += 1
        except Exception as exc:
            await _mark_dispatch_retry(queue_id, exc)
    return {
        "status": "success",
        "requests_claimed": len(queue_ids),
        "runs_dispatched": dispatched,
        "runs_recovered": recovered,
        "requests_reconciled": reconciled,
    }
