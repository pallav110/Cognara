"""
Persist HITL question display copy (business-language rewrite) off the GET /hitl/pending path.

Status lives on run.plan_json under ``hitl_display`` — no DB migration required.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import Gate
from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads, utcnow
from knowledge_base.hitl.queue_service import get_pending_questions, update_question_payload
from knowledge_base.hitl.schemas import ClarificationQuestion as CQ
from models import KBPipelineRun

logger = logging.getLogger(__name__)

HITL_DISPLAY_PLAN_KEY = "hitl_display"

_SUPPORTED_GATES = frozenset(
    {
        Gate.JOIN_CLARIFICATION.value,
        Gate.SEMANTIC_CLARIFICATION.value,
    }
)


def _plan_dict(run: Any) -> Dict[str, Any]:
    plan = safe_json_loads(getattr(run, "plan_json", None), default={}) or {}
    return plan if isinstance(plan, dict) else {}


def _write_plan(run: Any, plan: Dict[str, Any]) -> None:
    run.plan_json = safe_json_dumps(plan)


def get_hitl_display_status(run: Any, gate: str) -> Dict[str, Any]:
    """Return display-rewrite metadata for a gate (empty dict if unknown / never scheduled)."""
    if gate not in _SUPPORTED_GATES:
        return {}
    block = _plan_dict(run).get(HITL_DISPLAY_PLAN_KEY) or {}
    if not isinstance(block, dict):
        return {}
    entry = block.get(gate)
    return entry if isinstance(entry, dict) else {}


def get_hitl_display_status_for_response(run: Any, gate: Optional[str]) -> Dict[str, Any]:
    """Shape for GET /hitl/pending — single gate or both when gate is omitted."""
    if gate:
        return {gate: get_hitl_display_status(run, gate)}
    return {
        g: get_hitl_display_status(run, g)
        for g in sorted(_SUPPORTED_GATES)
    }


async def mark_hitl_display_pending(
    db: AsyncSession,
    *,
    run: KBPipelineRun,
    gate: str,
    question_count: int,
) -> None:
    if gate not in _SUPPORTED_GATES or question_count <= 0:
        return
    plan = _plan_dict(run)
    block = plan.setdefault(HITL_DISPLAY_PLAN_KEY, {})
    if not isinstance(block, dict):
        block = {}
        plan[HITL_DISPLAY_PLAN_KEY] = block
    block[gate] = {
        "status": "pending",
        "question_count": question_count,
        "updated_at": utcnow().isoformat(),
    }
    _write_plan(run, plan)
    await db.flush()


def _set_gate_status(
    run: KBPipelineRun,
    gate: str,
    *,
    status: str,
    question_count: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    plan = _plan_dict(run)
    block = plan.setdefault(HITL_DISPLAY_PLAN_KEY, {})
    if not isinstance(block, dict):
        block = {}
        plan[HITL_DISPLAY_PLAN_KEY] = block
    entry: Dict[str, Any] = {
        "status": status,
        "updated_at": utcnow().isoformat(),
    }
    if question_count is not None:
        entry["question_count"] = question_count
    if error:
        entry["error"] = error[:500]
    block[gate] = entry
    _write_plan(run, plan)


async def _load_run(db: AsyncSession, run_id: str) -> Optional[KBPipelineRun]:
    result = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
    return result.scalar_one_or_none()


def _build_safe_payloads_for_rewrite(
    rows: List[Any],
    *,
    gate: str,
    catalog: Any,
    linked_relationships: Dict[int, Any],
) -> List[tuple[Any, Dict[str, Any], CQ]]:
    from knowledge_base.governance.question_service import (
        business_safe_question_payload,
        sanitize_gate1_question,
    )

    out: List[tuple[Any, Dict[str, Any], CQ]] = []
    for row in rows:
        if not row.payload_json:
            continue
        try:
            question = CQ.model_validate_json(row.payload_json)
        except Exception:
            logger.warning(
                "hitl_display_rewrite: skip row id=%s invalid payload_json", row.id
            )
            continue
        if gate == Gate.JOIN_CLARIFICATION.value:
            question = sanitize_gate1_question(
                question,
                catalog=catalog,
                relationships=linked_relationships,
            )
        safe = business_safe_question_payload(question)
        ic = question.input_contract
        parsed_question = {
            **safe,
            "other": {
                "enabled": ic.allow_other if ic else True,
                "label": "Other",
                "input_type": (ic.other_input_type if ic else "text"),
                "max_length": (ic.other_max_length if ic else 1000),
            },
        }
        out.append((row, parsed_question, question))
    return out


def _apply_rewrite_to_question(question: CQ, parsed_question: Dict[str, Any]) -> CQ:
    updates: Dict[str, Any] = {}
    if parsed_question.get("question_text"):
        updates["question_text"] = parsed_question["question_text"]
    if parsed_question.get("why_this_matters"):
        updates["why_this_matters"] = parsed_question["why_this_matters"]
    updated = question.model_copy(update=updates) if updates else question
    label_map = {
        str(opt.get("option_id")): opt.get("label")
        for opt in parsed_question.get("options") or []
        if opt.get("option_id")
    }
    if not label_map:
        return updated
    new_options = []
    for opt in updated.options:
        new_label = label_map.get(str(opt.option_id))
        if new_label:
            new_options.append(opt.model_copy(update={"label": new_label}))
        else:
            new_options.append(opt)
    return updated.model_copy(update={"options": new_options})


async def execute_hitl_display_rewrite(
    *,
    run_id: str,
    gate: str,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Load pending questions, run business-language rewrite once, persist payload_json.
    Intended for Celery / inline worker — not for HTTP handlers.
    """
    if gate not in _SUPPORTED_GATES:
        return {"status": "skipped", "reason": "unsupported_gate", "run_id": run_id, "gate": gate}

    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        run = await _load_run(db, run_id)
        if run is None:
            return {"status": "error", "reason": "run_not_found", "run_id": run_id}

        company_code = run.company_code
        connection_id = run.connection_id
        current = get_hitl_display_status(run, gate)
        if current.get("status") == "ready" and not force:
            return {
                "status": "skipped",
                "reason": "already_ready",
                "run_id": run_id,
                "gate": gate,
            }

        rows = await get_pending_questions(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            gate=gate,
        )
        if not rows:
            _set_gate_status(run, gate, status="ready", question_count=0)
            await db.commit()
            return {"status": "ready", "run_id": run_id, "gate": gate, "rewritten": 0}

        _set_gate_status(run, gate, status="building", question_count=len(rows))
        await db.commit()

        catalog = None
        linked_relationships: Dict[int, Any] = {}
        if gate == Gate.JOIN_CLARIFICATION.value:
            from knowledge_base.governance.schema_catalog import SchemaCatalog

            catalog = SchemaCatalog.from_snapshot(
                safe_json_loads(run.schema_snapshot_json, default={}) or {}
            )
            relationship_ids = set()
            for row in rows:
                try:
                    q = CQ.model_validate_json(row.payload_json)
                    relationship_ids.update(
                        q.linked_ids or ([q.linked_id] if q.linked_id else [])
                    )
                except Exception:
                    continue
            if relationship_ids:
                from models import KBKnowledgeRelationship

                rel_res = await db.execute(
                    select(KBKnowledgeRelationship).where(
                        KBKnowledgeRelationship.id.in_(relationship_ids),
                        KBKnowledgeRelationship.company_code == company_code,
                        KBKnowledgeRelationship.connection_id == connection_id,
                        KBKnowledgeRelationship.run_id == run_id,
                    )
                )
                linked_relationships = {
                    rel.id: rel for rel in rel_res.scalars().all()
                }

        triples = _build_safe_payloads_for_rewrite(
            rows,
            gate=gate,
            catalog=catalog,
            linked_relationships=linked_relationships,
        )
        payloads = [pq for _, pq, _ in triples]
        if payloads:
            from knowledge_base.governance.business_language_service import (
                rewrite_question_payloads,
            )

            try:
                await rewrite_question_payloads(payloads)
            except Exception as exc:
                logger.warning(
                    "hitl_display_rewrite: rewrite failed run_id=%s gate=%s error=%s",
                    run_id,
                    gate,
                    type(exc).__name__,
                )
                _set_gate_status(
                    run,
                    gate,
                    status="failed",
                    question_count=len(rows),
                    error=str(exc),
                )
                await db.commit()
                return {
                    "status": "failed",
                    "run_id": run_id,
                    "gate": gate,
                    "error": type(exc).__name__,
                }

        rewritten = 0
        for row, parsed_question, question in triples:
            updated = _apply_rewrite_to_question(question, parsed_question)
            await update_question_payload(db, row_id=row.id, payload_json=updated.model_dump_json())
            rewritten += 1

        run = await _load_run(db, run_id)
        if run is not None:
            _set_gate_status(run, gate, status="ready", question_count=len(rows))
        await db.commit()

        logger.info(
            "hitl_display_rewrite: complete run_id=%s gate=%s rewritten=%s",
            run_id,
            gate,
            rewritten,
        )
        return {
            "status": "ready",
            "run_id": run_id,
            "gate": gate,
            "rewritten": rewritten,
        }


async def enqueue_hitl_display_rewrite(run_id: str, gate: str, *, force: bool = False) -> None:
    """Schedule background rewrite (Celery or inline asyncio)."""
    if gate not in _SUPPORTED_GATES:
        return
    from services.job_dispatcher import dispatch_kb_hitl_display_rewrite

    await dispatch_kb_hitl_display_rewrite(run_id, gate, force=force)
