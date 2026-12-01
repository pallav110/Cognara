"""
Governed Review Service for the KB Pipeline.

Manages final review item collection, complete decision set validation,
edit patch re-validation (reopening Gate 2 if edit introduces ambiguity),
and updating approval/governance state.
"""

from typing import Any, Awaitable, Callable, Dict, List, Optional, Set
import asyncio
import logging
import re
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    KBHitlQueue,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
)
from knowledge_base.governance.constants import (
    ApprovalStatus,
    ClaimSourceKind,
    Gate,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.governance.answer_normalizer import (
    AnswerNormalizationError,
    normalize_review_patch_if_needed,
)
from knowledge_base.governance.run_service import lock_scoped_run, transition_locked
from knowledge_base.governance.claim_service import bulk_upsert_claims, upsert_claim
from knowledge_base.governance.relationship_validator import validate_relationship_candidate
from knowledge_base.governance.relationship_flags import (
    extract_flags,
    is_non_overridable,
    merge_flags_into_validation_payload,
)
from knowledge_base.governance.expression_validator import (
    ExpressionValidationStatus,
    validate_metric_expression,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.utils import (
    canonical_json,
    generate_claim_id,
    resolve_entity_record_key,
    safe_json_dumps,
    safe_json_loads,
    utcnow,
)
from knowledge_base.governance.rule_field_mapping import build_rule_proposed_fields
from knowledge_base.hitl.schemas import FinalReviewDecision, FinalReviewSubmission
from knowledge_base.kb_logger import get_existing_kb_run_log, log_field_samples
from knowledge_base.governance.record_field_contract import audit_orm_rows
from knowledge_base.governance.metric_contract import (
    autofill_metric_contract_fields,
    validate_metric_contract,
)
from knowledge_base.governance.rule_validation import (
    rule_is_review_ready,
    validate_semantic_rule_contract,
)
from knowledge_base.governance.final_review_surface import (
    compute_suggestion_fingerprint,
    entity_should_surface_for_review,
    expand_bulk_reject_submission,
    load_prior_rejection_fingerprints,
    should_include_entity_in_final_review_snapshot,
    should_include_rule_in_final_review_snapshot,
)

logger = logging.getLogger(__name__)

FINAL_REVIEW_SNAPSHOT_KEY = "final_review_snapshot"


def _plan_dict_from_run(run: Any) -> Dict[str, Any]:
    plan = safe_json_loads(getattr(run, "plan_json", None), default={}) or {}
    return plan if isinstance(plan, dict) else {}


def load_final_review_snapshot(run: Any) -> Optional[Dict[str, Any]]:
    """Return persisted Final Review payload if present and well-formed."""
    snap = _plan_dict_from_run(run).get(FINAL_REVIEW_SNAPSHOT_KEY)
    if not isinstance(snap, dict):
        return None
    if "items" not in snap:
        snap = {**snap, "items": []}
    elif not isinstance(snap.get("items"), list):
        return None
    return snap


def persist_final_review_snapshot(
    run: Any,
    *,
    items: List[Dict[str, Any]],
    summary: Dict[str, Any],
    status: str = "ready",
    fingerprint: Optional[str] = None,
    error: Optional[str] = None,
    display_rewrite: Optional[Dict[str, Any]] = None,
    preserve_display_rewrite: bool = False,
) -> None:
    """Store Final Review UI payload on the run plan (survives until clear / new run)."""
    plan = _plan_dict_from_run(run)
    existing = plan.get(FINAL_REVIEW_SNAPSHOT_KEY) if isinstance(plan.get(FINAL_REVIEW_SNAPSHOT_KEY), dict) else {}
    payload: Dict[str, Any] = {
        "status": status,
        "built_at": utcnow().isoformat(),
        "items": items,
        "summary": summary,
        "count": len(items),
        "updated_at": utcnow().isoformat(),
    }
    if fingerprint:
        payload["fingerprint"] = fingerprint
    if error:
        payload["error"] = error[:500]
    if display_rewrite is not None:
        payload["display_rewrite"] = display_rewrite
    elif preserve_display_rewrite and isinstance(existing.get("display_rewrite"), dict):
        payload["display_rewrite"] = existing["display_rewrite"]
    if str(status) == "ready":
        payload.pop("build_progress", None)
    elif isinstance(existing.get("build_progress"), dict):
        payload["build_progress"] = existing["build_progress"]
    payload["record_keys"] = sorted(
        str(item.get("record_key"))
        for item in items
        if item.get("record_key")
    )
    plan[FINAL_REVIEW_SNAPSHOT_KEY] = payload
    run.plan_json = safe_json_dumps(plan)


def _auto_resolve_row_skipped_from_human_queue(
    obj: Any,
    record_kind: str,
    *,
    requires_business_confirmation: bool,
) -> None:
    """Rows omitted from the human snapshot still must leave pending_approval before publish."""
    from knowledge_base.governance.measure_columns import entity_is_measure_like

    if record_kind == "entity":
        if entity_is_measure_like(obj):
            obj.governance_state = GovernanceState.APPROVED.value
            obj.approval_status = ApprovalStatus.APPROVED.value
        else:
            obj.governance_state = GovernanceState.STALE.value
            obj.approval_status = ApprovalStatus.STALE.value
        return
    if record_kind == "rule":
        if getattr(obj, "rule_type", None) == "metric" and not requires_business_confirmation:
            obj.governance_state = GovernanceState.APPROVED.value
            obj.approval_status = ApprovalStatus.APPROVED.value
        else:
            obj.governance_state = GovernanceState.STALE.value
            obj.approval_status = ApprovalStatus.STALE.value


def clear_final_review_snapshot(run: Any) -> None:
    plan = _plan_dict_from_run(run)
    if FINAL_REVIEW_SNAPSHOT_KEY not in plan:
        return
    plan.pop(FINAL_REVIEW_SNAPSHOT_KEY, None)
    run.plan_json = safe_json_dumps(plan)


async def live_review_record_keys(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> set[str]:
    """Record keys currently eligible for final review (no display rewrite)."""
    fresh = await build_review_items(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        rewrite_display=False,
    )
    return {
        str(item.get("record_key"))
        for item in fresh
        if item.get("record_key")
    }


async def final_review_snapshot_is_stale(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    cached_items: List[Dict[str, Any]],
    cached_record_keys: Optional[List[str]] = None,
) -> bool:
    """True when live review-ready rows differ from a persisted GET snapshot."""
    if cached_record_keys:
        cached_keys = {str(k) for k in cached_record_keys if k}
    else:
        cached_keys = {
            str(item.get("record_key"))
            for item in cached_items
            if item.get("record_key")
        }
    fresh_keys = await live_review_record_keys(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )
    return cached_keys != fresh_keys


_TECHNICAL_DISPLAY = re.compile(
    r"(?:\b(?:select|from|where|join|group\s+by|nullif|ifnull)\b|"
    r"\b[a-zA-Z_][\w]*\.[a-zA-Z_][\w]*\b|"
    r"\b[a-zA-Z]+_[a-zA-Z0-9_]+\b|->|=>|=)",
    re.IGNORECASE,
)


def _business_name(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    if not text or text.startswith(("rule:", "rel_", "entity:")):
        return fallback
    text = text.rsplit(".", 1)[-1].replace("_", " ").replace("-", " ")
    return " ".join(text.split()).strip().capitalize() or fallback


def _business_text(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return fallback if not text or _TECHNICAL_DISPLAY.search(text) else text


def _rule_review_summary(rule: Any, rule_name: str, proposed_fields: Dict[str, Any]) -> str:
    """Per-metric summary when raw description is empty or too technical (issue 6)."""
    for candidate in (
        proposed_fields.get("description"),
        proposed_fields.get("business_context"),
        getattr(rule, "description", None),
        getattr(rule, "business_context", None),
    ):
        cleaned = _business_text(candidate, "")
        if cleaned:
            return cleaned
    agg = str(getattr(rule, "aggregation", None) or proposed_fields.get("aggregation") or "").strip()
    base = _business_name(
        proposed_fields.get("base_entity") or getattr(rule, "base_entity", None),
        "",
    )
    grain = _business_name(
        proposed_fields.get("entity_grain") or getattr(rule, "entity_grain", None),
        "",
    )
    parts: List[str] = []
    if agg and base:
        parts.append(f"{rule_name} is the {agg.lower()} of {base.lower()}.")
    elif base:
        parts.append(f"{rule_name} measures activity at the {base.lower()} level.")
    else:
        parts.append(f"Review how {rule_name.lower()} should be defined for reporting.")
    if grain:
        parts.append(f"Grain: one value per {grain.lower()}.")
    time_basis = _business_name(
        proposed_fields.get("time_basis") or getattr(rule, "time_basis", None),
        "",
    )
    if time_basis:
        parts.append(f"Time basis: {time_basis.lower()}.")
    return " ".join(parts)


def business_safe_review_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Public Final Review row. Keep submit keys; drop technical evidence blobs."""
    safe = {
        "item_id": item.get("item_id"),
        "record_key": item.get("record_key"),
        "domain": item.get("domain"),
        "record_kind": item.get("record_kind"),
        "review_reasons": item.get("review_reasons") or [],
        "previous_version": item.get("previous_version"),
        "proposed_fields": item.get("proposed_fields") or {},
        "display": item.get("display") or {},
        "authority_view": item.get("authority_view") or {},
        "allowed_actions": item.get("allowed_actions") or [],
        "status_label": item.get("status_label"),
        "provenance": item.get("provenance") or "ddl",
    }
    # FE gap-check / Approve gating — keep server truth on the wire.
    if "metric_contract_gaps" in item:
        safe["metric_contract_gaps"] = item.get("metric_contract_gaps") or []
    if "approve_blocked" in item:
        safe["approve_blocked"] = bool(item.get("approve_blocked"))
    if "requires_business_confirmation" in item:
        safe["requires_business_confirmation"] = bool(item.get("requires_business_confirmation"))
    return safe


def business_safe_review_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [business_safe_review_item(item) for item in items]


def _review_ready_rule(rule: Any) -> bool:
    if rule.governance_state in {
        GovernanceState.REJECTED.value,
        GovernanceState.PENDING_CLARIFICATION.value,
    } or rule.approval_status == ApprovalStatus.REJECTED.value:
        return False
    # Parked rows (pending_review_manual) still belong here for every rule type.
    # Submit requires an explicit decision; hiding metrics, flows, KPIs,
    # filters, or derived logic made final review impossible to finish.
    if (
        getattr(rule, "rule_type", None) == "metric"
        or rule.governance_state == GovernanceState.PENDING_REVIEW_MANUAL.value
    ):
        return True
    # Organization-owned definitions must be shown even while their contract is
    # incomplete.  The review payload exposes the missing fields and blocks an
    # approve action; hiding them here made Agent 7/10 proposals — and the same
    # class of flow_state / role_semantics / glossary proposals — impossible to
    # reject or repair, while submit still required an explicit decision.
    if getattr(rule, "rule_type", None) in {
        "kpi",
        "kpi_target",
        "business_rule",
        "flow_state",
        "role_semantics",
        "glossary",
    }:
        return True
    if not rule_is_review_ready(rule):
        return False
    return True


def _review_ready_relationship(relationship: Any) -> bool:
    if relationship.governance_state in {
        GovernanceState.REJECTED.value,
        GovernanceState.PENDING_CLARIFICATION.value,
    } or relationship.approval_status == ApprovalStatus.REJECTED.value:
        return False
    validation = safe_json_loads(relationship.validation_json, default={}) or {}
    flags = extract_flags(validation) if isinstance(validation, dict) else None
    status = str(validation.get("status") or "").lower() if isinstance(validation, dict) else ""
    return bool(
        flags
        and flags.structural_valid
        and flags.semantic_valid
        and not is_non_overridable(validation.get("finding_code"), status)
    )


ENTITY_EDIT_FIELDS = {
    "business_name", "business_description", "approved_description",
    "is_primary_key", "is_sensitive",
}
RELATIONSHIP_EDIT_FIELDS = {
    "left_table", "left_column", "right_table", "right_column",
    "relationship_type", "join_type", "join_sql", "origin", "companion_predicates",
}
RULE_EDIT_FIELDS = {
    "rule_name", "description", "target_table", "target_column",
    "business_context", "formula_sql", "corrected_formula_sql",
    "aggregation", "null_handling", "synonyms", "base_entity",
    "entity_grain", "valid_dimensions", "default_filters", "exclusions",
    "time_field", "time_basis", "currency", "unit", "duplicate_handling",
    "definition_owner", "validation_cases", "evidence_ids",
}
RULE_JSON_EDIT_FIELDS = {
    "synonyms": "synonyms_json",
    "valid_dimensions": "valid_dimensions_json",
    "default_filters": "default_filters_json",
    "exclusions": "exclusions_json",
    "validation_cases": "validation_cases_json",
    "evidence_ids": "source_claim_ids_json",
}


class ReviewValidationError(Exception):
    """Raised when a final review submission fails validation (e.g. incomplete decisions, invalid edit)."""

    def __init__(self, message: str, *, code: str = "validation_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class ReviewConflictError(Exception):
    """Raised when final review cannot be performed (e.g. wrong run state, pending clarification items)."""
    pass


def _semantic_snapshot(obj: Any) -> Dict[str, Any]:
    """Stable governed fields used for prior-version comparison."""
    if isinstance(obj, KBKnowledgeEntity):
        return {
            "entity_type": obj.entity_type,
            "table_name": obj.table_name,
            "column_name": obj.column_name,
            "business_name": obj.business_name,
            "business_description": obj.business_description,
            "approved_description": obj.approved_description,
            "is_primary_key": bool(obj.is_primary_key),
            "is_sensitive": bool(obj.is_sensitive),
        }
    if isinstance(obj, KBKnowledgeRelationship):
        return {
            "left_table": obj.left_table,
            "left_column": obj.left_column,
            "right_table": obj.right_table,
            "right_column": obj.right_column,
            "relationship_type": obj.relationship_type,
            "join_type": obj.join_type,
            "join_sql": obj.join_sql,
            "relationship_semantics": safe_json_loads(obj.relationship_semantics_json, default={}),
        }
    if isinstance(obj, KBKnowledgeRule):
        snapshot = {
            "rule_type": obj.rule_type,
            "rule_name": obj.rule_name,
            "description": obj.description,
            "target_table": obj.target_table,
            "target_column": obj.target_column,
            "formula_sql": obj.formula_sql,
            "aggregation": obj.aggregation,
            "null_handling": obj.null_handling,
            "business_context": obj.business_context,
        }
        if obj.rule_type == "metric":
            snapshot.update({
                "synonyms": safe_json_loads(obj.synonyms_json, default=None),
                "base_entity": obj.base_entity,
                "entity_grain": obj.entity_grain,
                "valid_dimensions": safe_json_loads(obj.valid_dimensions_json, default=None),
                "default_filters": safe_json_loads(obj.default_filters_json, default=None),
                "exclusions": safe_json_loads(obj.exclusions_json, default=None),
                "time_field": obj.time_field,
                "time_basis": obj.time_basis,
                "currency": obj.currency,
                "unit": obj.unit,
                "duplicate_handling": obj.duplicate_handling,
                "definition_owner": obj.definition_owner,
                "validation_cases": safe_json_loads(obj.validation_cases_json, default=None),
                "evidence_ids": safe_json_loads(obj.source_claim_ids_json, default=None),
            })
        return snapshot
    return {}


def _changed_fields(current: Any, prior: Any | None) -> List[str]:
    if prior is None:
        return sorted(_semantic_snapshot(current))
    current_fields = _semantic_snapshot(current)
    prior_fields = _semantic_snapshot(prior)
    return sorted(
        key
        for key in set(current_fields) | set(prior_fields)
        if canonical_json(current_fields.get(key)) != canonical_json(prior_fields.get(key))
    )


def _has_source_ai_conflict(entity: KBKnowledgeEntity) -> bool:
    validation = safe_json_loads(entity.validation_json, default={}) or {}
    evidence = safe_json_loads(entity.evidence_json, default={}) or {}
    return bool(
        (isinstance(validation, dict) and validation.get("source_ai_conflict"))
        or (isinstance(evidence, dict) and evidence.get("source_ai_conflict"))
    )


def _has_identity_grain_proposal(entity: KBKnowledgeEntity) -> bool:
    if entity.entity_type != "table":
        return False
    evidence = safe_json_loads(entity.evidence_json, default={}) or {}
    technical = evidence.get("technical_understanding") if isinstance(evidence, dict) else {}
    identity = technical.get("entity_identity_proposal") if isinstance(technical, dict) else {}
    if not isinstance(identity, dict):
        return False
    return bool(
        identity.get("candidate_grain")
        or identity.get("key_columns")
        or identity.get("candidate_key_columns")
    )


#: Provenance tags used on review items so reviewers can tell deterministic
#: (regex/rule-derived) knowledge apart from AI-suggested knowledge and raw
#: DDL facts.  Only ``ddl`` records are auto-approved; ``deterministic`` and
#: ``ai`` records always pass through the human gate.
_PROVENANCE_AI_DESCRIPTION_SOURCES = {"ai_proposal", "llm_hypothesis"}


def _entity_provenance(obj: KBKnowledgeEntity) -> str:
    """ddl | deterministic | ai for a staged entity (table/column) proposal."""
    if _has_source_ai_conflict(obj):
        return "ai"
    desc_source = str(getattr(obj, "description_source", "") or "").strip().lower()
    if desc_source in _PROVENANCE_AI_DESCRIPTION_SOURCES:
        return "ai"
    evidence = safe_json_loads(getattr(obj, "evidence_json", None), default={}) or {}
    if not isinstance(evidence, dict):
        evidence = {}
    # Measure-column classification is a Lite-LLM proposal, not a pure DDL
    # fact — it stays in final review as an AI suggestion unless it was derived
    # purely from the physical data type.
    from knowledge_base.governance.measure_columns import entity_is_measure_like

    if entity_is_measure_like(obj):
        classification = evidence.get("schema_measure_classification")
        measure_source = (
            str((classification or {}).get("source") or "").lower()
            if isinstance(classification, dict)
            else ""
        )
        return "ai" if measure_source in {"llm_lite", "llm", "ai"} else "deterministic"
    structured = evidence.get("structureddata") if isinstance(evidence.get("structureddata"), dict) else {}
    annotations = structured.get("annotations") if isinstance(structured.get("annotations"), dict) else {}
    semantic_claim = bool(
        structured.get("semanticname")
        or structured.get("businessname")
        or structured.get("semanticlabel")
        or annotations.get("semanticname")
        or annotations.get("semanticlabel")
    )
    pk_source = str(getattr(obj, "pk_source", "") or "").strip().lower()
    deterministic = bool(
        semantic_claim
        or (structured.get("entitytype") not in (None, "", "GenericTable"))
        or structured.get("iscruft")
        or pk_source in {"inferred", "composite"}
        or bool(getattr(obj, "is_sensitive", False))
        or _has_identity_grain_proposal(obj)
    )
    return "deterministic" if deterministic else "ddl"


def _relationship_provenance(obj: KBKnowledgeRelationship) -> str:
    """ddl (declared FK) | deterministic (heuristic/document) | ai (LLM parser)."""
    evidence = safe_json_loads(getattr(obj, "evidence_json", None), default={}) or {}
    if not isinstance(evidence, dict):
        evidence = {}
    origin = str(evidence.get("origin") or "").strip().lower()
    if origin == "ddl":
        return "ddl"
    if origin in {"llmparser", "ai"}:
        return "ai"
    return "deterministic"


def _rule_provenance(obj: KBKnowledgeRule) -> str:
    """ddl (physical COUNT(*) baseline) | ai (business definitions from agents)."""
    evidence = safe_json_loads(getattr(obj, "evidence_json", None), default={}) or {}
    if isinstance(evidence, dict) and str(evidence.get("inference_source") or "") == "schema_baseline_count":
        return "ddl"
    return "ai"


def _record_provenance(obj: Any) -> str:
    """Provenance tag for a staged entity/relationship/rule proposal."""
    if isinstance(obj, KBKnowledgeRelationship):
        return _relationship_provenance(obj)
    if isinstance(obj, KBKnowledgeRule):
        return _rule_provenance(obj)
    return _entity_provenance(obj)


async def _collect_run_record_keys(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> Set[str]:
    """Lightweight prefetch of record_keys for this run (no row locks)."""
    keys: Set[str] = set()
    for model in (KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule):
        result = await db.execute(
            select(model.record_key).where(
                model.company_code == company_code,
                model.connection_id == connection_id,
                model.run_id == run_id,
            )
        )
        for rk in result.scalars().all():
            if rk:
                keys.add(str(rk))
    return keys


async def _load_prior_approved_maps(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    record_keys: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    maps: Dict[str, Dict[str, Any]] = {"entity": {}, "relationship": {}, "rule": {}}
    scoped_keys: Optional[List[str]] = None
    if record_keys:
        scoped_keys = sorted({str(k) for k in record_keys if k})
        if not scoped_keys:
            return maps
    for kind, model in (
        ("entity", KBKnowledgeEntity),
        ("relationship", KBKnowledgeRelationship),
        ("rule", KBKnowledgeRule),
    ):
        base = (
            model.company_code == company_code,
            model.connection_id == connection_id,
            model.run_id != run_id,
            model.is_current == 1,
            model.approval_status == ApprovalStatus.APPROVED.value,
        )
        if scoped_keys is None:
            result = await db.execute(select(model).where(*base))
            maps[kind] = {row.record_key: row for row in result.scalars().all() if row.record_key}
            continue
        for offset in range(0, len(scoped_keys), 500):
            chunk = scoped_keys[offset : offset + 500]
            result = await db.execute(select(model).where(*base, model.record_key.in_(chunk)))
            for row in result.scalars().all():
                if row.record_key:
                    maps[kind][row.record_key] = row
    return maps


def _review_reasons(obj: Any, prior: Any | None, changed: List[str]) -> List[str]:
    reasons: List[str] = []
    if prior is None:
        reasons.append("new_record")
    elif changed:
        reasons.append("changed_since_approved")
    if isinstance(obj, KBKnowledgeRelationship) and (prior is None or changed):
        reasons.append("relationship_changed")
    elif isinstance(obj, KBKnowledgeEntity):
        if (prior is None or changed) and _has_identity_grain_proposal(obj):
            reasons.append("entity_identity_or_grain")
        if bool(obj.is_sensitive) or (prior and bool(obj.is_sensitive) != bool(prior.is_sensitive)):
            reasons.append("sensitivity_classification")
        if _has_source_ai_conflict(obj):
            reasons.append("source_ai_conflict")
        # Lite-classified measure/status columns must stay reviewable / promotable
        from knowledge_base.governance.measure_columns import entity_is_measure_like
        if entity_is_measure_like(obj):
            reasons.append("schema_measure_candidate")
    elif isinstance(obj, KBKnowledgeRule) and (prior is None or changed):
        reasons.append({
            "metric": "metric_definition",
            "kpi_target": "kpi_definition",
            "kpi": "kpi_definition",
            "business_rule": "business_rule",
            "glossary": "glossary_term",
        }.get(obj.rule_type, "business_rule"))
    reasons = list(dict.fromkeys(reasons))
    return [] if reasons == ["new_record"] else reasons


def _requires_business_confirmation(obj: Any, reasons: List[str]) -> bool:
    """Whether this proposal changes organization-owned BI meaning.

    The final review is deliberately compact: technical schema observations can
    be accepted as candidates in bulk, while definitions that decide how a
    business is measured must receive an explicit owner decision.  This keeps
    a KB run from becoming a questionnaire without allowing an LLM to silently
    define revenue, lifecycle logic, or a company-specific KPI.
    """
    if isinstance(obj, KBKnowledgeRule):
        if obj.rule_type in {"kpi", "kpi_target", "business_rule", "flow_state", "role_semantics", "glossary"}:
            return True
        if obj.rule_type == "metric":
            evidence = safe_json_loads(getattr(obj, "evidence_json", None), default={}) or {}
            source = str(evidence.get("inference_source") or "") if isinstance(evidence, dict) else ""
            # COUNT(*) is a labelled physical-record baseline, never a claim
            # about a business outcome. All other metrics need confirmation.
            return source != "schema_baseline_count"
    if isinstance(obj, KBKnowledgeEntity):
        return bool({"entity_identity_or_grain", "source_ai_conflict"} & set(reasons))
    # A relationship that passed deterministic structural and semantic checks
    # is a technical schema fact. Ambiguous relationships are stopped earlier
    # at Gate 1 and never reach this review.
    return False


async def has_unresolved_blockers(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> bool:
    """
    Check if any staged items or queue items have pending clarification status or blocking questions.
    """
    # 1. Check HITL Queue
    stmt_q = select(KBHitlQueue).where(
        KBHitlQueue.company_code == company_code,
        KBHitlQueue.connection_id == connection_id,
        KBHitlQueue.run_id == run_id,
        KBHitlQueue.status == "pending",
        KBHitlQueue.blocking == 1,
    )
    res_q = await db.execute(stmt_q)
    if res_q.scalars().first() is not None:
        return True

    # 2. Check Entities
    stmt_e = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
        KBKnowledgeEntity.governance_state == GovernanceState.PENDING_CLARIFICATION.value,
    )
    res_e = await db.execute(stmt_e)
    if res_e.scalars().first() is not None:
        return True

    # 3. Check Relationships
    stmt_r = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        KBKnowledgeRelationship.run_id == run_id,
        KBKnowledgeRelationship.governance_state == GovernanceState.PENDING_CLARIFICATION.value,
    )
    res_r = await db.execute(stmt_r)
    if res_r.scalars().first() is not None:
        return True

    # 4. Check Rules
    stmt_ru = select(KBKnowledgeRule).where(
        KBKnowledgeRule.company_code == company_code,
        KBKnowledgeRule.connection_id == connection_id,
        KBKnowledgeRule.run_id == run_id,
        KBKnowledgeRule.governance_state == GovernanceState.PENDING_CLARIFICATION.value,
    )
    res_ru = await db.execute(stmt_ru)
    if res_ru.scalars().first() is not None:
        return True

    return False


async def build_review_items(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    rewrite_display: bool = False,
    progress_callback: Optional[Any] = None,
    build_stats: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Collect only review-ready entities, relationships, and business definitions.
    Rejected or unresolved records remain internal and never reach this UI payload.
    """
    items: List[Dict[str, Any]] = []
    run_keys = await _collect_run_record_keys(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )
    prior_maps = await _load_prior_approved_maps(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_keys=run_keys,
    )
    prior_reject_fps = await load_prior_rejection_fingerprints(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )

    # Final Review contains passed proposals only; ambiguity belongs at a HITL gate.
    stmt_e = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
        KBKnowledgeEntity.governance_state != GovernanceState.PENDING_CLARIFICATION.value,
        KBKnowledgeEntity.governance_state != GovernanceState.REJECTED.value,
        KBKnowledgeEntity.approval_status != ApprovalStatus.REJECTED.value,
    )
    res_e = await db.execute(stmt_e)
    entities = res_e.scalars().all()

    stmt_ru = select(KBKnowledgeRule).where(
        KBKnowledgeRule.company_code == company_code,
        KBKnowledgeRule.connection_id == connection_id,
        KBKnowledgeRule.run_id == run_id,
        KBKnowledgeRule.governance_state != GovernanceState.PENDING_CLARIFICATION.value,
    )
    res_ru = await db.execute(stmt_ru)
    rules_all = res_ru.scalars().all()
    rules_for_build = [rule for rule in rules_all if _review_ready_rule(rule)]
    progress_total = len(entities) + len(rules_for_build)
    progress_done = 0
    auto_resolved_skipped = 0

    async def _report_progress(phase: str) -> None:
        nonlocal progress_done
        progress_done += 1
        if progress_callback and progress_total > 0:
            result = progress_callback(progress_done, progress_total, phase)
            if asyncio.iscoroutine(result):
                await result

    for ent in entities:
        is_rejected = False
        old_key = ent.record_key
        canon_key = _align_entity_record_key_on_row(ent)
        prior = prior_maps["entity"].get(canon_key) or prior_maps["entity"].get(old_key)
        changed = _changed_fields(ent, prior)
        review_reasons = ["rejected_audit"] if is_rejected else _review_reasons(ent, prior, changed)
        if not review_reasons:
            await _report_progress("entities")
            continue
        provenance = _record_provenance(ent)
        requires_bc = _requires_business_confirmation(ent, review_reasons)
        if not should_include_entity_in_final_review_snapshot(
            ent,
            review_reasons=review_reasons,
            provenance=provenance,
            requires_business_confirmation=requires_bc,
        ):
            auto_resolved_skipped += 1
            await _report_progress("entities")
            continue
        fp = compute_suggestion_fingerprint(
            record_key=canon_key,
            review_reasons=review_reasons,
            provenance=provenance,
            proposed_fields={
                "business_name": ent.business_name,
                "business_description": ent.business_description,
            },
        )
        if fp in prior_reject_fps:
            await _report_progress("entities")
            continue
        entity_name = _business_name(ent.business_name or ent.table_name, "Business entity")
        entity_description = _business_text(
            ent.business_description or ent.ai_proposed_description or ent.source_description,
            f"Defines what a {entity_name.lower()} represents in your business.",
        )
        items.append({
            "item_id": f"item_entity_{ent.id}",
            "record_key": canon_key,
            "domain": "entity",
            "record_kind": "entity",
            "review_reasons": review_reasons,
            "changed_fields": changed,
            "previous_version": getattr(prior, "version", None),
            "proposed_fields": {
                "business_name": ent.business_name,
                "business_description": ent.business_description,
                "approved_description": ent.approved_description,
                "is_sensitive": bool(ent.is_sensitive),
            },
            "display": {
                "title": entity_name,
                "summary": entity_description,
                "kind": "Business concept",
            },
            "authority_view": {
                "source_fact": _business_text(ent.source_description, "No verified business description is available."),
                "ai_proposal": _business_text(ent.ai_proposed_description, entity_description),
                "approved_value": _business_text(ent.approved_description, "Not approved yet."),
            },
            "evidence_claims": safe_json_loads(ent.evidence_json, default=[]),
            "validation": safe_json_loads(ent.validation_json, default={}),
            "resolution_history": safe_json_loads(ent.resolution_json, default={}),
            "allowed_actions": [] if is_rejected else ["approve", "edit", "reject"],
            "status_label": ent.governance_state or ent.approval_status,
            "provenance": provenance,
            "requires_business_confirmation": requires_bc,
            "suggestion_fingerprint": fp,
        })
        await _report_progress("entities")

    # Relationship validation is deterministic; unsafe candidates are not review choices.
    stmt_r = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        KBKnowledgeRelationship.run_id == run_id,
        KBKnowledgeRelationship.governance_state != GovernanceState.PENDING_CLARIFICATION.value,
        KBKnowledgeRelationship.governance_state != GovernanceState.REJECTED.value,
        KBKnowledgeRelationship.approval_status != ApprovalStatus.REJECTED.value,
    )
    res_r = await db.execute(stmt_r)
    relationships = res_r.scalars().all()
    for rel in relationships:
        is_rejected = False
        prior = prior_maps["relationship"].get(rel.record_key)
        changed = _changed_fields(rel, prior)
        review_reasons = ["rejected_audit"] if is_rejected else _review_reasons(rel, prior, changed)
        if not review_reasons:
            continue
        validation = safe_json_loads(rel.validation_json, default={}) or {}
        safe_to_approve = _review_ready_relationship(rel)
        parked_manual = rel.governance_state == GovernanceState.PENDING_REVIEW_MANUAL.value
        # Unsafe candidates stay hidden, except parked manual relationships.
        # Submit still demands a decision for those, so the UI must show them.
        if not safe_to_approve and not parked_manual:
            continue
        left_name = _business_name(rel.left_table, "One business record")
        right_name = _business_name(rel.right_table, "another business record")
        relationship_summary = f"{left_name} records are related to {right_name.lower()} records."
        evidence_claims = safe_json_loads(rel.evidence_json, default=[])
        has_verified_evidence = bool(evidence_claims) or bool(
            safe_json_loads(getattr(rel, "source_claim_ids_json", None), default=[])
        )
        items.append({
            "item_id": f"item_relationship_{rel.id}",
            "record_key": rel.record_key,
            "domain": "relationship",
            "record_kind": "relationship",
            "review_reasons": review_reasons,
            "changed_fields": changed,
            "previous_version": getattr(prior, "version", None),
            "proposed_fields": {
                "relationship": relationship_summary,
            },
            "display": {
                "title": f"{left_name} and {right_name}",
                "summary": relationship_summary,
                "kind": "Business relationship",
            },
            "evidence_claims": evidence_claims,
            "authority_view": {
                "source_fact": (
                    "Verified evidence supports a relationship between these business records."
                    if has_verified_evidence
                    else "No verified business evidence is available."
                ),
                "ai_proposal": relationship_summary,
                "approved_value": (
                    relationship_summary
                    if rel.approval_status == ApprovalStatus.APPROVED.value
                    else ("A previous approved relationship exists." if prior else "Not approved yet.")
                ),
                "previous_approved_value": "A previous approved relationship exists." if prior else None,
            },
            "validation": validation,
            "resolution_history": safe_json_loads(rel.resolution_json, default={}),
            "allowed_actions": (
                [] if is_rejected
                else (["approve", "edit", "reject"] if safe_to_approve else ["edit", "reject"])
            ),
            "status_label": rel.governance_state or rel.approval_status,
            "provenance": _record_provenance(rel),
            "requires_business_confirmation": _requires_business_confirmation(rel, review_reasons),
        })

    for rule in rules_for_build:
        is_rejected = False
        prior = prior_maps["rule"].get(rule.record_key)
        changed = _changed_fields(rule, prior)
        review_reasons = ["rejected_audit"] if is_rejected else _review_reasons(rule, prior, changed)
        if not review_reasons:
            await _report_progress("rules")
            continue
        proposed_fields = build_rule_proposed_fields(
            rule_type=rule.rule_type or "rule",
            rule_name=rule.rule_name,
            description=rule.description,
            target_table=rule.target_table,
            target_column=rule.target_column,
            formula_sql=rule.formula_sql,
            aggregation=rule.aggregation,
            null_handling=rule.null_handling,
            business_context=rule.business_context,
            dependency_keys=safe_json_loads(rule.dependency_keys_json, default=[]),
            evidence=safe_json_loads(rule.evidence_json, default={}),
        )
        if rule.rule_type == "metric":
            proposed_fields.update({
                "synonyms": safe_json_loads(rule.synonyms_json, default=[]),
                "base_entity": rule.base_entity,
                "entity_grain": rule.entity_grain,
                "valid_dimensions": safe_json_loads(rule.valid_dimensions_json, default=[]),
                "default_filters": safe_json_loads(rule.default_filters_json, default=[]),
                "exclusions": safe_json_loads(rule.exclusions_json, default=[]),
                "time_field": rule.time_field,
                "time_basis": rule.time_basis,
                "currency": rule.currency,
                "unit": rule.unit,
                "duplicate_handling": rule.duplicate_handling,
                "definition_owner": rule.definition_owner,
                "validation_cases": safe_json_loads(rule.validation_cases_json, default=[]),
                "evidence_ids": safe_json_loads(rule.source_claim_ids_json, default=[]),
                "approval_status": rule.approval_status,
                "version": rule.version,
            })
        rule_name = _business_name(rule.rule_name, "Business definition")
        rule_description = _rule_review_summary(rule, rule_name, proposed_fields)
        business_fields = {
            "name": rule_name,
            "description": rule_description,
        }
        metric_contract_gaps: List[str] = []
        approve_blocked = False
        if rule.rule_type == "metric":
            business_fields.update({
                "synonyms": proposed_fields.get("synonyms", []),
                "formula_sql": rule.formula_sql,
                "aggregation": rule.aggregation,
                "null_handling": rule.null_handling,
                "business_entity": _business_name(proposed_fields.get("base_entity"), "Business records"),
                "business_grain": _business_name(proposed_fields.get("entity_grain"), "One business record"),
                "base_entity": proposed_fields.get("base_entity"),
                "entity_grain": proposed_fields.get("entity_grain"),
                "valid_dimensions": [
                    _business_name(value, "Business dimension")
                    for value in proposed_fields.get("valid_dimensions", [])
                ],
                "time_basis": _business_name(proposed_fields.get("time_basis"), "Business event date"),
                "currency": proposed_fields.get("currency"),
                "unit": proposed_fields.get("unit"),
            })
            contract = validate_metric_contract(rule)
            metric_contract_gaps = list(contract.missing_fields or [])
            from knowledge_base.governance.answer_normalizer import looks_like_sql_formula

            if not rule.formula_sql or not looks_like_sql_formula(str(rule.formula_sql)):
                if "formula_sql" not in metric_contract_gaps:
                    metric_contract_gaps.append("formula_sql")
            approve_blocked = bool(metric_contract_gaps)
        elif rule.rule_type in {"kpi", "kpi_target", "business_rule"}:
            semantic_contract = validate_semantic_rule_contract(rule)
            metric_contract_gaps = list(semantic_contract.missing_fields)
            approve_blocked = not semantic_contract.complete
        elif rule.rule_type in {"flow_state", "role_semantics", "glossary"}:
            # Same compact-review contract as KPI / business_rule: surface the
            # proposal, block approve until validation is accepted.
            if not rule_is_review_ready(rule):
                approve_blocked = True
                metric_contract_gaps = ["validation"]
        elif (
            rule.governance_state == GovernanceState.PENDING_REVIEW_MANUAL.value
            and not rule_is_review_ready(rule)
        ):
            # Parked filters / derived logic / constraints: visible so the owner
            # can reject or edit, but not approvable until validation passes.
            approve_blocked = True
            metric_contract_gaps = ["validation"]
        provenance_rule = _record_provenance(rule)
        requires_bc_rule = _requires_business_confirmation(rule, review_reasons)
        if not should_include_rule_in_final_review_snapshot(
            review_reasons=review_reasons,
            provenance=provenance_rule,
            requires_business_confirmation=requires_bc_rule,
            approve_blocked=approve_blocked,
        ):
            auto_resolved_skipped += 1
            await _report_progress("rules")
            continue
        items.append({
            "item_id": f"item_rule_{rule.id}",
            "record_key": rule.record_key,
            "domain": rule.rule_type,
            "record_kind": "rule",
            "review_reasons": review_reasons,
            "changed_fields": changed,
            "previous_version": getattr(prior, "version", None),
            "proposed_fields": business_fields,
            "metric_contract_gaps": metric_contract_gaps,
            "approve_blocked": approve_blocked,
            "display": {
                "title": rule_name,
                "summary": rule_description,
                "kind": _business_name(rule.rule_type, "Business rule"),
            },
            "authority_view": {
                "source_fact": "Verified business evidence is available." if rule.source_claim_ids_json or rule.evidence_json else "No verified business evidence is available.",
                "ai_proposal": rule_description,
                "approved_value": (
                    rule_description
                    if rule.approval_status == ApprovalStatus.APPROVED.value
                    else (_business_text(getattr(prior, "description", None), "Not approved yet.") if prior else "Not approved yet.")
                ),
                "previous_approved_value": _business_text(getattr(prior, "description", None), "Previously approved business definition.") if prior else None,
            },
            "evidence_claims": safe_json_loads(rule.evidence_json, default=[]),
            "validation": safe_json_loads(rule.validation_json, default={}),
            "resolution_history": safe_json_loads(rule.resolution_json, default={}),
            "allowed_actions": [] if is_rejected else (
                ["edit", "reject"] if approve_blocked else ["approve", "edit", "reject"]
            ),
            "status_label": rule.governance_state or rule.approval_status,
            "provenance": provenance_rule,
            "requires_business_confirmation": requires_bc_rule,
        })
        await _report_progress("rules")

    if build_stats is not None:
        build_stats["auto_resolved_skipped"] = auto_resolved_skipped
        build_stats["human_queue_progress_total"] = progress_total

    try:
        _log_review_field_samples(run_id, items)
    except Exception:
        logger.warning("[KB-FIELD-SAMPLE] final-review sample log error", exc_info=True)

    if rewrite_display:
        from knowledge_base.governance.business_language_service import rewrite_review_displays

        await rewrite_review_displays(items)

    return items


def _log_review_field_samples(run_id: str, items: List[Dict[str, Any]]) -> None:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        kind = str(item.get("domain") or item.get("record_kind") or "unknown")
        fields = item.get("proposed_fields") if isinstance(item.get("proposed_fields"), dict) else {}
        row = dict(fields)
        row["record_key"] = item.get("record_key")
        grouped.setdefault(kind, []).append(row)

    kind_fields = {
        "entity": [
            "entity_type", "table_name", "column_name", "technical_description",
            "source_description", "ai_proposed_description", "business_description",
            "approved_description", "description_source", "description_confidence",
            "approval_status", "version", "evidence_ids", "data_type",
        ],
        "relationship": ["left_table", "left_column", "right_table", "right_column", "join_sql", "join_type", "relationship_type", "reason"],
    }
    rule_fields = [
        "rule_name",
        "description",
        "target_table",
        "target_column",
        "formula_sql",
        "aggregation",
        "null_handling",
        "business_context",
        "stages",
        "sql_hint",
        "sql_fragment",
        "sql_case_when",
        "primary_table",
        "status_column",
    ]
    name_keys = {
        "entity": "table_name",
        "relationship": "join_sql",
    }
    run_log = get_existing_kb_run_log(run_id)
    if run_log:
        run_log.banner("Final-review proposed_fields samples (5 per kind)")
    for kind in sorted(grouped):
        fields = kind_fields.get(kind, rule_fields)
        log_field_samples(
            run_id=run_id,
            kind=f"review.{kind}",
            records=grouped[kind],
            fields=fields,
            name_key=name_keys.get(kind, "rule_name"),
            run_log=run_log,
        )


def _align_entity_record_key_on_row(ent: KBKnowledgeEntity) -> str:
    """Persist canonical record_key on column/table entities (Issue 5)."""
    old_key = ent.record_key
    expected = resolve_entity_record_key(
        ent.entity_type,
        ent.table_name,
        ent.column_name,
        fallback=old_key or "",
    )
    if expected and old_key != expected:
        logger.info(
            "KB_REVIEW_RECORD_KEY_ALIGN entity_id=%s old=%s new=%s",
            ent.id,
            old_key,
            expected,
        )
        ent.record_key = expected
    return ent.record_key or expected


def normalize_review_decisions(
    staged_items: List[Dict[str, Any]],
    decisions: List[FinalReviewDecision],
) -> List[FinalReviewDecision]:
    """
    Resolve decisions by item_id first so truncated record_key from clients cannot block submit.
    """
    by_id = {str(item["item_id"]): item for item in staged_items if item.get("item_id")}
    by_key = {str(item["record_key"]): item for item in staged_items if item.get("record_key")}
    normalized: List[FinalReviewDecision] = []
    for dec in decisions:
        matched = None
        if dec.item_id:
            matched = by_id.get(str(dec.item_id))
        if matched is None and dec.record_key:
            matched = by_key.get(str(dec.record_key))
        if matched:
            normalized.append(
                dec.model_copy(
                    update={
                        "item_id": matched.get("item_id") or dec.item_id,
                        "record_key": matched["record_key"],
                    }
                )
            )
        else:
            normalized.append(dec)
    return normalized


def validate_complete_decision_set(
    staged_items: List[Dict[str, Any]],
    decisions: List[FinalReviewDecision],
    autofill_missing: bool = True,
) -> None:
    """
    Validate that no invalid or duplicate record keys are submitted,
    and auto-default ONLY pure-DDL facts to 'approve'.

    Raw DDL knowledge (provenance 'ddl') may be accepted in bulk so users are
    not forced through one question per column. Deterministic-inferred and
    AI-suggested knowledge (provenance 'deterministic'/'ai') always requires
    an explicit human decision, as does anything that changes organization-
    owned BI meaning (see requires_business_confirmation).
    """
    item_by_key = {item["record_key"]: item for item in staged_items}
    item_by_id = {item["item_id"]: item for item in staged_items}

    pending_labels = (
        GovernanceState.PENDING_APPROVAL.value,
        GovernanceState.PENDING_REVIEW_MANUAL.value,
        ApprovalStatus.PENDING_REVIEW.value,
        "pending_approval",
        "pending_review_manual",
        "pending_review",
    )
    all_pending_keys = {
        item["record_key"] for item in staged_items if item["status_label"] in pending_labels
    }
    ddl_pending_keys = {
        item["record_key"]
        for item in staged_items
        if item["status_label"] in pending_labels and item.get("provenance") == "ddl"
    }
    business_pending_keys = {
        item["record_key"]
        for item in staged_items
        if item.get("requires_business_confirmation", False)
        and item["record_key"] in all_pending_keys
    }
    # All non-DDL pending knowledge (deterministic-inferred or AI-suggested)
    # must carry an explicit reviewer decision.  ``autofill_missing`` is
    # retained for compatible direct callers but never applies to those.
    explicit_required_keys = (all_pending_keys - ddl_pending_keys) | business_pending_keys

    seen_decisions = set()
    decided_keys = set()

    for dec in decisions:
        matched_item = item_by_id.get(dec.item_id or "") or item_by_key.get(dec.record_key or "")
        if not matched_item:
            target_identifier = dec.item_id or dec.record_key
            raise ReviewValidationError(
                f"Unknown item '{target_identifier}' in review submission",
                code="unknown_item",
            )

        rec_key = matched_item["record_key"]
        if rec_key in seen_decisions:
            raise ReviewValidationError(f"Duplicate review decision for record_key '{rec_key}'")

        seen_decisions.add(rec_key)
        decided_keys.add(rec_key)

    missing_explicit = explicit_required_keys - decided_keys
    if missing_explicit:
        # Never apply to deterministic/AI knowledge or organization-owned
        # definitions.  Those are the small, high-impact sets this policy
        # deliberately requires a human to decide.
        raise ReviewValidationError(
            f"Incomplete review submission: missing explicit decisions for pending items "
            f"that require human review: {sorted(list(missing_explicit))}",
            code="incomplete_decisions",
        )

    # Preserve the one-click review experience for the pure-DDL remainder.
    # These rows are recorded as explicit approval decisions for auditability,
    # but the UI only needs to ask the user about the human-review set.
    if autofill_missing:
        for key in sorted(ddl_pending_keys - decided_keys):
            decisions.append(FinalReviewDecision(record_key=key, action="approve"))


def _prevalidate_decision(
    catalog: SchemaCatalog,
    item_info: Dict[str, Any],
    decision: FinalReviewDecision,
) -> Dict[str, Any]:
    """
    Pre-validate a final review decision without mutating any database models.
    Returns dict with prevalidation metadata (e.g. reopen_gate flag, val_result).
    Raises ReviewValidationError if the decision is invalid.
    """
    db_obj = item_info["obj"]
    record_key = item_info["record_key"]
    record_kind = item_info["record_kind"]
    action = decision.action

    if db_obj.governance_state == GovernanceState.REJECTED.value:
        raise ReviewValidationError(f"Cannot perform '{action}' on rejected record '{record_key}'")

    if action == "approve":
        if db_obj.governance_state not in (
            GovernanceState.PENDING_APPROVAL.value,
            GovernanceState.PENDING_REVIEW_MANUAL.value,
            ApprovalStatus.PENDING_REVIEW.value,
            "pending_approval",
            "pending_review_manual",
            "pending_review",
        ):
            return {
                "reopen_gate": False,
                "unapprovable": True,
                "unapprovable_reason": f"Record '{record_key}' is in governance state '{db_obj.governance_state}' which cannot be auto-approved.",
            }

        live_val = None
        if record_kind == "relationship":
            left_table = getattr(db_obj, "left_table", None)
            left_column = getattr(db_obj, "left_column", None)
            right_table = getattr(db_obj, "right_table", None)
            right_column = getattr(db_obj, "right_column", None)
            if (
                left_table and left_column and right_table and right_column
                and catalog.has_endpoint(left_table, left_column)
                and catalog.has_endpoint(right_table, right_column)
            ):
                live_val = validate_relationship_candidate(
                    catalog,
                    {
                        "left_table": left_table,
                        "left_column": left_column,
                        "right_table": right_table,
                        "right_column": right_column,
                        "relationship_type": getattr(db_obj, "relationship_type", None) or "INFERRED",
                    },
                )
                if live_val.status == "invalid" or is_non_overridable(
                    live_val.finding_code, live_val.status
                ):
                    return {
                        "reopen_gate": False,
                        "unapprovable": True,
                        "unapprovable_reason": f"Relationship candidate is invalid: {live_val.reason}",
                        "val_result": live_val,
                    }

        val_data = safe_json_loads(getattr(db_obj, "validation_json", None), default={})
        if isinstance(val_data, dict):
            val_status = val_data.get("status")
            finding_code = val_data.get("finding_code")
            if val_status:
                val_status_str = str(val_status).lower()
                if val_status_str in ("invalid", "rejected", "error"):
                    return {
                        "reopen_gate": False,
                        "unapprovable": True,
                        "unapprovable_reason": f"Validation status is '{val_status}' with finding '{finding_code or 'none'}'",
                        "val_result": live_val,
                    }
            if record_kind == "relationship" and is_non_overridable(finding_code, val_status):
                return {
                    "reopen_gate": False,
                    "unapprovable": True,
                    "unapprovable_reason": f"Relationship has non-overridable finding '{finding_code}'",
                    "val_result": live_val,
                }
            if record_kind == "relationship":
                stored_flags = extract_flags(val_data)
                if not (stored_flags.structural_valid and stored_flags.semantic_valid):
                    return {
                        "reopen_gate": False,
                        "unapprovable": True,
                        "unapprovable_reason": "Stored relationship evidence is not structurally and semantically valid.",
                        "val_result": live_val,
                    }
        if record_kind == "rule" and db_obj.rule_type == "metric":
            autofill_metric_contract_fields(db_obj)
            contract = validate_metric_contract(db_obj)
            if not contract.complete:
                return {
                    "reopen_gate": False,
                    "unapprovable": True,
                    "unapprovable_reason": f"Metric contract is incomplete; missing: {', '.join(contract.missing_fields)}",
                    "val_result": live_val,
                }
        if record_kind == "rule" and db_obj.rule_type in {"kpi", "kpi_target", "business_rule"}:
            semantic_contract = validate_semantic_rule_contract(db_obj)
            if not semantic_contract.complete:
                return {
                    "reopen_gate": False,
                    "unapprovable": True,
                    "unapprovable_reason": (
                        "Business-rule contract is incomplete; missing: "
                        + ", ".join(semantic_contract.missing_fields)
                    ),
                    "val_result": live_val,
                }
        if record_kind == "rule" and not rule_is_review_ready(db_obj):
            return {
                "reopen_gate": False,
                "unapprovable": True,
                "unapprovable_reason": "Rule expression syntax is unvalidated or invalid.",
                "val_result": live_val,
            }

        if not isinstance(val_data, dict) or not val_data.get("status"):
            return {
                "reopen_gate": False,
                "empty_validation": True,
                "val_result": live_val,
            }

        return {"reopen_gate": False, "val_result": live_val}

    elif action == "reject":
        return {"reopen_gate": False}

    elif action == "edit":
        patch = decision.patch or {}
        allowed_fields = {
            "entity": ENTITY_EDIT_FIELDS,
            "relationship": RELATIONSHIP_EDIT_FIELDS,
            "rule": RULE_EDIT_FIELDS,
        }.get(record_kind, set())
        unsupported = set(patch) - allowed_fields
        if unsupported:
            raise ReviewValidationError(
                f"Unsupported edit fields for '{record_key}': {sorted(unsupported)}"
            )
        if not patch:
            raise ReviewValidationError(f"Edit for '{record_key}' must include at least one field")

        if record_kind == "relationship":
            left_table = patch.get("left_table", db_obj.left_table)
            left_column = patch.get("left_column", db_obj.left_column)
            right_table = patch.get("right_table", db_obj.right_table)
            right_column = patch.get("right_column", db_obj.right_column)
            rel_type = patch.get("relationship_type", db_obj.relationship_type)

            val_result = validate_relationship_candidate(
                catalog,
                {
                    "left_table": left_table,
                    "left_column": left_column,
                    "right_table": right_table,
                    "right_column": right_column,
                    "relationship_type": rel_type,
                    "origin": patch.get("origin"),
                },
            )

            if val_result.status == "clarification_required":
                return {"reopen_gate": True, "val_result": val_result}
            elif val_result.status != "accepted" or is_non_overridable(
                val_result.finding_code, val_result.status
            ):
                raise ReviewValidationError(f"Invalid relationship edit for '{record_key}': {val_result.reason}")

            return {"reopen_gate": False, "val_result": val_result}

        elif record_kind == "rule":
            if db_obj.rule_type == "metric" or "corrected_formula_sql" in patch or "formula_sql" in patch:
                formula = patch.get("corrected_formula_sql") or patch.get("formula_sql") or db_obj.formula_sql
                val_res = validate_metric_expression(
                    formula,
                    catalog=catalog,
                    accepted_tables=set(catalog.tables.keys()),
                    target_table=getattr(db_obj, "target_table", None),
                    dialect=catalog.dialect,
                )
                if val_res.status not in (ExpressionValidationStatus.VALID, ExpressionValidationStatus.VALID_WITH_WARNING):
                    raise ReviewValidationError(f"Invalid formula SQL in metric edit for '{record_key}': {val_res.errors}")
                metric_values = _semantic_snapshot(db_obj)
                for field, value in patch.items():
                    metric_values["formula_sql" if field == "corrected_formula_sql" else field] = value
                contract = validate_metric_contract(metric_values)
                if not contract.complete:
                    raise ReviewValidationError(
                        f"Metric edit for '{record_key}' is incomplete; missing: "
                        + ", ".join(contract.missing_fields)
                    )
                return {"reopen_gate": False, "val_res": val_res}
            return {"reopen_gate": False}

        elif record_kind == "entity":
            return {"reopen_gate": False}

        else:
            raise ReviewValidationError(f"Unsupported record kind '{record_kind}' for edit")

    else:
        raise ReviewValidationError(f"Unsupported review action '{action}' for '{record_key}'")


async def _execute_edit(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    item_info: Dict[str, Any],
    decision: FinalReviewDecision,
    preval_info: Dict[str, Any],
    actor_id: Optional[int] = None,
) -> None:
    """
    Apply a pre-validated edit decision to a staged entity, relationship, or rule row.
    """
    patch = decision.patch or {}
    record_kind = item_info["record_kind"]
    record_key = item_info["record_key"]
    db_obj = item_info["obj"]

    if record_kind == "relationship":
        left_table = patch.get("left_table", db_obj.left_table)
        left_column = patch.get("left_column", db_obj.left_column)
        right_table = patch.get("right_table", db_obj.right_table)
        right_column = patch.get("right_column", db_obj.right_column)
        rel_type = patch.get("relationship_type", db_obj.relationship_type)
        val_result = preval_info.get("val_result")

        db_obj.left_table = left_table
        db_obj.left_column = left_column
        db_obj.right_table = right_table
        db_obj.right_column = right_column
        db_obj.relationship_type = rel_type
        if "join_type" in patch:
            db_obj.join_type = patch["join_type"]
        if "join_sql" in patch:
            db_obj.join_sql = patch["join_sql"]
        db_obj.approval_status = ApprovalStatus.APPROVED.value
        db_obj.governance_state = GovernanceState.APPROVED.value
        db_obj.approved_by = actor_id
        db_obj.approved_at = utcnow()
        if val_result:
            db_obj.validation_json = safe_json_dumps(
                merge_flags_into_validation_payload(val_result.model_dump(), approved=True)
            )

    elif record_kind == "rule":
        if db_obj.rule_type == "metric" or "corrected_formula_sql" in patch or "formula_sql" in patch:
            formula = patch.get("corrected_formula_sql") or patch.get("formula_sql") or db_obj.formula_sql
            null_h = patch.get("null_handling") or db_obj.null_handling or "COALESCE"
            val_res = preval_info.get("val_res")

            db_obj.formula_sql = formula
            db_obj.null_handling = null_h
            if val_res:
                db_obj.validation_json = val_res.model_dump_json()

        for field, value in patch.items():
            if field == "corrected_formula_sql":
                continue
            storage_field = RULE_JSON_EDIT_FIELDS.get(field, field)
            setattr(db_obj, storage_field, safe_json_dumps(value) if field in RULE_JSON_EDIT_FIELDS else value)

        db_obj.approval_status = ApprovalStatus.APPROVED.value
        db_obj.governance_state = GovernanceState.APPROVED.value
        db_obj.approved_by = actor_id
        db_obj.approved_at = utcnow()

    elif record_kind == "entity":
        for field in ("business_name", "business_description", "approved_description", "is_primary_key", "is_sensitive"):
            if field in patch:
                val = patch[field]
                if field in ("is_primary_key", "is_sensitive"):
                    val = 1 if val else 0
                setattr(db_obj, field, val)

        approved_text = (
            patch.get("approved_description")
            or patch.get("business_description")
            or db_obj.business_description
        )
        if not str(approved_text or "").strip():
            raise ReviewValidationError(
                f"Cannot approve entity '{record_key}' without a business description"
            )
        db_obj.approved_description = str(approved_text).strip()

        db_obj.approval_status = ApprovalStatus.APPROVED.value
        db_obj.governance_state = GovernanceState.APPROVED.value
        db_obj.approved_by = actor_id
        db_obj.approved_at = utcnow()



async def _flush_review_decision_claim_batch(
    db: AsyncSession,
    claim_batch: List[Dict[str, Any]],
) -> None:
    if not claim_batch:
        return
    await bulk_upsert_claims(db, claim_batch, batch_size=500)
    claim_batch.clear()


async def _record_review_decision(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    item_info: Dict[str, Any],
    decision: FinalReviewDecision,
    actor_id: Optional[int],
    claim_batch: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Persist an idempotent decision claim and append it to record history."""
    db_obj = item_info["obj"]
    record_kind = item_info["record_kind"]
    record_key = item_info["record_key"]
    normalized = {
        "action": decision.action,
        "patch": decision.patch or {},
        "actor_id": actor_id,
        "prior_version": getattr(item_info.get("prior"), "version", None),
        "changed_fields": item_info.get("changed_fields") or [],
    }
    claim_type = "user_edit" if decision.action == "edit" else "final_review_decision"
    claim_id = generate_claim_id(
        doc_hash=None,
        locator={
            "run_id": run_id,
            "record_kind": record_kind,
            "record_key": record_key,
            "actor_id": actor_id,
            "decision": normalized,
        },
        claim_type=claim_type,
        subject_key=record_key,
    )
    if claim_batch is not None:
        claim_batch.append(
            {
                "company_code": company_code,
                "connection_id": connection_id,
                "run_id": run_id,
                "claim_id": claim_id,
                "claim_type": claim_type,
                "subject_key": record_key,
                "source_kind": ClaimSourceKind.USER_ANSWER.value,
                "claim_text": f"User {decision.action} decision for {record_kind} {record_key}",
                "normalized_json": normalized,
                "validation_status": "valid",
                "linked_kind": record_kind,
                "linked_id": db_obj.id,
            }
        )
    else:
        claim = await upsert_claim(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            claim_id=claim_id,
            claim_type=claim_type,
            subject_key=record_key,
            source_kind=ClaimSourceKind.USER_ANSWER.value,
            claim_text=f"User {decision.action} decision for {record_kind} {record_key}",
            normalized_json=normalized,
            validation_status="valid",
            linked_kind=record_kind,
            linked_id=db_obj.id,
        )
        claim_id = claim.claim_id

    resolution = safe_json_loads(db_obj.resolution_json, default={}) or {}
    if not isinstance(resolution, dict):
        resolution = {"legacy": resolution}
    decisions = resolution.setdefault("final_review_decisions", [])
    if not any(entry.get("claim_id") == claim_id for entry in decisions if isinstance(entry, dict)):
        decisions.append({
            "claim_id": claim_id,
            "action": decision.action,
            "actor_id": actor_id,
            "decided_at": utcnow().isoformat(),
        })
    if decision.action == "reject":
        reasons = item_info.get("review_reasons") or []
        fp = compute_suggestion_fingerprint(
            record_key=record_key,
            review_reasons=reasons,
            provenance=str(item_info.get("provenance") or _record_provenance(db_obj)),
            proposed_fields=item_info.get("proposed_fields_snapshot"),
        )
        resolution["rejection_fingerprint"] = fp
    db_obj.resolution_json = safe_json_dumps(resolution)


def _apply_review_version(item_info: Dict[str, Any]) -> None:
    obj = item_info["obj"]
    prior = item_info.get("prior")
    if prior is not None and _changed_fields(obj, prior):
        obj.version = max(int(obj.version or 1), int(prior.version or 1) + 1)


def _validate_publish_readiness(
    entities: List[KBKnowledgeEntity],
    relationships: List[KBKnowledgeRelationship],
    rules: List[KBKnowledgeRule],
) -> List[Dict[str, Any]]:
    """Ensure all items satisfy publish readiness; gracefully downgrade failing items so publish never blocks."""
    pending_states = {
        GovernanceState.PENDING_APPROVAL.value,
        GovernanceState.PENDING_CLARIFICATION.value,
        GovernanceState.PENDING_REVIEW_MANUAL.value,
        ApprovalStatus.PENDING_REVIEW.value,
    }
    unconfirmed_extra: List[Dict[str, Any]] = []

    for obj in [*entities, *relationships, *rules]:
        if obj.governance_state in pending_states or obj.approval_status in pending_states:
            obj.governance_state = GovernanceState.REJECTED.value
            obj.approval_status = ApprovalStatus.REJECTED.value
            obj.approved_by = obj.approved_by or 0
            obj.approved_at = obj.approved_at or utcnow()
            res = safe_json_loads(getattr(obj, "resolution_json", None), default={}) or {}
            if not isinstance(res, dict):
                res = {}
            res["unconfirmed_ai_suggestion"] = True
            res["unconfirmed_reason"] = "Item remained pending at publish time and was marked unconfirmed AI proposal."
            res["admin_reviewed"] = False
            obj.resolution_json = safe_json_dumps(res)
            unconfirmed_extra.append({
                "record_key": obj.record_key,
                "reason": "Item remained pending at publish time and was marked as unconfirmed AI proposal.",
                "status": "unconfirmed_ai_proposal",
                "message": "AI-suggested proposal was unconfirmed/unreviewed by admin. Pipeline ingestion proceeded.",
            })

    for rel in relationships:
        if rel.approval_status != ApprovalStatus.APPROVED.value:
            continue
        flags = extract_flags(safe_json_loads(rel.validation_json, default={}) or {})
        if not (flags.structural_valid and flags.semantic_valid and flags.approved and flags.sql_safe):
            rel.governance_state = GovernanceState.REJECTED.value
            rel.approval_status = ApprovalStatus.REJECTED.value
            res = safe_json_loads(getattr(rel, "resolution_json", None), default={}) or {}
            if not isinstance(res, dict):
                res = {}
            res["unconfirmed_ai_suggestion"] = True
            res["unconfirmed_reason"] = "Relationship not sql_safe at publish time."
            res["admin_reviewed"] = False
            rel.resolution_json = safe_json_dumps(res)
            unconfirmed_extra.append({
                "record_key": rel.record_key,
                "reason": "Relationship was not sql_safe at publish time; marked as unconfirmed AI proposal.",
                "status": "unconfirmed_ai_proposal",
                "message": "AI-suggested join was unconfirmed/unreviewed by admin. Pipeline ingestion proceeded.",
            })

    for rule in rules:
        if rule.approval_status == ApprovalStatus.APPROVED.value and not rule_is_review_ready(rule):
            rule.governance_state = GovernanceState.REJECTED.value
            rule.approval_status = ApprovalStatus.REJECTED.value
            res = safe_json_loads(getattr(rule, "resolution_json", None), default={}) or {}
            if not isinstance(res, dict):
                res = {}
            res["unconfirmed_ai_suggestion"] = True
            res["unconfirmed_reason"] = "Rule not validated at publish time."
            res["admin_reviewed"] = False
            rule.resolution_json = safe_json_dumps(res)
            unconfirmed_extra.append({
                "record_key": rule.record_key,
                "reason": "Rule not validated at publish time; marked as unconfirmed AI proposal.",
                "status": "unconfirmed_ai_proposal",
                "message": "AI-suggested rule was unconfirmed/unreviewed by admin. Pipeline ingestion proceeded.",
            })
        if rule.rule_type == "metric" and rule.approval_status == ApprovalStatus.APPROVED.value:
            contract = validate_metric_contract(rule)
            if not contract.complete:
                rule.governance_state = GovernanceState.REJECTED.value
                rule.approval_status = ApprovalStatus.REJECTED.value
                res = safe_json_loads(getattr(rule, "resolution_json", None), default={}) or {}
                if not isinstance(res, dict):
                    res = {}
                res["unconfirmed_ai_suggestion"] = True
                res["unconfirmed_reason"] = f"Metric incomplete: {','.join(contract.missing_fields)}"
                res["admin_reviewed"] = False
                rule.resolution_json = safe_json_dumps(res)
                unconfirmed_extra.append({
                    "record_key": rule.record_key,
                    "reason": f"Metric incomplete missing {','.join(contract.missing_fields)}; marked as unconfirmed AI proposal.",
                    "status": "unconfirmed_ai_proposal",
                    "message": "AI-suggested metric was unconfirmed/unreviewed by admin. Pipeline ingestion proceeded.",
                })

    return unconfirmed_extra


async def apply_and_validate_edit(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    catalog: SchemaCatalog,
    item_info: Dict[str, Any],
    decision: FinalReviewDecision,
    actor_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Backward-compatible edit helper. Pre-validates and applies edit directly.
    """
    if decision.action == "edit" and isinstance(decision.patch, dict):
        obj = item_info.get("obj")
        try:
            decision.patch = await normalize_review_patch_if_needed(
                decision.patch,
                record_kind=str(item_info.get("record_kind") or ""),
                rule_type=getattr(obj, "rule_type", None) if obj is not None else None,
                catalog=catalog,
                question_text=f"Final review edit for {item_info.get('record_key')}",
                target_table=getattr(obj, "target_table", None) if obj is not None else None,
            )
        except AnswerNormalizationError as exc:
            raise ReviewValidationError(exc.message) from exc
    preval_info = _prevalidate_decision(catalog, item_info, decision)
    if preval_info.get("reopen_gate"):
        from knowledge_base.governance.question_service import generate_and_persist_gate2_questions
        run = await lock_scoped_run(db, company_code=company_code, connection_id=connection_id, run_id=run_id)
        next_round = (run.current_round or 1) + 1

        val_result = preval_info["val_result"]
        finding_val = {
            "record_key": item_info["record_key"],
            "linked_kind": item_info["record_kind"],
            "linked_id": item_info["obj"].id,
            "validation": val_result.model_dump() if hasattr(val_result, "model_dump") else val_result,
        }
        obj = item_info["obj"]
        obj.governance_state = GovernanceState.PENDING_CLARIFICATION.value
        obj.approval_status = ApprovalStatus.PENDING_REVIEW.value

        q_count = await generate_and_persist_gate2_questions(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            round=next_round,
            validations=[(item_info["obj"], val_result)],
        )
        await transition_locked(
            db,
            run=run,
            target=WorkflowState.SEMANTIC_CLARIFICATION,
            current_gate=Gate.SEMANTIC_CLARIFICATION.value,
            current_round=next_round,
        )
        return {"reopen_gate": True, "new_questions": q_count}

    await _execute_edit(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        item_info=item_info,
        decision=decision,
        preval_info=preval_info,
        actor_id=actor_id,
    )
    return {"reopen_gate": False}


def _collect_decision_lookup_keys(decisions: List[FinalReviewDecision]) -> set[str]:
    keys: set[str] = set()
    for dec in decisions or []:
        if dec.record_key:
            keys.add(str(dec.record_key))
        if dec.item_id:
            keys.add(str(dec.item_id))
    return keys


def _record_in_decision_scope(
    decision_lookup_keys: Optional[set[str]],
    *,
    record_key: str,
    item_id: str,
    alt_record_keys: Optional[List[str]] = None,
) -> bool:
    """When set, only build Pass 1/2 item_map entries for submitted decisions."""
    if decision_lookup_keys is None:
        return True
    if record_key in decision_lookup_keys or item_id in decision_lookup_keys:
        return True
    for alt in alt_record_keys or []:
        if alt and alt in decision_lookup_keys:
            return True
    return False


async def resolve_review_items_for_validation(
    db: AsyncSession,
    *,
    run: Any,
    company_code: str,
    connection_id: int,
    run_id: str,
    submission: FinalReviewSubmission,
) -> List[Dict[str, Any]]:
    """
    Prefer persisted GET snapshot for validation when ready; optionally verify live record_key set.
    """
    from config import settings

    snap = load_final_review_snapshot(run)
    built_at = (snap or {}).get("built_at")
    if submission.snapshot_built_at and built_at != submission.snapshot_built_at:
        raise ReviewValidationError(
            "Final review snapshot is stale; refetch review items before submitting.",
            code="stale_snapshot",
        )

    snap_items = (snap or {}).get("items") if isinstance((snap or {}).get("items"), list) else None
    snap_status = str((snap or {}).get("status") or "").strip()
    snap_ready = bool(snap_items) and snap_status in ("ready", "")

    if snap_ready and submission.snapshot_built_at:
        if not settings.KB_FINAL_REVIEW_SUBMIT_LIVE_KEY_CHECK:
            return list(snap_items)

    if not snap_ready:
        return await build_review_items(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            rewrite_display=False,
        )

    live_keys = await live_review_record_keys(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )
    snap_keys = {
        str(item.get("record_key"))
        for item in snap_items
        if item.get("record_key")
    }
    if snap_keys != live_keys:
        raise ReviewValidationError(
            "Final review item set changed since the snapshot was built; refetch review items.",
            code="stale_snapshot",
        )
    return list(snap_items)


async def submit_final_review(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    submission: FinalReviewSubmission,
    actor_id: Optional[int] = None,
    auto_approve_ddl_only: bool = False,
    progress_callback: Optional[Callable[[str, int, int], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """
    Atomic handling of final review decisions for a governed run using a two-pass architecture.
    Pass 1: Pre-validates all decisions and checks for Gate 2 reopen triggers without mutating any DB objects.
    Pass 2: If no reopen triggers occur, atomically applies all decisions (approve/reject/edit) and transitions run to publishing.
            If reopen triggered, no approvals/rejections are committed, and run transitions to semantic clarification with new questions.
    """
    run = await lock_scoped_run(db, company_code=company_code, connection_id=connection_id, run_id=run_id)
    # HTTP callers always provide the creator's id. Keep direct/internal callers
    # auditable with the reserved system actor instead of writing NULL metadata.
    actor_id = 0 if actor_id is None else actor_id
    if run.workflow_state != WorkflowState.FINAL_REVIEW.value:
        raise ReviewConflictError(
            f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.FINAL_REVIEW.value}'"
        )

    if await has_unresolved_blockers(db, company_code=company_code, connection_id=connection_id, run_id=run_id):
        raise ReviewConflictError(
            f"Run '{run_id}' has pending clarification questions or unresolved items blocking final review."
        )

    # Validate against GET snapshot before staging loops mutate record_key on ORM rows.
    review_items_for_validation: List[Dict[str, Any]] = []
    if not auto_approve_ddl_only:
        review_items_for_validation = await resolve_review_items_for_validation(
            db,
            run=run,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=submission,
        )
        try:
            submission = expand_bulk_reject_submission(
                submission,
                review_items_for_validation,
                actor_id=actor_id,
                run=run,
            )
        except ValueError as exc:
            raise ReviewValidationError(str(exc), code="bulk_reject_invalid") from exc
        if not submission.decisions and review_items_for_validation:
            raise ReviewValidationError(
                "No review decisions were submitted but final review items are still pending. "
                "Load the review list and submit approve/reject decisions for each item.",
                code="incomplete_decisions",
            )
        submission = FinalReviewSubmission(
            decisions=normalize_review_decisions(review_items_for_validation, submission.decisions),
            snapshot_built_at=submission.snapshot_built_at,
            bulk_reject_pending=submission.bulk_reject_pending,
            bulk_reject_confirmed=submission.bulk_reject_confirmed,
            bulk_reject_reason=submission.bulk_reject_reason,
            bulk_reject_exclude_item_ids=submission.bulk_reject_exclude_item_ids,
            bulk_reject_exclude_business_confirmation=submission.bulk_reject_exclude_business_confirmation,
            bulk_reject_item_ids=submission.bulk_reject_item_ids,
        )
        validate_complete_decision_set(review_items_for_validation, submission.decisions)

    decision_lookup_keys: Optional[set[str]] = None
    if not auto_approve_ddl_only and submission.decisions:
        decision_lookup_keys = _collect_decision_lookup_keys(submission.decisions)

    # ── Narrative log: Final Review START ────────────────────────────────
    import logging as _logging
    _frs_logger = _logging.getLogger(__name__)
    try:
        rl_rev = get_existing_kb_run_log(run_id)
        if rl_rev:
            rl_rev.section("FINAL REVIEW — HUMAN DECISION SUBMISSION")
            rl_rev.stat("Decisions submitted", len(submission.decisions))
    except Exception as _le:
        _frs_logger.debug("[KBRunLog] Final review start log error: %s", _le)
        rl_rev = None

    catalog = SchemaCatalog.from_snapshot(safe_json_loads(run.schema_snapshot_json, default={}) or {})

    decision_total = len(submission.decisions or [])

    async def _report_progress(phase: str, completed: int, total: int) -> None:
        if not progress_callback:
            return
        await progress_callback(phase, completed, total or decision_total)

    await _report_progress("loading", 0, 1)
    run_record_keys = await _collect_run_record_keys(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )
    prior_maps = await _load_prior_approved_maps(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_keys=run_record_keys,
    )
    await _report_progress("loading", 1, 1)
    await _report_progress("locking", 0, 1)

    stmt_e = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        KBKnowledgeEntity.run_id == run_id,
    ).with_for_update()
    res_e = await db.execute(stmt_e)
    entities = res_e.scalars().all()

    stmt_r = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        KBKnowledgeRelationship.run_id == run_id,
    ).with_for_update()
    res_r = await db.execute(stmt_r)
    relationships = res_r.scalars().all()

    stmt_ru = select(KBKnowledgeRule).where(
        KBKnowledgeRule.company_code == company_code,
        KBKnowledgeRule.connection_id == connection_id,
        KBKnowledgeRule.run_id == run_id,
    ).with_for_update()
    res_ru = await db.execute(stmt_ru)
    rules = res_ru.scalars().all()

    await _report_progress("locking", 1, 1)

    staging_total = len(entities) + len(relationships) + len(rules)
    staging_done = 0

    async def _staging_progress_tick() -> None:
        nonlocal staging_done
        staging_done += 1
        if staging_done == 1 or staging_done % 150 == 0 or staging_done >= staging_total:
            await _report_progress("staging", staging_done, staging_total)

    staged_items_list: List[Dict[str, Any]] = []
    item_map: Dict[str, Dict[str, Any]] = {}

    for ent in entities:
        await _staging_progress_tick()
        old_key = ent.record_key
        canon_key = _align_entity_record_key_on_row(ent)
        prior = prior_maps["entity"].get(canon_key) or prior_maps["entity"].get(old_key)
        changed = _changed_fields(ent, prior)
        reasons = _review_reasons(ent, prior, changed)
        # Preserve already-approved rows (e.g. schema-inferred assets).
        if ent.governance_state == GovernanceState.APPROVED.value:
            continue
        if ent.governance_state != GovernanceState.REJECTED.value and not reasons:
            from knowledge_base.governance.measure_columns import entity_is_measure_like
            # Auto-approve lite-classified measure columns so they enter outbox.
            if entity_is_measure_like(ent):
                ent.governance_state = GovernanceState.APPROVED.value
                ent.approval_status = ApprovalStatus.APPROVED.value
                continue
            ent.governance_state = GovernanceState.STALE.value
            ent.approval_status = ApprovalStatus.STALE.value
            continue
        provenance_ent = _record_provenance(ent)
        requires_bc_ent = _requires_business_confirmation(ent, reasons)
        if ent.governance_state != GovernanceState.REJECTED.value and not should_include_entity_in_final_review_snapshot(
            ent,
            review_reasons=reasons,
            provenance=provenance_ent,
            requires_business_confirmation=requires_bc_ent,
        ):
            _auto_resolve_row_skipped_from_human_queue(
                ent,
                "entity",
                requires_business_confirmation=requires_bc_ent,
            )
            continue
        item_id_ent = f"item_entity_{ent.id}"
        if not _record_in_decision_scope(
            decision_lookup_keys,
            record_key=canon_key,
            item_id=item_id_ent,
            alt_record_keys=[old_key] if old_key else None,
        ):
            continue
        item_info = {
            "item_id": item_id_ent,
            "record_key": canon_key,
            "record_kind": "entity",
            "status_label": ent.governance_state or ent.approval_status,
            "obj": ent,
            "prior": prior,
            "changed_fields": changed,
            "provenance": provenance_ent,
            "requires_business_confirmation": requires_bc_ent,
            "review_reasons": reasons,
            "proposed_fields_snapshot": {
                "business_name": ent.business_name,
                "business_description": ent.business_description,
            },
        }
        staged_items_list.append(item_info)
        item_map[canon_key] = item_info
        if old_key and old_key != canon_key:
            item_map[old_key] = item_info
        item_map[item_info["item_id"]] = item_info

    for rel in relationships:
        await _staging_progress_tick()
        prior = prior_maps["relationship"].get(rel.record_key)
        changed = _changed_fields(rel, prior)
        reasons = _review_reasons(rel, prior, changed)
        if rel.governance_state == GovernanceState.APPROVED.value:
            continue
        if rel.governance_state != GovernanceState.REJECTED.value and not reasons:
            rel.governance_state = GovernanceState.STALE.value
            rel.approval_status = ApprovalStatus.STALE.value
            continue
        item_id_rel = f"item_relationship_{rel.id}"
        if not _record_in_decision_scope(
            decision_lookup_keys,
            record_key=str(rel.record_key or ""),
            item_id=item_id_rel,
        ):
            continue
        item_info = {
            "item_id": item_id_rel,
            "record_key": rel.record_key,
            "record_kind": "relationship",
            "status_label": rel.governance_state or rel.approval_status,
            "obj": rel,
            "prior": prior,
            "changed_fields": changed,
            "provenance": _record_provenance(rel),
            "requires_business_confirmation": _requires_business_confirmation(rel, reasons),
        }
        staged_items_list.append(item_info)
        item_map[rel.record_key] = item_info
        item_map[item_info["item_id"]] = item_info

    for rule in rules:
        await _staging_progress_tick()
        prior = prior_maps["rule"].get(rule.record_key)
        changed = _changed_fields(rule, prior)
        reasons = _review_reasons(rule, prior, changed)
        if rule.governance_state == GovernanceState.APPROVED.value:
            continue
        if rule.governance_state != GovernanceState.REJECTED.value and not reasons:
            rule.governance_state = GovernanceState.STALE.value
            rule.approval_status = ApprovalStatus.STALE.value
            continue
        if not _review_ready_rule(rule):
            rule.governance_state = GovernanceState.STALE.value
            rule.approval_status = ApprovalStatus.STALE.value
            continue
        provenance_rule = _record_provenance(rule)
        requires_bc_rule = _requires_business_confirmation(rule, reasons)
        approve_blocked_rule = False
        if rule.rule_type == "metric":
            contract = validate_metric_contract(rule)
            approve_blocked_rule = bool(contract.missing_fields)
        elif rule.rule_type in {"kpi", "kpi_target", "business_rule", "flow_state", "role_semantics", "glossary"}:
            approve_blocked_rule = not rule_is_review_ready(rule)
        if not should_include_rule_in_final_review_snapshot(
            review_reasons=reasons,
            provenance=provenance_rule,
            requires_business_confirmation=requires_bc_rule,
            approve_blocked=approve_blocked_rule,
        ):
            _auto_resolve_row_skipped_from_human_queue(
                rule,
                "rule",
                requires_business_confirmation=requires_bc_rule,
            )
            continue
        item_id_rule = f"item_rule_{rule.id}"
        if not _record_in_decision_scope(
            decision_lookup_keys,
            record_key=str(rule.record_key or ""),
            item_id=item_id_rule,
        ):
            continue
        item_info = {
            "item_id": item_id_rule,
            "record_key": rule.record_key,
            "record_kind": "rule",
            "status_label": rule.governance_state or rule.approval_status,
            "obj": rule,
            "prior": prior,
            "changed_fields": changed,
            "provenance": provenance_rule,
            "requires_business_confirmation": requires_bc_rule,
        }
        staged_items_list.append(item_info)
        item_map[rule.record_key] = item_info
        item_map[item_info["item_id"]] = item_info

    # ── DDL-only auto-publish (Phases 1/3/5 pure-DDL facts) ────────────────
    # When the caller opts in and the entire final-review set consists of
    # pure-DDL knowledge (provenance 'ddl' — no deterministic inference or AI
    # enrichment on any record), an empty decision set approves them atomically
    # through the exact same auto-fill path a human click would take — no
    # per-record questions, no gate pause. If ANY deterministic-inferred or
    # AI-suggested item is present, the run stays in FINAL_REVIEW for an
    # explicit human decision.
    if auto_approve_ddl_only:
        if submission.decisions:
            raise ReviewValidationError(
                "auto_approve_ddl_only requires an empty decision set; "
                "route explicit decisions through the standard review path."
            )
        _non_ddl_items = [
            item for item in staged_items_list if item.get("provenance") != "ddl"
        ]
        if _non_ddl_items:
            _frs_logger.info(
                "[FINAL REVIEW] DDL-only auto-publish skipped: %d item(s) are "
                "deterministic-inferred or AI-suggested — awaiting human review.",
                len(_non_ddl_items),
            )
            return {
                "state": WorkflowState.FINAL_REVIEW.value,
                "reopened": False,
                "auto_approved": False,
                "approved_count": 0,
                "rejected_count": 0,
                "edited_count": 0,
                "message": (
                    f"DDL-only auto-publish skipped: {len(_non_ddl_items)} item(s) are "
                    "deterministic-inferred or AI-suggested and require human review."
                ),
            }
        _frs_logger.info(
            "[FINAL REVIEW] DDL-only auto-publish: all %d staged item(s) are pure-DDL "
            "schema facts — approving without human review.",
            len(staged_items_list),
        )
        submission = FinalReviewSubmission(decisions=[])
        decision_total = 0

    # ── Narrative log: items shown for review ────────────────────────────
    try:
        if rl_rev:
            rl_rev.banner("Items Presented for Review")
            n_entities = len(entities)
            n_rels = len(relationships)
            n_rules = len(rules)
            n_total = n_entities + n_rels + n_rules
            rl_rev.stat("Total items in review", n_total)
            rl_rev.stat("  Entities (tables + columns)", n_entities)
            rl_rev.stat("  Relationships (joins)", n_rels)
            rl_rev.stat("  Rules (metrics, KPIs, logic, etc.)", n_rules)
            try:
                from config import settings

                skip_contract_audit = bool(
                    getattr(settings, "KB_FINAL_REVIEW_SUBMIT_SKIP_CONTRACT_AUDIT", True)
                    and n_total
                    > int(getattr(settings, "KB_FINAL_REVIEW_SUBMIT_CONTRACT_AUDIT_MAX_ROWS", 800) or 800)
                )
                if not skip_contract_audit:
                    rl_rev.contract_audit(audit_orm_rows(entities, relationships, rules))
            except Exception:
                _frs_logger.debug("[KBRunLog] Final review contract audit error", exc_info=True)
    except Exception as _le:
        _frs_logger.debug("[KBRunLog] Final review items log error: %s", _le)

    # Pass 1: Pre-validation & Reopen Evaluation
    preval_results: Dict[str, Dict[str, Any]] = {}
    reopen_items: List[tuple[Dict[str, Any], FinalReviewDecision, Any]] = []
    semantic_warnings: List[str] = []
    empty_validation_keys: List[str] = []

    for idx, dec in enumerate(submission.decisions):
        item_info = item_map.get(dec.record_key) or item_map.get(dec.item_id or "")
        rec_key = item_info["record_key"]

        if dec.action == "edit" and isinstance(dec.patch, dict):
            obj = item_info.get("obj")
            rule_type = getattr(obj, "rule_type", None) if obj is not None else None
            target_table = getattr(obj, "target_table", None) if obj is not None else None
            try:
                dec.patch = await normalize_review_patch_if_needed(
                    dec.patch,
                    record_kind=str(item_info.get("record_kind") or ""),
                    rule_type=rule_type,
                    catalog=catalog,
                    question_text=f"Final review edit for {rec_key}",
                    target_table=target_table,
                )
            except AnswerNormalizationError as exc:
                raise ReviewValidationError(exc.message) from exc

        preval_info = _prevalidate_decision(catalog, item_info, dec)
        preval_results[rec_key] = preval_info

        if preval_info.get("reopen_gate"):
            reopen_items.append((item_info, dec, preval_info.get("val_result")))
        if preval_info.get("semantic_warning"):
            semantic_warnings.append(rec_key)
        if preval_info.get("empty_validation"):
            empty_validation_keys.append(rec_key)

        if progress_callback and (
            idx == 0
            or (idx + 1) % 25 == 0
            or idx + 1 == decision_total
        ):
            await _report_progress("validating", idx + 1, decision_total)

    # If any edit requires reopening Gate 2, do NOT apply approvals/rejections to any rows!
    if reopen_items:
        from knowledge_base.governance.question_service import generate_and_persist_gate2_questions

        next_round = (run.current_round or 1) + 1
        validations_to_persist = [(item_info["obj"], val_result) for item_info, dec, val_result in reopen_items]

        for item_info, _dec, _val_result in reopen_items:
            obj = item_info["obj"]
            obj.governance_state = GovernanceState.PENDING_CLARIFICATION.value
            obj.approval_status = ApprovalStatus.PENDING_REVIEW.value

        q_count = await generate_and_persist_gate2_questions(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            round=next_round,
            validations=validations_to_persist,
        )
        await transition_locked(
            db,
            run=run,
            target=WorkflowState.SEMANTIC_CLARIFICATION,
            current_gate=Gate.SEMANTIC_CLARIFICATION.value,
            current_round=next_round,
        )
        clear_final_review_snapshot(run)
        return {
            "state": WorkflowState.SEMANTIC_CLARIFICATION.value,
            "reopened": True,
            "message": "Edit introduced ambiguity. Gate 2 semantic clarification reopened.",
        }

    # Pass 2: Atomic Execution
    approved_count = 0
    rejected_count = 0
    edited_count = 0
    unconfirmed_items: List[Dict[str, Any]] = []
    claim_batch: List[Dict[str, Any]] = []

    async def _finish_apply_iteration(apply_idx: int) -> None:
        # Claims: one bulk_upsert_claims at end of Pass 2 (same as Gate 1/2 HITL batches).
        if progress_callback and (
            apply_idx == 0
            or (apply_idx + 1) % 25 == 0
            or apply_idx + 1 == decision_total
        ):
            await _report_progress("applying", apply_idx + 1, decision_total)

    for apply_idx, dec in enumerate(submission.decisions):
        item_info = item_map.get(dec.record_key) or item_map.get(dec.item_id or "")
        db_obj = item_info["obj"]
        rec_key = item_info["record_key"]
        preval_info = preval_results[rec_key]

        if dec.action == "approve":
            if preval_info.get("unapprovable"):
                db_obj.approval_status = ApprovalStatus.REJECTED.value
                db_obj.governance_state = GovernanceState.REJECTED.value
                db_obj.approved_by = actor_id
                db_obj.approved_at = utcnow()
                resolution = safe_json_loads(getattr(db_obj, "resolution_json", None), default={}) or {}
                if not isinstance(resolution, dict):
                    resolution = {}
                resolution["unconfirmed_ai_suggestion"] = True
                resolution["unconfirmed_reason"] = preval_info.get("unapprovable_reason")
                resolution["admin_reviewed"] = False
                db_obj.resolution_json = safe_json_dumps(resolution)
                rejected_count += 1

                title_val = getattr(db_obj, "business_name", None) or getattr(db_obj, "table_name", None) or getattr(db_obj, "rule_name", None) or rec_key
                unconfirmed_items.append({
                    "record_key": rec_key,
                    "item_id": item_info.get("item_id"),
                    "domain": item_info.get("record_kind"),
                    "title": _business_name(title_val, "Business asset"),
                    "reason": preval_info.get("unapprovable_reason") or "Validation check prevented approval.",
                    "status": "unconfirmed_ai_proposal",
                    "message": "AI-suggested proposal was unconfirmed/unreviewed by admin. Pipeline ingestion proceeded.",
                })
                _apply_review_version(item_info)
                await _record_review_decision(
                    db,
                    company_code=company_code,
                    connection_id=connection_id,
                    run_id=run_id,
                    item_info=item_info,
                    decision=dec,
                    actor_id=actor_id,
                    claim_batch=claim_batch,
                )
                await _finish_apply_iteration(apply_idx)
                continue

            if item_info.get("record_kind") == "rule" and getattr(db_obj, "rule_type", None) == "metric":
                autofill_metric_contract_fields(db_obj)
            if item_info.get("record_kind") == "entity":
                approved_text = (
                    getattr(db_obj, "business_description", None)
                    or getattr(db_obj, "ai_proposed_description", None)
                    or getattr(db_obj, "source_description", None)
                    or getattr(db_obj, "table_name", None)
                    or "Business entity"
                )
                db_obj.approved_description = str(approved_text).strip()
            db_obj.approval_status = ApprovalStatus.APPROVED.value
            db_obj.governance_state = GovernanceState.APPROVED.value
            db_obj.approved_by = actor_id
            db_obj.approved_at = utcnow()
            val_data = safe_json_loads(getattr(db_obj, "validation_json", None), default={})
            if not isinstance(val_data, dict):
                val_data = {}
            live_val = preval_info.get("val_result")
            if live_val is not None and getattr(live_val, "model_dump", None):
                val_data.update(live_val.model_dump())
            # Soft clarification may be accepted as business intent once hard checks pass
            if val_data.get("status") == "clarification_required":
                if not is_non_overridable(val_data.get("finding_code"), val_data.get("status")):
                    val_data["status"] = "accepted"
                    val_data["approved_by_user"] = True
            if item_info.get("record_kind") == "relationship":
                val_data = merge_flags_into_validation_payload(val_data, approved=True)
                if not (val_data.get("flags") or {}).get("sql_safe"):
                    db_obj.approval_status = ApprovalStatus.REJECTED.value
                    db_obj.governance_state = GovernanceState.REJECTED.value
                    resolution = safe_json_loads(getattr(db_obj, "resolution_json", None), default={}) or {}
                    if not isinstance(resolution, dict):
                        resolution = {}
                    resolution["unconfirmed_ai_suggestion"] = True
                    resolution["unconfirmed_reason"] = "Relationship is not sql_safe."
                    resolution["admin_reviewed"] = False
                    db_obj.resolution_json = safe_json_dumps(resolution)
                    rejected_count += 1
                    unconfirmed_items.append({
                        "record_key": rec_key,
                        "item_id": item_info.get("item_id"),
                        "domain": "relationship",
                        "title": _business_name(getattr(db_obj, "join_sql", None) or rec_key, "Relationship"),
                        "reason": "Relationship is not sql_safe.",
                        "status": "unconfirmed_ai_proposal",
                        "message": "AI-suggested join was unconfirmed/unreviewed by admin. Pipeline ingestion proceeded.",
                    })
                    _apply_review_version(item_info)
                    await _record_review_decision(
                        db,
                        company_code=company_code,
                        connection_id=connection_id,
                        run_id=run_id,
                        item_info=item_info,
                        decision=dec,
                        actor_id=actor_id,
                        claim_batch=claim_batch,
                    )
                    await _finish_apply_iteration(apply_idx)
                    continue
            db_obj.validation_json = safe_json_dumps(val_data)
            approved_count += 1

        elif dec.action == "reject":
            db_obj.approval_status = ApprovalStatus.REJECTED.value
            db_obj.governance_state = GovernanceState.REJECTED.value
            db_obj.approved_by = actor_id
            db_obj.approved_at = utcnow()
            rejected_count += 1

        elif dec.action == "edit":
            await _execute_edit(
                db,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                item_info=item_info,
                decision=dec,
                preval_info=preval_info,
                actor_id=actor_id,
            )
            edited_count += 1

        _apply_review_version(item_info)
        await _record_review_decision(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            item_info=item_info,
            decision=dec,
            actor_id=actor_id,
            claim_batch=claim_batch,
        )
        await _finish_apply_iteration(apply_idx)

    await _flush_review_decision_claim_batch(db, claim_batch)

    extra_unconfirmed = _validate_publish_readiness(entities, relationships, rules)
    unconfirmed_items.extend(extra_unconfirmed)

    await transition_locked(
        db,
        run=run,
        target=WorkflowState.PUBLISH_QUEUED,
        clear_gate=True,
    )
    clear_final_review_snapshot(run)

    # ── Narrative log: review COMPLETE ────────────────────────────────────
    try:
        if rl_rev:
            rl_rev.banner("Review Submission Results")
            rl_rev.stat("Approved", approved_count)
            rl_rev.stat("Rejected", rejected_count)
            rl_rev.stat("Edited", edited_count)
            rl_rev.stat("Total decisions processed", approved_count + rejected_count + edited_count)
            all_approve = (
                approved_count > 0
                and rejected_count == 0
                and edited_count == 0
            )
            if all_approve and empty_validation_keys:
                rl_rev.warning(
                    "Every decision was approve, but some items have empty validation_json "
                    f"({len(empty_validation_keys)})"
                )
                rl_rev.record_list("Approved with empty validation_json", empty_validation_keys, max_shown=20)
            rl_rev.ok("Final review ACCEPTED — transitioning to PUBLISH_QUEUED")
            rl_rev.section("FINAL REVIEW COMPLETE")
            rl_rev.stat("Next phase", "PUBLISH_QUEUED → Segment C will run asynchronously")
    except Exception as _le:
        _frs_logger.debug("[KBRunLog] Final review complete log error: %s", _le)

    return {
        "state": WorkflowState.PUBLISH_QUEUED.value,
        "reopened": False,
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "edited_count": edited_count,
        "unconfirmed_count": len(unconfirmed_items),
        "unconfirmed_items": unconfirmed_items,
        "auto_approved": bool(auto_approve_ddl_only),
        "message": (
            f"Final review complete: {approved_count} approved, {rejected_count} rejected, {edited_count} edited."
            + (f" {len(unconfirmed_items)} AI-suggested items were marked unconfirmed." if unconfirmed_items else "")
        ),
    }
