"""Stage 4 table/column business-meaning proposal generation and persistence."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Iterable, List, Optional

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import KB_STAGE4_BATCH_CONCURRENCY, KB_STAGE4_BATCH_SIZE
from knowledge_base.governance.constants import ApprovalStatus
from knowledge_base.governance.description_authority import resolve_description
from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads, utcnow


logger = logging.getLogger(__name__)
_BATCH_SIZE = KB_STAGE4_BATCH_SIZE


class BusinessMeaningProposal(BaseModel):
    record_key: str
    proposed_description: str
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_ids: List[str] = Field(default_factory=list)
    is_hypothesis: bool = False


class BusinessMeaningProposalBatch(BaseModel):
    proposals: List[BusinessMeaningProposal] = Field(default_factory=list)


def _physical_name(entity: Any) -> str:
    if getattr(entity, "entity_type", None) == "column":
        return f"{entity.table_name}.{entity.column_name}"
    return str(entity.table_name)


def build_technical_description(entity: Any) -> str:
    """Build deterministic technical truth without business interpretation."""
    physical = _physical_name(entity)
    evidence = safe_json_loads(getattr(entity, "evidence_json", None), default={}) or {}
    technical = evidence.get("technical_understanding") if isinstance(evidence, dict) else {}
    technical = technical if isinstance(technical, dict) else {}
    catalog = technical.get("catalog_column") or technical.get("catalog_table") or {}
    catalog = catalog if isinstance(catalog, dict) else {}

    if getattr(entity, "entity_type", None) == "column":
        data_type = catalog.get("data_type") or getattr(entity, "data_type", None) or "unknown"
        parts = [f"Technical column {physical} ({data_type})"]
        if "nullable" in catalog:
            parts.append("nullable" if catalog.get("nullable") else "not nullable")
        if catalog.get("is_primary_key") or getattr(entity, "is_primary_key", 0):
            parts.append("primary key")
        if catalog.get("default") is not None:
            parts.append(f"default={catalog['default']}")
        return "; ".join(parts) + "."

    identity = technical.get("entity_identity_proposal") or {}
    identity = identity if isinstance(identity, dict) else {}
    keys = (
        identity.get("candidate_grain")
        or identity.get("key_columns")
        or identity.get("candidate_key_columns")
        or []
    )
    key_text = f"; candidate grain key: {', '.join(map(str, keys))}" if keys else ""
    return f"Technical table {physical}{key_text}."


def _source_evidence(entity: Any) -> tuple[bool, List[str]]:
    evidence = safe_json_loads(getattr(entity, "evidence_json", None), default={}) or {}
    technical = evidence.get("technical_understanding") if isinstance(evidence, dict) else {}
    source = technical.get("source_comment_evidence") if isinstance(technical, dict) else {}
    verified = bool(
        isinstance(source, dict)
        and source.get("evidence_id")
        and source.get("verified_at")
        and str(source.get("text") or "").strip()
    )
    ids = [str(source["evidence_id"])] if verified else []
    claims = safe_json_loads(getattr(entity, "source_claim_ids_json", None), default=[]) or []
    if isinstance(claims, list):
        ids.extend(str(item) for item in claims if str(item).strip())
    return verified, list(dict.fromkeys(ids))


def _semantic_label_from_entity(entity: Any) -> Optional[str]:
    """Read Phase-1 semantic labels persisted on staged entity evidence."""
    evidence = safe_json_loads(getattr(entity, "evidence_json", None), default={}) or {}
    if not isinstance(evidence, dict):
        return None

    containers: List[Dict[str, Any]] = []
    semantic_attrs = evidence.get("semantic_attributes")
    if isinstance(semantic_attrs, dict):
        containers.append(semantic_attrs)
    semantic_ann = evidence.get("semantic_annotation")
    if isinstance(semantic_ann, dict):
        containers.append(semantic_ann)

    technical = evidence.get("technical_understanding")
    if isinstance(technical, dict):
        for key in ("catalog_column", "catalog_table"):
            block = technical.get(key)
            if isinstance(block, dict):
                containers.append(block)
                annotations = block.get("annotations")
                if isinstance(annotations, dict):
                    containers.append(annotations)

    for container in containers:
        for key in ("semanticlabel", "semantic_label", "semanticname", "businessname"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _deterministic_prefill_proposal(entity: Any) -> Optional[BusinessMeaningProposal]:
    """
    Build a bounded proposal without LLM when verified source or Phase-1 labels exist.
    Returns None when the entity should still go through the LLM batch proposer.
    """
    verified, evidence_ids = _source_evidence(entity)
    if verified:
        return None

    label = _semantic_label_from_entity(entity)
    if not label:
        return None

    technical = build_technical_description(entity)
    return BusinessMeaningProposal(
        record_key=entity.record_key,
        proposed_description=f"{label} — {technical.rstrip('.')}.",
        confidence=0.6,
        evidence_ids=evidence_ids,
        is_hypothesis=True,
    )


def _proposal_context(entity: Any) -> Dict[str, Any]:
    verified, evidence_ids = _source_evidence(entity)
    # Use only bounded, non-sensitive profiling facts.  This gives the model
    # evidence about values and distributions without passing raw customer or
    # employee data into the business-meaning prompt.
    profile = safe_json_loads(getattr(entity, "profile_json", None), default={}) or {}
    if not isinstance(profile, dict) or bool(getattr(entity, "is_sensitive", False)):
        profile = {}
    safe_profile = {
        key: value
        for key, value in profile.items()
        if key in {
            "table", "column", "data_type", "row_count", "null_count",
            "null_ratio", "distinct_count", "min", "max", "is_categorical",
            "categorical_values", "value_kind", "semantic_hints",
        }
    }
    if isinstance(safe_profile.get("categorical_values"), list):
        safe_profile["categorical_values"] = safe_profile["categorical_values"][:20]
    return {
        "record_key": entity.record_key,
        "physical_name": _physical_name(entity),
        "technical_description": build_technical_description(entity),
        "source_description": entity.source_description if verified else None,
        "available_evidence_ids": evidence_ids,
        "safe_profile": safe_profile,
    }


async def generate_ai_proposals(
    entities: Iterable[Any],
    *,
    relationships: Iterable[Any],
    claims: Iterable[Any],
    llm: Any = None,
) -> Dict[str, BusinessMeaningProposal]:
    """Generate bounded post-Gate-1 proposals; failure leaves AI optional."""
    entity_list = list(entities)
    generated: Dict[str, BusinessMeaningProposal] = {}
    llm_entities: List[Any] = []

    for entity in entity_list:
        prefill = _deterministic_prefill_proposal(entity)
        if prefill is not None:
            generated[entity.record_key] = prefill
            continue
        if _source_evidence(entity)[0]:
            continue
        llm_entities.append(entity)

    rows = [_proposal_context(entity) for entity in llm_entities]
    if not rows:
        return generated
    if llm is None:
        try:
            from knowledge_base.utils.llm_provider import get_llm_lite

            llm = get_llm_lite()
        except Exception as exc:
            logger.warning("[STAGE 4] AI proposer unavailable; using governed non-AI fallbacks: %s", exc)
            return generated

    relationship_context = [
        {
            "left": f"{rel.left_table}.{rel.left_column}",
            "right": f"{rel.right_table}.{rel.right_column}",
            "type": rel.relationship_type,
        }
        for rel in list(relationships)[:100]
    ]
    claim_context = [
        {
            "evidence_id": str(getattr(claim, "claim_id", "")),
            "type": str(getattr(claim, "claim_type", "")),
            "text": str(getattr(claim, "claim_text", ""))[:500],
        }
        for claim in list(claims)[:100]
        if getattr(claim, "claim_id", None)
    ]
    claim_evidence_ids = {item["evidence_id"] for item in claim_context}
    structured = llm.with_structured_output(BusinessMeaningProposalBatch, method="function_calling")
    semaphore = asyncio.Semaphore(KB_STAGE4_BATCH_CONCURRENCY)

    async def _invoke_batch(batch_num: int, batch: List[Dict[str, Any]]) -> Dict[str, BusinessMeaningProposal]:
        prompt = (
            "Propose concise business meanings for these database tables/columns after Gate 1. "
            "Use only the supplied technical truth, safe aggregate/value-profile facts, verified source text, "
            "approved relationship context, and document claims. These are proposals, never authoritative. Do not infer a business "
            "definition from a physical name alone; mark that case is_hypothesis=true. Return exactly one "
            "proposal per record_key and cite only available evidence IDs.\n"
            + json.dumps(
                {"records": batch, "approved_relationships": relationship_context, "claims": claim_context},
                default=str,
            )
        )
        allowed_keys = {
            row["record_key"]: set(row["available_evidence_ids"]) | claim_evidence_ids
            for row in batch
        }
        async with semaphore:
            try:
                result: BusinessMeaningProposalBatch = await structured.ainvoke(prompt)
            except Exception as exc:
                logger.warning("[STAGE 4] AI proposal batch %d failed: %s", batch_num, exc)
                return {}

        hits: Dict[str, BusinessMeaningProposal] = {}
        for proposal in result.proposals:
            if proposal.record_key not in allowed_keys or not proposal.proposed_description.strip():
                continue
            proposal.evidence_ids = [
                item for item in proposal.evidence_ids if item in allowed_keys[proposal.record_key]
            ]
            hits[proposal.record_key] = proposal
        return hits

    batches = [rows[i : i + _BATCH_SIZE] for i in range(0, len(rows), _BATCH_SIZE)]
    if batches:
        logger.info(
            "[STAGE 4] Running %d AI proposal batch(es) for %d entities (concurrency=%d)",
            len(batches),
            len(rows),
            KB_STAGE4_BATCH_CONCURRENCY,
        )
        results = await asyncio.gather(*[
            _invoke_batch(batch_num, batch)
            for batch_num, batch in enumerate(batches, start=1)
        ])
        for partial in results:
            generated.update(partial)
    return generated


def apply_business_meaning(
    entity: Any,
    proposal: Optional[BusinessMeaningProposal],
    approved_context: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist the Stage 4 contract while preserving source/AI/approval separation."""
    if entity.approval_status in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value):
        return

    approved_context = approved_context or {}
    verified_source, evidence_ids = _source_evidence(entity)
    technical = build_technical_description(entity)
    ai_text = proposal.proposed_description.strip() if proposal else None
    ai_evidence = proposal.evidence_ids if proposal else []
    evidence_ids = list(dict.fromkeys([
        *evidence_ids,
        *ai_evidence,
        *(approved_context.get("evidence_ids") or []),
    ]))
    resolution = resolve_description(
        approved_semantic_definition=approved_context.get("approved_semantic_definition"),
        approved_glossary=approved_context.get("approved_glossary"),
        approved_business_rule=approved_context.get("approved_business_rule"),
        verified_source_description=entity.source_description if verified_source else None,
        ai_proposed_description=None if proposal and proposal.is_hypothesis else ai_text,
        llm_hypothesis=ai_text if proposal and proposal.is_hypothesis else None,
        physical_name=_physical_name(entity),
        ai_confidence=proposal.confidence if proposal else None,
        evidence_ids=evidence_ids,
    )

    entity.technical_description = technical
    entity.ai_proposed_description = ai_text
    entity.ai_description = ai_text  # temporary compatibility alias; never authoritative
    entity.business_description = resolution.text
    entity.description_source = resolution.source
    entity.description_confidence = resolution.confidence
    entity.evidence_ids_json = safe_json_dumps(evidence_ids)
    entity.approved_description = None

    evidence = safe_json_loads(entity.evidence_json, default={}) or {}
    if not isinstance(evidence, dict):
        evidence = {}
    evidence["description_authority"] = {
        "source_verified": verified_source,
        "proposal_generated_after_gate1": bool(proposal),
        "proposal_is_hypothesis": bool(proposal and proposal.is_hypothesis),
        "selected_source": resolution.source,
        "evidence_ids": evidence_ids,
        "approved_semantic_definition": approved_context.get("approved_semantic_definition"),
        "approved_glossary": approved_context.get("approved_glossary"),
        "approved_business_rule": approved_context.get("approved_business_rule"),
    }
    entity.evidence_json = safe_json_dumps(evidence)

    validation = safe_json_loads(entity.validation_json, default={}) or {}
    if not isinstance(validation, dict):
        validation = {}
    validation["stage4"] = {
        "source_ai_conflict": bool(
            verified_source and ai_text and entity.source_description.strip().casefold() != ai_text.casefold()
        ),
        "authority_source": resolution.source,
    }
    entity.validation_json = safe_json_dumps(validation)
    entity.updated_at = utcnow()


async def propose_and_stage_business_meanings(
    db: AsyncSession,
    *,
    entities: Iterable[Any],
    relationships: Iterable[Any],
    claims: Iterable[Any],
    llm: Any = None,
) -> Dict[str, int]:
    from models import KBKnowledgeEntity, KBKnowledgeRule

    entity_list = list(entities)
    if not entity_list:
        return {"entities": 0, "ai_proposals": 0, "verified_sources": 0, "hypotheses": 0}

    first = entity_list[0]
    record_keys = [entity.record_key for entity in entity_list if entity.record_key]
    prior_entities = list((await db.execute(
        select(KBKnowledgeEntity).where(
            KBKnowledgeEntity.company_code == first.company_code,
            KBKnowledgeEntity.connection_id == first.connection_id,
            KBKnowledgeEntity.record_key.in_(record_keys),
            KBKnowledgeEntity.is_current == 1,
            KBKnowledgeEntity.approval_status == ApprovalStatus.APPROVED.value,
        )
    )).scalars().all())
    prior_by_key = {entity.record_key: entity for entity in prior_entities}

    approved_rules = list((await db.execute(
        select(KBKnowledgeRule).where(
            KBKnowledgeRule.company_code == first.company_code,
            KBKnowledgeRule.connection_id == first.connection_id,
            KBKnowledgeRule.is_current == 1,
            KBKnowledgeRule.approval_status == ApprovalStatus.APPROVED.value,
            KBKnowledgeRule.rule_type.in_(["glossary", "business_rule"]),
        )
    )).scalars().all())
    rules_by_scope: Dict[tuple[str, Optional[str]], Dict[str, Any]] = {}
    for rule in approved_rules:
        key = (str(rule.target_table or "").casefold(), str(rule.target_column).casefold() if rule.target_column else None)
        slot = rules_by_scope.setdefault(key, {"evidence_ids": []})
        if rule.rule_type == "glossary" and rule.description:
            slot.setdefault("approved_glossary", rule.description)
        elif rule.rule_type == "business_rule" and rule.description:
            slot.setdefault("approved_business_rule", rule.description)
        claim_ids = safe_json_loads(rule.source_claim_ids_json, default=[]) or []
        if isinstance(claim_ids, list):
            slot["evidence_ids"] = list(dict.fromkeys([*slot["evidence_ids"], *claim_ids]))

    proposals = await generate_ai_proposals(
        entity_list, relationships=relationships, claims=claims, llm=llm
    )
    for entity in entity_list:
        scope = (
            str(entity.table_name or "").casefold(),
            str(entity.column_name).casefold() if entity.column_name else None,
        )
        approved_context = dict(rules_by_scope.get(scope, {}))
        prior = prior_by_key.get(entity.record_key)
        if prior and prior.approved_description:
            approved_context["approved_semantic_definition"] = prior.approved_description
            prior_ids = safe_json_loads(prior.evidence_ids_json, default=[]) or []
            approved_context["evidence_ids"] = list(dict.fromkeys([
                *(approved_context.get("evidence_ids") or []),
                *(prior_ids if isinstance(prior_ids, list) else []),
            ]))
        apply_business_meaning(entity, proposals.get(entity.record_key), approved_context)
    await db.flush()
    return {
        "entities": len(entity_list),
        "ai_proposals": len(proposals),
        "verified_sources": sum(1 for entity in entity_list if _source_evidence(entity)[0]),
        "hypotheses": sum(1 for proposal in proposals.values() if proposal.is_hypothesis),
    }
