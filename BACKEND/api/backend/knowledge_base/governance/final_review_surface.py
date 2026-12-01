"""
Final review surfacing, batching, bulk-reject expansion, and rejection fingerprints (§13).
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.utils import canonical_json, safe_json_dumps, safe_json_loads, utcnow
from knowledge_base.hitl.schemas import FinalReviewDecision, FinalReviewSubmission
from models import KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule

logger = logging.getLogger(__name__)

FINAL_REVIEW_AUDIT_PLAN_KEY = "final_review_audit"
_PENDING_REVIEW_LABELS = frozenset(
    {
        GovernanceState.PENDING_APPROVAL.value,
        GovernanceState.PENDING_REVIEW_MANUAL.value,
        ApprovalStatus.PENDING_REVIEW.value,
        "pending_approval",
        "pending_review_manual",
        "pending_review",
    }
)


def _surface_mode() -> str:
    import os

    raw = os.getenv("KB_FINAL_REVIEW_SURFACE_MODE")
    if raw is None:
        from config import settings

        raw = getattr(settings, "KB_FINAL_REVIEW_SURFACE_MODE", "all")
    return str(raw or "all").strip().lower()


def _default_batch_size() -> int:
    from config import settings

    try:
        return max(0, int(getattr(settings, "KB_FINAL_REVIEW_BATCH_SIZE", 0) or 0))
    except (TypeError, ValueError):
        return 0


def resolve_effective_batch_size(
    requested_batch_size: Optional[int],
    total_items: int,
) -> int:
    """
    Resolve batch size for GET /review.

    Explicit ``batch_size`` query (including 0) wins. Otherwise use
    ``KB_FINAL_REVIEW_BATCH_SIZE`` when set; for large snapshots apply
    ``KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE`` when over the auto threshold.
    """
    if requested_batch_size is not None:
        try:
            return max(0, int(requested_batch_size))
        except (TypeError, ValueError):
            return 0
    configured = _default_batch_size()
    if configured > 0:
        return configured
    from config import settings

    try:
        threshold = max(0, int(getattr(settings, "KB_FINAL_REVIEW_AUTO_BATCH_THRESHOLD", 500) or 500))
        response_size = max(0, int(getattr(settings, "KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE", 150) or 150))
    except (TypeError, ValueError):
        threshold, response_size = 500, 150
    if total_items > threshold and response_size > 0:
        return response_size
    return 0


def projected_batch_meta(total_items: int, *, batch_size: Optional[int] = None) -> Dict[str, Any]:
    """Batch metadata without materializing item slices (for GET /review/meta)."""
    size = resolve_effective_batch_size(batch_size, total_items)
    meta: Dict[str, Any] = {
        "batch_index": 0,
        "batch_size": size,
        "total_items": total_items,
        "total_batches": 1,
        "policy": _batch_policy(),
    }
    if size <= 0 or total_items <= size:
        return meta
    total_batches = (total_items + size - 1) // size
    meta["total_batches"] = total_batches
    return meta


def _batch_policy() -> str:
    from config import settings

    return str(getattr(settings, "KB_FINAL_REVIEW_BATCH_POLICY", "impact_first") or "impact_first").strip().lower()


def compute_suggestion_fingerprint(
    *,
    record_key: str,
    review_reasons: Sequence[str],
    provenance: str,
    proposed_fields: Optional[Dict[str, Any]] = None,
) -> str:
    """Stable hash for deduping repeat suggestions across runs."""
    reasons = sorted({str(r) for r in (review_reasons or []) if r})
    payload = {
        "record_key": record_key or "",
        "reasons": reasons,
        "provenance": provenance or "",
        "proposed": proposed_fields or {},
    }
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return digest[:40]


def human_queue_mode() -> str:
    from config import settings

    mode = str(getattr(settings, "KB_FINAL_REVIEW_HUMAN_QUEUE_MODE", "essential") or "essential").strip().lower()
    if mode in {"all", "material", "essential"}:
        return mode
    return "essential"


def entity_requires_human_final_review(
    *,
    review_reasons: List[str],
    provenance: str,
    requires_business_confirmation: bool,
) -> bool:
    """Essential queue: only rows that need an explicit owner decision."""
    if requires_business_confirmation:
        return True
    reason_set = set(review_reasons or [])
    if "changed_since_approved" in reason_set:
        return True
    if "sensitivity_classification" in reason_set:
        return True
    if provenance in {"ai", "deterministic"}:
        return True
    return False


def rule_requires_human_final_review(
    *,
    review_reasons: List[str],
    provenance: str,
    requires_business_confirmation: bool,
    approve_blocked: bool = False,
) -> bool:
    if requires_business_confirmation:
        return True
    if approve_blocked:
        return True
    reason_set = set(review_reasons or [])
    if "changed_since_approved" in reason_set:
        return True
    if provenance in {"ai", "deterministic"}:
        return True
    return False


def should_include_entity_in_final_review_snapshot(
    ent: Any,
    *,
    review_reasons: List[str],
    provenance: str,
    requires_business_confirmation: bool,
) -> bool:
    mode = human_queue_mode()
    if mode == "all":
        return True
    if mode == "material":
        return entity_should_surface_for_review(
            ent,
            review_reasons=review_reasons,
            provenance=provenance,
            requires_business_confirmation=requires_business_confirmation,
        )
    return entity_requires_human_final_review(
        review_reasons=review_reasons,
        provenance=provenance,
        requires_business_confirmation=requires_business_confirmation,
    )


def should_include_rule_in_final_review_snapshot(
    *,
    review_reasons: List[str],
    provenance: str,
    requires_business_confirmation: bool,
    approve_blocked: bool = False,
) -> bool:
    mode = human_queue_mode()
    if mode == "all":
        return True
    if mode == "material":
        return True
    return rule_requires_human_final_review(
        review_reasons=review_reasons,
        provenance=provenance,
        requires_business_confirmation=requires_business_confirmation,
        approve_blocked=approve_blocked,
    )


def entity_should_surface_for_review(
    ent: Any,
    *,
    review_reasons: List[str],
    provenance: str,
    requires_business_confirmation: bool,
) -> bool:
    """When surface mode is ``material``, omit low-impact column rows from the review queue."""
    if _surface_mode() != "material":
        return True
    if requires_business_confirmation:
        return True
    entity_type = str(getattr(ent, "entity_type", "") or "").lower()
    if entity_type != "column":
        return True
    reason_set = set(review_reasons or [])
    if reason_set & {"entity_identity_or_grain", "source_ai_conflict", "sensitivity_classification"}:
        return True
    if reason_set - {"schema_measure_candidate"}:
        return provenance in {"ai", "deterministic"} or bool(requires_business_confirmation)
    # Lite measure tagging on columns alone — defer to auto-approve/stale off the review queue.
    if reason_set == {"schema_measure_candidate"}:
        return False
    return True


def review_item_is_actionable_pending(item: Dict[str, Any]) -> bool:
    if not item.get("allowed_actions"):
        return False
    return str(item.get("status_label") or "") in _PENDING_REVIEW_LABELS


def _impact_sort_key(item: Dict[str, Any]) -> Tuple[int, str]:
    score = 0
    if item.get("requires_business_confirmation"):
        score += 100
    prov = str(item.get("provenance") or "")
    if prov == "ai":
        score += 50
    elif prov == "deterministic":
        score += 30
    reasons = item.get("review_reasons") or []
    if "schema_measure_candidate" in reasons:
        score += 5
    return (-score, str(item.get("item_id") or item.get("record_key") or ""))


def paginate_review_items(
    items: List[Dict[str, Any]],
    *,
    batch_index: int = 0,
    batch_size: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Slice items for UI batches; full list remains in snapshot."""
    size = resolve_effective_batch_size(batch_size, len(items))
    meta: Dict[str, Any] = {
        "batch_index": 0,
        "batch_size": size,
        "total_items": len(items),
        "total_batches": 1,
        "policy": _batch_policy(),
    }
    if size <= 0 or len(items) <= size:
        return items, meta

    ordered = sorted(items, key=_impact_sort_key)
    total_batches = (len(ordered) + size - 1) // size
    idx = max(0, min(batch_index, total_batches - 1))
    start = idx * size
    end = start + size
    meta.update(
        {
            "batch_index": idx,
            "total_batches": total_batches,
            "batch_size": size,
        }
    )
    return ordered[start:end], meta


async def load_prior_rejection_fingerprints(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> Set[str]:
    """Fingerprints from prior human rejects on this connection (any run)."""
    fingerprints: Set[str] = set()
    for model in (KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule):
        stmt = select(model).where(
            model.company_code == company_code,
            model.connection_id == connection_id,
            or_(
                model.governance_state == GovernanceState.REJECTED.value,
                model.approval_status == ApprovalStatus.REJECTED.value,
            ),
        )
        res = await db.execute(stmt)
        for row in res.scalars().all():
            resolution = safe_json_loads(getattr(row, "resolution_json", None), default={}) or {}
            if isinstance(resolution, dict):
                fp = resolution.get("rejection_fingerprint")
                if fp:
                    fingerprints.add(str(fp))
    return fingerprints


def append_final_review_audit(
    run: Any,
    *,
    actor_id: int,
    event: str,
    details: Dict[str, Any],
) -> None:
    plan = safe_json_loads(getattr(run, "plan_json", None), default={}) or {}
    if not isinstance(plan, dict):
        plan = {}
    audit = plan.get(FINAL_REVIEW_AUDIT_PLAN_KEY)
    if not isinstance(audit, list):
        audit = []
    audit.append(
        {
            "event": event,
            "actor_id": actor_id,
            "at": utcnow().isoformat(),
            **details,
        }
    )
    plan[FINAL_REVIEW_AUDIT_PLAN_KEY] = audit[-50:]
    run.plan_json = safe_json_dumps(plan)


def expand_bulk_reject_submission(
    submission: FinalReviewSubmission,
    review_items: List[Dict[str, Any]],
    *,
    actor_id: int,
    run: Any,
) -> FinalReviewSubmission:
    """
    Server-side reject for pending snapshot rows (no client 4k payload).
    Does not rebuild snapshot or enqueue pipeline segments.
    """
    wants_bulk = submission.bulk_reject_pending or submission.bulk_reject_item_ids
    if not wants_bulk:
        return submission
    if not submission.bulk_reject_confirmed:
        raise ValueError("bulk_reject_confirmed must be true for bulk reject")

    decided_ids = {str(d.item_id) for d in submission.decisions if d.item_id}
    decided_keys = {str(d.record_key) for d in submission.decisions if d.record_key}
    exclude = {str(x) for x in (submission.bulk_reject_exclude_item_ids or [])}

    targets: List[Dict[str, Any]] = []
    id_filter = {str(x) for x in (submission.bulk_reject_item_ids or [])} if submission.bulk_reject_item_ids else None

    for item in review_items:
        item_id = str(item.get("item_id") or "")
        if not review_item_is_actionable_pending(item):
            continue
        if item_id in decided_ids or str(item.get("record_key") or "") in decided_keys:
            continue
        if item_id in exclude:
            continue
        if id_filter is not None and item_id not in id_filter:
            continue
        if submission.bulk_reject_exclude_business_confirmation and item.get("requires_business_confirmation"):
            continue
        targets.append(item)

    if not targets and (submission.bulk_reject_pending or submission.bulk_reject_item_ids):
        logger.info("bulk_reject: no eligible pending items after filters")

    new_decisions = list(submission.decisions)
    for item in targets:
        new_decisions.append(
            FinalReviewDecision(
                item_id=item.get("item_id"),
                record_key=item.get("record_key"),
                action="reject",
            )
        )

    append_final_review_audit(
        run,
        actor_id=actor_id,
        event="bulk_reject_pending",
        details={
            "reason": (submission.bulk_reject_reason or "")[:500],
            "rejected_count": len(targets),
            "exclude_business_confirmation": submission.bulk_reject_exclude_business_confirmation,
            "snapshot_built_at": submission.snapshot_built_at,
        },
    )

    return submission.model_copy(update={"decisions": new_decisions})


def enrich_review_summary(items: List[Dict[str, Any]], summary: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    base = dict(summary or {})
    explicit = 0
    for item in items:
        prov = str(item.get("provenance") or "")
        if item.get("requires_business_confirmation") or prov in {"ai", "deterministic"}:
            if review_item_is_actionable_pending(item):
                explicit += 1
    base["explicit_required_estimate"] = explicit
    base["surface_mode"] = _surface_mode()
    return base
