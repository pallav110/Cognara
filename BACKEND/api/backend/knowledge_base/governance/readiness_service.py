"""Connection NL-SQL readiness contract (post-promote / live projection)."""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import (
    ApprovalStatus,
    VectorOutboxStatus,
    WorkflowState,
)
from knowledge_base.governance.measure_columns import entity_is_measure_like
from knowledge_base.governance.utils import safe_json_loads, utcnow

logger = logging.getLogger(__name__)

READINESS_SNAPSHOT_KEY = "nlsql_readiness"


@dataclass
class ConnectionReadiness:
    schema_ready: bool = False
    analytics_ready: bool = False
    join_ready: bool = False
    vector_ready: bool = False
    nlsql_ready: bool = False
    blocking_reasons: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)
    ctas: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _cta_for(reason: str) -> Optional[str]:
    return {
        "NO_SCHEMA": "Re-run knowledge-base build so tables are promoted.",
        "NO_JOINS": "Finish join review or re-run KB so relationships are approved.",
        "AMBIGUOUS_JOINS": "Finish join clarification for unresolved ambiguous relationships.",
        "NO_METRICS": "Upload an SOP or re-run KB so schema-inferred measures are promoted.",
        "NO_SOP": "Upload business SOP/docs and re-run knowledge-base for richer metrics.",
        "OUTBOX_PENDING": "Wait for vector indexing to finish, then retry.",
        "OUTBOX_FAILED": "Retry vector indexing or re-run knowledge-base publish.",
        "COLUMNS_STALE": "Approve measure columns in final review, then publish again.",
        "NOT_PUBLISHED": "Complete final review and publish the knowledge-base run.",
        "VECTOR_NOT_READY": "Wait until search indexing reports ready.",
    }.get(reason)


async def compute_connection_readiness(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: Optional[str] = None,
) -> ConnectionReadiness:
    """Live readiness from MySQL masters + outbox + optional run snapshot."""
    from models import (
        KBKnowledgeEntity,
        KBKnowledgeRelationship,
        KBKnowledgeRule,
        KBPipelineRun,
        KBPipelineState,
        KBVectorOutbox,
    )

    readiness = ConnectionReadiness()
    details: Dict[str, Any] = {
        "company_code": company_code,
        "connection_id": connection_id,
        "run_id": run_id,
    }
    reasons: List[str] = []

    # Chat readiness is about the currently published knowledge, not the most
    # recently *attempted* build.  A failed or in-progress rebuild must not
    # make a prior approved/current catalog disappear from the answer path.
    # Status requests can still pass run_id explicitly to inspect that exact
    # in-flight or failed run.
    run: Optional[KBPipelineRun] = None
    if run_id:
        res = await db.execute(
            select(KBPipelineRun).where(
                KBPipelineRun.run_id == run_id,
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
            )
        )
        run = res.scalar_one_or_none()
    else:
        res = await db.execute(
            select(KBPipelineRun)
            .where(
                KBPipelineRun.company_code == company_code,
                KBPipelineRun.connection_id == connection_id,
                KBPipelineRun.workflow_state == WorkflowState.COMPLETED.value,
            )
            .order_by(KBPipelineRun.updated_at.desc())
            .limit(1)
        )
        run = res.scalar_one_or_none()
        if run:
            run_id = run.run_id
            details["run_id"] = run_id

    published = bool(run and run.workflow_state == WorkflowState.COMPLETED.value)
    details["workflow_state"] = getattr(run, "workflow_state", None)
    if not published:
        reasons.append("NOT_PUBLISHED")

    # Current tables / joins
    table_count = int((
        await db.execute(
            select(func.count(KBKnowledgeEntity.id)).where(
                KBKnowledgeEntity.company_code == company_code,
                KBKnowledgeEntity.connection_id == connection_id,
                KBKnowledgeEntity.is_current == 1,
                KBKnowledgeEntity.entity_type == "table",
                KBKnowledgeEntity.approval_status == ApprovalStatus.APPROVED.value,
            )
        )
    ).scalar() or 0)

    join_count = int((
        await db.execute(
            select(func.count(KBKnowledgeRelationship.id)).where(
                KBKnowledgeRelationship.company_code == company_code,
                KBKnowledgeRelationship.connection_id == connection_id,
                KBKnowledgeRelationship.is_current == 1,
                KBKnowledgeRelationship.approval_status == ApprovalStatus.APPROVED.value,
            )
        )
    ).scalar() or 0)

    metric_count = int((
        await db.execute(
            select(func.count(KBKnowledgeRule.id)).where(
                KBKnowledgeRule.company_code == company_code,
                KBKnowledgeRule.connection_id == connection_id,
                KBKnowledgeRule.is_current == 1,
                KBKnowledgeRule.rule_type == "metric",
                KBKnowledgeRule.approval_status == ApprovalStatus.APPROVED.value,
            )
        )
    ).scalar() or 0)

    # Measure columns current
    col_res = await db.execute(
        select(KBKnowledgeEntity).where(
            KBKnowledgeEntity.company_code == company_code,
            KBKnowledgeEntity.connection_id == connection_id,
            KBKnowledgeEntity.is_current == 1,
            KBKnowledgeEntity.entity_type == "column",
            KBKnowledgeEntity.approval_status == ApprovalStatus.APPROVED.value,
        )
    )
    current_columns = list(col_res.scalars().all())
    measure_col_count = sum(1 for c in current_columns if entity_is_measure_like(c))

    # Stale measure candidates on latest run (if any)
    stale_measure = 0
    if run_id:
        stale_res = await db.execute(
            select(KBKnowledgeEntity).where(
                KBKnowledgeEntity.company_code == company_code,
                KBKnowledgeEntity.connection_id == connection_id,
                KBKnowledgeEntity.run_id == run_id,
                KBKnowledgeEntity.entity_type == "column",
                KBKnowledgeEntity.approval_status == ApprovalStatus.STALE.value,
            )
        )
        for ent in stale_res.scalars().all():
            if entity_is_measure_like(ent):
                stale_measure += 1

    details.update({
        "current_tables": table_count,
        "current_joins": join_count,
        "current_metrics": metric_count,
        "current_measure_columns": measure_col_count,
        "stale_measure_columns": stale_measure,
    })

    schema_ready = published and table_count > 0
    if table_count <= 0:
        reasons.append("NO_SCHEMA")
    if join_count <= 0 and table_count > 1:
        reasons.append("NO_JOINS")

    # Ambiguous joins from pipeline state / stage2
    unresolved_ambiguous = 0
    has_sop = True
    pst_res = await db.execute(
        select(KBPipelineState).where(
            KBPipelineState.company_code == company_code,
            KBPipelineState.connection_id == connection_id,
        )
    )
    pst = pst_res.scalar_one_or_none()
    cached = None
    if pst and isinstance(pst.record_counts, dict):
        cached = pst.record_counts.get(READINESS_SNAPSHOT_KEY)
        unresolved_ambiguous = int(
            (pst.record_counts or {}).get("unresolved_ambiguous_joins") or 0
        )
        if "has_sop" in (pst.record_counts or {}):
            has_sop = bool(pst.record_counts.get("has_sop"))
    if run and getattr(run, "stage2_output_json", None):
        stage2 = safe_json_loads(run.stage2_output_json, default={}) or {}
        if isinstance(stage2, dict):
            unresolved_ambiguous = int(
                stage2.get("unresolved_ambiguous_joins", unresolved_ambiguous) or 0
            )
            if "has_sop" in stage2:
                has_sop = bool(stage2.get("has_sop"))
    details["unresolved_ambiguous_joins"] = unresolved_ambiguous
    details["has_sop"] = has_sop
    join_ready = unresolved_ambiguous <= 0
    if not join_ready:
        reasons.append("AMBIGUOUS_JOINS")
    if not has_sop:
        reasons.append("NO_SOP")

    analytics_ready = metric_count > 0 or measure_col_count > 0
    if not analytics_ready:
        reasons.append("NO_METRICS")
    if stale_measure > 0 and measure_col_count <= 0:
        reasons.append("COLUMNS_STALE")

    # Outbox pending for connection (optionally scoped to run)
    outbox_q = select(KBVectorOutbox.status, func.count(KBVectorOutbox.id)).where(
        KBVectorOutbox.company_code == company_code,
        KBVectorOutbox.connection_id == connection_id,
    )
    if run_id:
        outbox_q = outbox_q.where(KBVectorOutbox.run_id == run_id)
    outbox_q = outbox_q.group_by(KBVectorOutbox.status)
    outbox_rows = (await db.execute(outbox_q)).all()
    pending = 0
    failed = 0
    completed = 0
    for st, cnt in outbox_rows:
        st_s = str(st)
        n = int(cnt or 0)
        if st_s in (VectorOutboxStatus.PENDING.value, VectorOutboxStatus.IN_PROGRESS.value):
            pending += n
        elif st_s == VectorOutboxStatus.FAILED.value:
            failed += n
        elif st_s == VectorOutboxStatus.COMPLETED.value:
            completed += n
    details["outbox_pending"] = pending
    details["outbox_failed"] = failed
    details["outbox_completed"] = completed

    vector_ready = published and pending == 0 and failed == 0
    if pending > 0:
        reasons.append("OUTBOX_PENDING")
        reasons.append("VECTOR_NOT_READY")
    if failed > 0:
        reasons.append("OUTBOX_FAILED")
        reasons.append("VECTOR_NOT_READY")

    # Dedupe reasons preserving order
    seen = set()
    blocking: List[str] = []
    for r in reasons:
        if r not in seen:
            seen.add(r)
            blocking.append(r)

    readiness.schema_ready = schema_ready
    readiness.analytics_ready = analytics_ready
    readiness.join_ready = join_ready
    readiness.vector_ready = vector_ready
    readiness.nlsql_ready = (
        schema_ready and join_ready and vector_ready and analytics_ready
    )
    # Soft: NO_SOP alone should not hard-block if analytics_ready via inference
    hard_blockers = [
        r for r in blocking
        if r not in {"NO_SOP"}
    ]
    if analytics_ready and "NO_METRICS" in hard_blockers:
        hard_blockers = [r for r in hard_blockers if r != "NO_METRICS"]
    readiness.blocking_reasons = hard_blockers if not readiness.nlsql_ready else (
        [r for r in blocking if r == "NO_SOP"]  # informational
    )
    if not readiness.nlsql_ready:
        readiness.blocking_reasons = hard_blockers
    readiness.details = details
    readiness.ctas = [c for r in readiness.blocking_reasons if (c := _cta_for(r))]
    if cached and isinstance(cached, dict):
        details["cached_snapshot"] = {
            k: cached.get(k)
            for k in ("schema_ready", "analytics_ready", "join_ready", "vector_ready")
        }
    return readiness


async def persist_connection_readiness(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    readiness: ConnectionReadiness,
    has_sop: Optional[bool] = None,
    unresolved_ambiguous_joins: Optional[int] = None,
) -> None:
    """Merge readiness into KBPipelineState.record_counts."""
    from models import KBPipelineState

    now = utcnow()
    res = await db.execute(
        select(KBPipelineState).where(
            KBPipelineState.company_code == company_code,
            KBPipelineState.connection_id == connection_id,
        )
    )
    pst = res.scalar_one_or_none()
    payload = readiness.as_dict()
    payload["updated_at"] = now.isoformat()
    counts: Dict[str, Any] = {}
    if pst is None:
        counts = {READINESS_SNAPSHOT_KEY: payload}
        if has_sop is not None:
            counts["has_sop"] = bool(has_sop)
        if unresolved_ambiguous_joins is not None:
            counts["unresolved_ambiguous_joins"] = int(unresolved_ambiguous_joins)
        pst = KBPipelineState(
            company_code=company_code,
            connection_id=connection_id,
            record_counts=counts,
            updated_at=now,
        )
        db.add(pst)
    else:
        counts = dict(pst.record_counts or {}) if isinstance(pst.record_counts, dict) else {}
        counts[READINESS_SNAPSHOT_KEY] = payload
        if has_sop is not None:
            counts["has_sop"] = bool(has_sop)
        if unresolved_ambiguous_joins is not None:
            counts["unresolved_ambiguous_joins"] = int(unresolved_ambiguous_joins)
        pst.record_counts = counts
        pst.updated_at = now
    await db.flush()


def looks_analytical_query_heuristic(query: str) -> bool:
    """Cheap prefilter before lite LLM; intentionally broad, not authoritative."""
    q = (query or "").strip().lower()
    if len(q) < 8:
        return False
    tokens = (
        "how many", "how much", "total", "sum", "average", "avg", "count",
        "revenue", "sales", "spend", "spent", "payment", "metric", "rate",
        "conversion", "by year", "by month", "delivered", "top ", "rank",
        "compare", "trend", "growth",
    )
    return any(t in q for t in tokens)


async def classify_query_needs_analytics_lite(query: str) -> bool:
    """Lite LLM: does this NL ask need metrics/aggregations?"""
    q = (query or "").strip()
    if not q:
        return False
    if not looks_analytical_query_heuristic(q):
        # Still ask lite model for borderline cases that mention numbers
        if not any(ch.isdigit() for ch in q):
            return False
    try:
        from pydantic import BaseModel
        from knowledge_base.utils.llm_provider import get_llm_lite

        class _NeedsAnalytics(BaseModel):
            needs_analytics: bool = False
            reason: str = ""

        llm = get_llm_lite().with_structured_output(_NeedsAnalytics, method="function_calling")
        out = await llm.ainvoke([
            {
                "role": "system",
                "content": (
                    "Decide if the user question requires analytical SQL "
                    "(aggregations, metrics, revenue/spend, rankings, rates). "
                    "Greetings and pure schema listing are false."
                ),
            },
            {"role": "user", "content": q},
        ])
        return bool(getattr(out, "needs_analytics", False))
    except Exception:
        logger.warning("[readiness] lite analytics classification failed; using heuristic", exc_info=True)
        return looks_analytical_query_heuristic(q)


def build_readiness_user_message(readiness: ConnectionReadiness) -> str:
    reasons = readiness.blocking_reasons or ["NOT_READY"]
    reason_txt = ", ".join(reasons)
    cta = readiness.ctas[0] if readiness.ctas else "Re-run knowledge-base or upload SOP, then try again."
    return (
        "Knowledge for this connection is incomplete for safe analytical answers "
        f"({reason_txt}). {cta}"
    )


def build_kb_readiness_navigation(
    *,
    connection_id: int,
    company_code: str,
    run_id: str | None,
    blocking_reasons: list[str],
) -> dict[str, Any]:
    """FE hints to open KB final review / publish when readiness blocks a turn."""
    nav: dict[str, Any] = {
        "connection_id": int(connection_id),
        "company_code": str(company_code or ""),
        "primary_action": "complete_kb_publish",
        "blocking_reasons": list(blocking_reasons or []),
    }
    if run_id:
        nav["kb_run_id"] = str(run_id)
        nav["review_api_path"] = f"/kb/runs/{run_id}/review"
    else:
        nav["review_api_path"] = "/kb/runs"
    nav["kb_creator_path_hint"] = "/kb"
    return nav


def build_readiness_stream_payload(
    readiness: ConnectionReadiness,
    *,
    msg: str,
    block_reasons: list[str],
    connection_id: int,
    company_code: str,
) -> dict[str, Any]:
    run_id = readiness.details.get("run_id")
    run_id_str = str(run_id).strip() if run_id is not None and str(run_id).strip() else None
    kb_nav = build_kb_readiness_navigation(
        connection_id=connection_id,
        company_code=company_code,
        run_id=run_id_str,
        blocking_reasons=block_reasons,
    )
    return {
        "content": msg,
        "response": msg,
        "response_type": "answer",
        "sql_query": "",
        "query_result": [],
        "claim_verification": {},
        "kb_readiness": readiness.as_dict(),
        "blocking_reasons": list(block_reasons),
        "cta": list(readiness.ctas),
        "kb_navigation": kb_nav,
    }


_PIPELINE_SOFT_BLOCKERS = frozenset(
    {
        "NOT_PUBLISHED",
        "NO_SCHEMA",
        "NO_METRICS",
        "NO_SOP",
        "NO_JOINS",
        "OUTBOX_PENDING",
        "OUTBOX_FAILED",
        "VECTOR_NOT_READY",
        "COLUMNS_STALE",
    }
)


def catalog_direct_can_run(
    *,
    db_type: str,
    catalog_snapshot: Any,
    catalog_pins: dict[str, Any] | None,
    connection_error: str | None,
    connection_obj: Any,
    run_sql: str,
    is_resume: bool,
    is_skip: bool,
    use_full_nlsql_graph: bool,
) -> bool:
    """True when SQL/Mongo catalog-direct is eligible for this connection turn."""
    if is_resume or is_skip or use_full_nlsql_graph:
        return False
    if connection_error or connection_obj is None:
        return False
    if (run_sql or "").strip():
        return False

    engine = str(db_type or "").strip().lower()
    if engine in {"mongodb", "mongo"}:
        # Mongo uses mongo_kb / mongo_jev turn routing — not readiness-bypass catalog-direct.
        return False

    from simple_nlsql.sql.routing import should_route_sql_catalog_direct

    return should_route_sql_catalog_direct(
        db_type=db_type,
        catalog_pins=catalog_pins,
        catalog_snapshot=catalog_snapshot,
    )


def should_bypass_readiness_via_catalog_direct(
    *,
    allowed: bool,
    direct_simple_nlsql_fallback: bool,
    block_reasons: list[str],
    catalog_snapshot: Any,
    **catalog_kwargs: Any,
) -> bool:
    """Prefer catalog-direct over readiness CTA when MetaKB can serve the turn."""
    if allowed or direct_simple_nlsql_fallback:
        return False
    if not catalog_direct_can_run(catalog_snapshot=catalog_snapshot, **catalog_kwargs):
        return False
    reasons = {str(r) for r in (block_reasons or []) if str(r).strip()}
    if not reasons:
        return True
    if reasons <= _PIPELINE_SOFT_BLOCKERS:
        return True
    if reasons == {"AMBIGUOUS_JOINS"}:
        return True
    return False


def metakb_should_enable_explorer_fallback(
    *,
    catalog_source: str,
    use_full_nlsql_graph: bool,
    catalog_snapshot: Any,
    catalog_kwargs: dict[str, Any],
) -> bool:
    """Enable explorer fallback unless MetaKB catalog-direct can handle the turn."""
    if catalog_source != "metakb" or use_full_nlsql_graph:
        return True
    if catalog_direct_can_run(catalog_snapshot=catalog_snapshot, **catalog_kwargs):
        return False
    return True


def gate_nlsql_allowed(
    readiness: ConnectionReadiness,
    *,
    needs_analytics: bool,
) -> tuple[bool, List[str]]:
    """Return (allowed, blocking_reasons) for stream entry.

    Missing approved metrics is not a reason to refuse a query that already
    has a published, safe schema/join/vector foundation.  The caller marks
    such attempts as provisional; downstream grounding still refuses unknown
    identifiers, unsafe joins, and unsupported business definitions.
    """
    if not readiness.schema_ready:
        return False, [r for r in readiness.blocking_reasons if r] or ["NO_SCHEMA"]
    if not readiness.vector_ready:
        return False, [r for r in readiness.blocking_reasons if r in {
            "OUTBOX_PENDING", "OUTBOX_FAILED", "VECTOR_NOT_READY", "NOT_PUBLISHED",
        }] or ["VECTOR_NOT_READY"]
    if not readiness.join_ready:
        return False, ["AMBIGUOUS_JOINS"]
    return True, []


def answer_authority_for_query(
    readiness: ConnectionReadiness,
    *,
    needs_analytics: bool,
) -> str:
    """Return the presentation authority for a query that passed the gate.

    A physical numeric column can make an aggregate executable, but it does
    not establish its business meaning.  The result remains provisional until
    at least one governed metric definition is approved for the connection.
    """
    if needs_analytics and int(readiness.details.get("current_metrics") or 0) <= 0:
        return "provisional_schema"
    return "approved"
