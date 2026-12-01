"""
Governed Question Service for the KB Pipeline.

Transforms validator findings and ambiguous claims into structured ClarificationQuestion models
and persists them to kb_hitl_queue using queue_service primitives.
"""

import hashlib
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import Gate
from knowledge_base.governance.utils import canonical_json, utcnow
from knowledge_base.governance.expression_validator import ExpressionValidation
from knowledge_base.governance.metric_contract import metric_question_text
from knowledge_base.hitl.schemas import (
    ClarificationOption,
    ClarificationQuestion,
    InputContract,
)
from knowledge_base.hitl.queue_service import bulk_add_questions
from knowledge_base.governance.question_recommendation_service import (
    recommend_option,
    _normalize_gate1_options,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.relationship_validator import validate_relationship_candidate
from knowledge_base.governance.relationship_flags import (
    BUSINESS_CLARIFICATION_FINDING_CODES,
    NON_OVERRIDABLE_FINDING_CODES,
    is_non_overridable,
)
from models import KBKnowledgeRelationship, KBKnowledgeRule
from knowledge_base.governance.rule_validation import RULE_TYPE_TO_GATE2_DOMAIN


logger = logging.getLogger(__name__)

_TECHNICAL_COPY = re.compile(
    r"(?:\b(?:select|from|where|join|group\s+by|nullif|ifnull)\b|"
    r"\b[a-zA-Z_][\w]*\.[a-zA-Z_][\w]*\b|"
    r"\b[a-zA-Z]+_[a-zA-Z0-9_]+\b|->|=>|=)",
    re.IGNORECASE,
)


def _looks_technical(value: Any) -> bool:
    return bool(_TECHNICAL_COPY.search(str(value or "")))


def _friendly_name(value: Any, fallback: str = "this item") -> str:
    """Turn an internal name into short business copy without exposing a path."""
    text = str(value or "").strip()
    if not text or text.startswith(("rule:", "rel_", "entity:")):
        return fallback
    text = text.rsplit(".", 1)[-1].replace("_", " ").replace("-", " ")
    return " ".join(text.split()) or fallback


def generate_question_id(
    run_id: str,
    gate: str,
    round_num: int,
    subject_key: str,
    finding_code: str,
    claim_id: Optional[str] = None,
) -> str:
    """Generate a stable, deterministic question ID."""
    material = {
        "run_id": run_id,
        "gate": gate,
        "round": round_num,
        "subject_key": subject_key,
        "finding_code": finding_code,
        "claim_id": claim_id or "",
    }
    raw = canonical_json(material).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:24]
    return f"q_{digest}"


def _endpoint(table: Optional[str], column: Optional[str]) -> str:
    if table and column:
        return f"{table}.{column}"
    return ""


def _relationship_context(finding: Dict[str, Any]) -> Dict[str, str]:
    schema_reality = finding.get("schema_reality") or {}
    options = finding.get("options") or []
    first_value = options[0].get("value", {}) if options else {}

    return {
        "left_table": str(
            finding.get("left_table")
            or schema_reality.get("left_table")
            or schema_reality.get("source_table")
            or ""
        ),
        "left_column": str(
            finding.get("left_column")
            or schema_reality.get("left_column")
            or schema_reality.get("source_column")
            or ""
        ),
        "right_table": str(
            finding.get("right_table")
            or schema_reality.get("right_table")
            or schema_reality.get("target_table")
            or first_value.get("right_table")
            or ""
        ),
        "right_column": str(
            finding.get("right_column")
            or schema_reality.get("right_column")
            or schema_reality.get("target_column")
            or first_value.get("right_column")
            or ""
        ),
    }


def build_user_question_text(finding: Dict[str, Any]) -> str:
    """
    Business-facing Gate 1 prompt.

    Ask unresolved structural/business choices that change identity, grain, or
    query correctness — never "should AI guess X join Y?".
    """
    finding_code = str(finding.get("finding_code", "clarification_required"))
    ctx = _relationship_context(finding)
    entity = _business_entity_label(ctx["left_column"], ctx["left_table"])

    if finding_code == "multiple_valid_targets":
        existing_text = str(finding.get("question_text") or "").strip()
        # Prefer explicit business copy when already provided
        if existing_text and not _looks_technical(existing_text) and not existing_text.lower().startswith("should "):
            return existing_text
        return (
            f"How should {entity} records be identified across related business records?"
        )

    if finding_code in {
        "identity_grain_ambiguous",
        "generic_key_without_discriminator",
        "document_claim_unverified",
        "low_confidence",
        "orphan_join",
        "origin_disagreement",
    }:
        return (
            f"What should count as the same {entity} for business analysis?"
        )

    # Hard / technical findings should not reach Gate 1; keep a safe fallback.
    existing_text = str(finding.get("question_text") or "").strip()
    if existing_text and not _looks_technical(existing_text) and not existing_text.lower().startswith("should "):
        return existing_text
    return (
        f"Which business identity should be used for {entity} analysis?"
    )


def build_why_this_matters(finding: Dict[str, Any]) -> str:
    """Explain business impact of the Gate 1 choice."""
    if finding.get("why_this_matters"):
        return str(finding["why_this_matters"]).strip()
    ctx = _relationship_context(finding)
    entity = _business_entity_label(ctx["left_column"], ctx["left_table"])
    n = len(finding.get("options") or [])
    if n > 1:
        return (
            f"Rankings, repeat behavior, and contribution analysis for {entity} "
            f"change depending on which identity grain you choose among {n} candidates."
        )
    return (
        f"Customer-level and contribution metrics for {entity} change depending "
        "on whether this identity link is enabled."
    )


def _business_entity_label(column: str, table: str) -> str:
    col = (column or "").lower()
    tbl = (table or "").lower()
    tokens = (
        "customer",
        "client",
        "invoice",
        "product",
        "vendor",
        "supplier",
        "employee",
        "user",
        "account",
        "job",
        "payment",
        "order",
    )
    # Prefer column name (user_id → user) over table name (orders → order)
    for token in tokens:
        if token in col:
            return token
    for token in tokens:
        if token in tbl:
            return token
    if col:
        cleaned = col.replace("_", " ")
        for suffix in (" id", " key", " code", " fk", " uuid"):
            if cleaned.endswith(suffix):
                cleaned = cleaned[: -len(suffix)]
        return cleaned.strip() or "record"
    return "record"


def build_user_option_label(finding: Dict[str, Any], option: Dict[str, Any]) -> str:
    """Business-facing option labels (identity grain), not 'Yes, use a.b = c.d'."""
    value = option.get("value") or {}
    action = ""
    if isinstance(value, dict):
        action = str(value.get("action") or "").strip()
        if action == "reject":
            return "Do not enable this link yet — needs review"
        if action == "needs_review":
            return "Needs review: do not use this identity for analytics yet"

    # Prefer explicit business label when already set and not technical join text
    existing = str(option.get("label") or "").strip()
    if existing and not _looks_technical(existing) and not existing.lower().startswith("yes, use"):
        return existing

    ctx = _relationship_context(finding)
    entity = _business_entity_label(ctx["left_column"], ctx["left_table"])
    right_table = ""
    right_column = ""
    if isinstance(value, dict):
        right_table = str(value.get("right_table") or "")
        right_column = str(value.get("right_column") or "")

    right_entity = _business_entity_label(right_column, right_table)
    # Stable vs record-level heuristics
    rc = right_column.lower()
    if any(tok in rc for tok in ("unique", "stable", "account", "master")):
        return (
            f"Stable {entity} identity — treat matching business records as one "
            f"{entity}, even when details change"
        )
    if any(tok in rc for tok in ("_id", "id", "key", "code")):
        return (
            f"Order-linked {right_entity} record — keep each related business "
            "record separate"
        )
    if right_table and right_column:
        return f"Use the related {right_entity} record as the {entity} grouping"
    return existing or str(option.get("option_id") or "Select this option")


_PLACEHOLDER_QUESTION = {
    "What business meaning should be used for this relationship?",
    "What should this business definition mean?",
}
_PLACEHOLDER_OPTION = re.compile(r"^Business option \d+$", re.IGNORECASE)


def _question_as_finding(question: ClarificationQuestion) -> Dict[str, Any]:
    """Minimal finding-shaped dict so Gate 1 copy helpers can rebuild public text."""
    return {
        "finding_code": question.finding_code,
        "question_text": question.question_text,
        "why_this_matters": question.why_this_matters,
        "schema_reality": question.schema_reality or {},
        "subject_key": question.subject_key,
        "options": [
            {
                "option_id": option.option_id,
                "label": option.label,
                "value": option.value or {},
                "evidence": option.evidence or {},
            }
            for option in question.options
        ],
    }


def _fallback_option_label(
    question: ClarificationQuestion,
    option: ClarificationOption,
    finding: Dict[str, Any],
    index: int,
) -> str:
    """Use Gate 1 label builders only when persisted label is unusable."""
    label = str(option.label or "").strip()
    if label and not _looks_technical(label) and not _PLACEHOLDER_OPTION.match(label):
        return label

    if question.gate == Gate.JOIN_CLARIFICATION.value:
        return build_user_option_label(
            finding,
            {
                "option_id": option.option_id,
                "label": option.label,
                "value": option.value or {},
            },
        )

    value = option.value if isinstance(option.value, dict) else {}
    action = str(value.get("action") or "").strip()
    if action == "reject":
        return "Reject this proposal"
    if action == "needs_review":
        return "Needs business-owner review"
    return label or f"Option {index}"


def business_safe_question_payload(question: ClarificationQuestion) -> Dict[str, Any]:
    """Public HITL payload. Technical evidence remains only in the persisted question.

    Prefers persisted business-safe copy. Gate 1 builders are fallback only when
    question/option text is missing, technical, or a known placeholder.
    """
    finding = _question_as_finding(question)

    recommendation_reason = None
    if question.recommended_option_id:
        persisted_reason = str(question.recommendation_reason or "").strip()
        recommendation_reason = (
            persisted_reason
            if persisted_reason and not _looks_technical(persisted_reason)
            else "Recommended because it best matches the available verified evidence."
        )

    question_text = str(question.question_text or "").strip()
    if (
        not question_text
        or _looks_technical(question_text)
        or question_text in _PLACEHOLDER_QUESTION
    ):
        if question.gate == Gate.JOIN_CLARIFICATION.value:
            question_text = build_user_question_text(finding)
        else:
            question_text = "What should this business definition mean?"

    why_this_matters = str(question.why_this_matters or "").strip() or None
    if not why_this_matters or _looks_technical(why_this_matters):
        if question.gate == Gate.JOIN_CLARIFICATION.value:
            # Builder prefers finding.why_this_matters when set — clear technical copy first.
            why_this_matters = build_why_this_matters(
                {**finding, "why_this_matters": None}
            )
        else:
            why_this_matters = (
                "This choice changes how business results are grouped and calculated."
            )

    options: List[Dict[str, Any]] = [
        {
            "option_id": option.option_id,
            "label": _fallback_option_label(question, option, finding, index),
            "rank": option.rank,
            "is_recommended": option.is_recommended,
            "recommendation_reason": (
                recommendation_reason if option.is_recommended else None
            ),
        }
        for index, option in enumerate(question.options, start=1)
    ]

    # Soft exit when sanitization left nothing selectable
    if not options and question.gate == Gate.JOIN_CLARIFICATION.value:
        options = [
            {
                "option_id": "__needs_review__",
                "label": "Needs review: do not use this identity for analytics yet",
                "rank": 999,
                "is_recommended": False,
                "recommendation_reason": None,
            }
        ]

    input_contract = question.input_contract.model_dump()
    if options:
        allowed = list(input_contract.get("allow_option_ids") or [])
        for option in options:
            if option["option_id"] not in allowed:
                allowed.append(option["option_id"])
        input_contract["allow_option_ids"] = allowed

    return {
        "question_id": question.question_id,
        "gate": question.gate,
        "round": question.round,
        "domain": question.domain,
        "blocking": question.blocking,
        "question_text": question_text,
        "why_this_matters": why_this_matters,
        "options": options,
        "input_contract": input_contract,
        "recommended_option_id": question.recommended_option_id,
        "recommendation_confidence": question.recommendation_confidence,
        "recommendation_reason": recommendation_reason,
    }


def _filter_catalog_invalid_gate1_options(
    finding: Dict[str, Any],
    raw_options: List[Dict[str, Any]],
    catalog: Optional[SchemaCatalog],
) -> List[Dict[str, Any]]:
    if catalog is None:
        return [dict(option) for option in raw_options]

    context = _relationship_context(finding)
    schema_option_count = sum(
        1
        for option in raw_options
        if isinstance(option.get("value"), dict)
        and option["value"].get("right_table")
        and option["value"].get("right_column")
    )
    valid_options: List[Dict[str, Any]] = []

    for option in raw_options:
        value = option.get("value") or {}
        if not isinstance(value, dict) or not value.get("right_table") or not value.get("right_column"):
            valid_options.append(dict(option))
            continue

        evidence = option.get("evidence") or {}
        candidate = {
            "left_table": context["left_table"] or value.get("left_table", ""),
            "left_column": context["left_column"] or value.get("left_column", ""),
            "right_table": value.get("right_table", ""),
            "right_column": value.get("right_column", ""),
            "relationship_type": (
                value.get("relationship_type")
                or evidence.get("edge_type")
                or finding.get("relationship_type")
                or "INFERRED"
            ),
            "origin": value.get("origin") or evidence.get("origin") or finding.get("origin"),
            "is_ddl_backed": bool(value.get("is_ddl_backed") or evidence.get("is_ddl_backed")),
            "has_multiple_candidates": schema_option_count > 1,
            "confidence": value.get("confidence", evidence.get("confidence", finding.get("confidence", 0.0))),
        }
        validation = validate_relationship_candidate(catalog, candidate)
        if validation.status == "invalid":
            logger.warning(
                "Excluded invalid Gate 1 option %s for %s: %s",
                option.get("option_id"),
                finding.get("subject_key"),
                validation.reason,
            )
            continue

        option_copy = dict(option)
        option_copy["evidence"] = {
            **evidence,
            "catalog_validation_status": validation.status,
            "catalog_validation_reason": validation.reason,
            "catalog_validation_finding_code": validation.finding_code,
        }
        valid_options.append(option_copy)

    return valid_options


def sanitize_gate1_question(
    question: ClarificationQuestion,
    *,
    catalog: SchemaCatalog,
    relationships: Dict[int, KBKnowledgeRelationship],
) -> ClarificationQuestion:
    """Remove stale relationship options that fail today's deterministic validator."""
    linked_ids = question.linked_ids or ([question.linked_id] if question.linked_id else [])
    linked = [relationships[rid] for rid in linked_ids if rid in relationships]
    if question.linked_kind != "relationship" or not linked:
        return question

    safe_options: List[ClarificationOption] = []
    for option in question.options:
        value = option.value or {}
        action = str(value.get("action") or "") if isinstance(value, dict) else ""
        if action in {"reject", "needs_review"}:
            safe_options.append(option)
            continue

        right_table = str(value.get("right_table") or "")
        right_column = str(value.get("right_column") or "")
        relationship = next(
            (
                rel for rel in linked
                if len(linked) == 1
                or (rel.right_table == right_table and rel.right_column == right_column)
            ),
            None,
        )
        if relationship is None:
            continue

        validation = validate_relationship_candidate(catalog, {
            "left_table": relationship.left_table,
            "left_column": relationship.left_column,
            "right_table": right_table or relationship.right_table,
            "right_column": right_column or relationship.right_column,
            "relationship_type": "USER_CONFIRMED",
        })
        if validation.status == "invalid" or is_non_overridable(
            validation.finding_code, validation.status
        ):
            logger.warning(
                "Removed stale unsafe Gate 1 option question_id=%s option_id=%s finding_code=%s",
                question.question_id,
                option.option_id,
                validation.finding_code,
            )
            continue
        safe_options.append(option)

    safe_ids = {option.option_id for option in safe_options}
    recommendation_survives = question.recommended_option_id in safe_ids
    for option in safe_options:
        option.is_recommended = recommendation_survives and option.option_id == question.recommended_option_id
        if not option.is_recommended:
            option.recommendation_reason = None

    return question.model_copy(update={
        "options": safe_options,
        "input_contract": question.input_contract.model_copy(update={
            "allow_option_ids": [option.option_id for option in safe_options],
        }),
        "recommended_option_id": question.recommended_option_id if recommendation_survives else None,
        "recommendation_source": question.recommendation_source if recommendation_survives else None,
        "recommendation_confidence": question.recommendation_confidence if recommendation_survives else None,
        "recommendation_reason": question.recommendation_reason if recommendation_survives else None,
    })


async def generate_and_persist_gate1_questions(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    findings: List[Dict[str, Any]],
    round_num: int = 1,
    catalog: Optional[SchemaCatalog] = None,
) -> int:
    """
    Transform Gate 1 findings into ClarificationQuestion models and persist to kb_hitl_queue.
    Finding dict format expected:
        {
            "subject_key": str,          # e.g. "entity:column:orders:cust_id" or "rel_..."
            "finding_code": str,         # "multiple_valid_targets", "invalid_endpoint", etc.
            "question_text": str,
            "claim_id": Optional[str],
            "linked_kind": Optional[str], # "entity" | "relationship" | "rule"
            "linked_id": Optional[int],
            "options": List[dict],        # [{"option_id": "opt1", "label": "...", "value": {...}}]
            "allow_custom": bool,
        }
    """
    if not findings:
        return 0

    def _relevant_tables(f: dict) -> str:
        tables = set()
        sr = f.get("schema_reality") or {}
        lt = sr.get("left_table")
        if lt:
            tables.add(lt)
        for opt in (f.get("options") or []):
            val = opt.get("value") or {}
            rt = val.get("right_table") if isinstance(val, dict) else None
            if rt:
                tables.add(rt)
        if catalog:
            return catalog.render_tables_ddl(tables)
        return ""

    queue_rows = []
    for f in findings:
        finding_code = f.get("finding_code", "clarification_required")
        if finding_code == "declared_fk_valid":
            continue
        # Hard structural/semantic failures are never Gate 1 questions
        if finding_code in NON_OVERRIDABLE_FINDING_CODES or is_non_overridable(
            finding_code, f.get("status")
        ):
            logger.info(
                "Skipping non-overridable finding %s for subject %s — not a Gate 1 question",
                finding_code,
                f.get("subject_key"),
            )
            continue

        subject_key = str(f.get("subject_key", "unknown"))
        claim_id = f.get("claim_id")
        linked_kind = f.get("linked_kind")
        linked_id = f.get("linked_id")
        raw_lids = f.get("linked_ids")
        linked_ids = [x for x in raw_lids if x is not None] if raw_lids else None

        q_id = generate_question_id(
            run_id=run_id,
            gate=Gate.JOIN_CLARIFICATION.value,
            round_num=round_num,
            subject_key=subject_key,
            finding_code=finding_code,
            claim_id=claim_id,
        )

        raw_opts = f.get("options", [])
        catalog_valid_opts = _filter_catalog_invalid_gate1_options(f, raw_opts, catalog)
        if not catalog_valid_opts:
            logger.info(
                "Skipping Gate 1 subject %s — no structurally valid options remain",
                subject_key,
            )
            continue
        normalized_opts = _normalize_gate1_options(f, catalog_valid_opts)

        # Always offer a soft "needs review" exit for business identity questions
        if not any(
            isinstance(o.get("value"), dict) and o["value"].get("action") == "needs_review"
            for o in normalized_opts
        ):
            normalized_opts.append({
                "option_id": "__needs_review__",
                "label": "Needs review: do not use this identity for analytics yet",
                "value": {"action": "needs_review"},
                "evidence": {"origin": "system"},
                "_rank": 999,
            })

        parsed_opts = [
            ClarificationOption(
                option_id=opt["option_id"],
                label=build_user_option_label(f, opt),
                value=opt["value"],
                evidence=opt.get("evidence", {}),
                rank=opt.get("_rank", 0),
            )
            for opt in normalized_opts
        ]

        opt_ids = [o.option_id for o in parsed_opts]
        allow_custom = bool(f.get("allow_custom", False))

        evidence_bits = []
        if f.get("evidence_summary"):
            evidence_bits.append(str(f["evidence_summary"]))
        for opt in parsed_opts[:3]:
            ev = opt.evidence or {}
            if ev.get("catalog_validation_reason"):
                evidence_bits.append(str(ev["catalog_validation_reason"]))
            elif ev.get("origin"):
                evidence_bits.append(f"candidate origin={ev.get('origin')}")

        question_draft = ClarificationQuestion(
            question_id=q_id,
            run_id=run_id,
            gate=Gate.JOIN_CLARIFICATION.value,
            round=round_num,
            domain="relationship",
            subject_key=subject_key,
            claim_id=claim_id,
            linked_kind=linked_kind,
            linked_id=linked_id,
            linked_ids=linked_ids,
            blocking=True,
            finding_code=finding_code,
            question_text=build_user_question_text(f),
            why_this_matters=build_why_this_matters(f),
            evidence_summary="; ".join(evidence_bits) if evidence_bits else None,
            doc_claim=f.get("doc_claim"),
            source_excerpt=f.get("source_excerpt"),
            schema_reality=f.get("schema_reality", {}),
            options=parsed_opts,
            input_contract=InputContract(
                allow_option_ids=opt_ids,
                allow_structured_value=allow_custom,
                allow_other=True,
                other_input_type="text",
                other_max_length=1000,
            ),
        )

        f_ddl = _relevant_tables(f)
        recommendable = [
            opt for opt in parsed_opts
            if (opt.evidence or {}).get("catalog_validation_finding_code")
            not in NON_OVERRIDABLE_FINDING_CODES
            and (opt.value or {}).get("action") != "needs_review"
        ]
        rec_result = await recommend_option(question_draft, recommendable, ddl_context=f_ddl)
        rec_id = rec_result.get("recommended_option_id")
        if rec_id not in {option.option_id for option in recommendable}:
            rec_id = None
            rec_result = {}
        for opt in question_draft.options:
            opt.is_recommended = (opt.option_id == rec_id)
            if opt.is_recommended:
                opt.recommendation_reason = rec_result.get("reason")

        question_draft.options.sort(key=lambda o: (0 if o.is_recommended else 1, o.rank))

        question_model = question_draft.model_copy(update={
            "recommended_option_id": rec_id,
            "recommendation_source": rec_result.get("source"),
            "recommendation_confidence": rec_result.get("confidence"),
            "recommendation_reason": rec_result.get("reason"),
        })

        queue_rows.append({
            "company_code": company_code,
            "connection_id": connection_id,
            "run_id": run_id,
            "gate": Gate.JOIN_CLARIFICATION.value,
            "round": round_num,
            "question_type": finding_code,
            "domain": "relationship",
            "subject_key": subject_key,
            "claim_id": claim_id,
            "linked_kind": linked_kind,
            "linked_id": linked_id,
            "blocking": 1,
            "question_id": q_id,
            "payload_json": question_model.model_dump_json(),
        })

    return await bulk_add_questions(db, queue_rows)

# ---------------------------------------------------------------------------
# Gate 2 finding code → domain / action map
# ---------------------------------------------------------------------------

_FINDING_TO_DOMAIN: Dict[str, str] = {
    "unknown_identifier": "metric",
    "ambiguous_identifier": "metric",
    "conflicting_metric_definition": "metric",
    "division_by_zero_warning": "metric",
    "missing_kpi_metric_binding": "kpi",
    "invalid_rule_dependency": "business_rule",
    "business_clarification_required": "business_rule",
}

_FINDING_ALLOWED_ACTIONS: Dict[str, List[str]] = {
    "unknown_identifier": ["provide", "reject"],
    "ambiguous_identifier": ["select", "reject"],
    "conflicting_metric_definition": ["select", "provide", "reject"],
    "division_by_zero_warning": ["provide", "reject"],
    "missing_kpi_metric_binding": ["select", "reject"],
    "invalid_rule_dependency": ["provide", "reject"],
    "semantic_agent_flag": ["select", "provide", "reject"],
    "business_clarification_required": ["select", "reject"],
}


def _build_gate2_question_text(
    finding_code: str,
    rule: Any,
    validation: Any,
) -> str:
    """Build a human-readable question text from a finding code and validation context."""
    rule_name = _friendly_name(getattr(rule, "rule_name", None), "this business definition")
    rule_info = f"“{rule_name}”"

    if finding_code.startswith("metric_") and finding_code.endswith("_unresolved"):
        missing_field = finding_code[len("metric_") : -len("_unresolved")]
        return metric_question_text(str(rule_name), missing_field)

    if finding_code == "unknown_identifier":
        return (
            f"How should {rule_info} be calculated using the approved business definition? "
            "Provide the governed calculation or reject this proposal."
        )

    if finding_code == "ambiguous_identifier":
        return (
            f"Which approved business calculation should {rule_info} use? "
            "Select a candidate calculation or provide the governed definition."
        )

    if finding_code == "division_by_zero_warning":
        return (
            f"How should {rule_info} behave when the comparison amount is zero? "
            "Choose the intended business result or request business-owner review."
        )

    if finding_code in ("conflicting_metric_definition",):
        return (
            f"What should {rule_info} mean? Choose the correct business definition, "
            "provide another definition, or request business-owner review."
        )

    if finding_code == "missing_kpi_metric_binding":
        return (
            f"Which approved business measure should {rule_info} track? "
            "Choose a compatible measure or request business-owner review."
        )

    if finding_code == "invalid_rule_dependency":
        return (
            f"What business condition should {rule_info} depend on? "
            "Provide the intended rule or request business-owner review."
        )

    return f"Please review {rule_info} and choose the appropriate action."


def _build_gate2_options(
    finding_code: str,
    rule: Any,
    validation: Any,
) -> List[ClarificationOption]:
    """Build ClarificationOption list for Gate 2 questions that support 'select'."""
    options: List[ClarificationOption] = []

    bindings = getattr(validation, "bindings", None)
    if finding_code == "ambiguous_identifier" and bindings:
        for i, b in enumerate(validation.bindings):
            if not b.ambiguous_candidates:
                continue
            for j, cand in enumerate(b.ambiguous_candidates):
                opt_id = f"binding_{b.identifier}_{j}"
                tbl = cand.get("table", cand.get("resolved_table", ""))
                col = cand.get("column", cand.get("resolved_column", ""))
                label = f"Use candidate calculation {len(options) + 1}"
                options.append(ClarificationOption(
                    option_id=opt_id,
                    label=label,
                    value={"identifier": b.identifier, "table": tbl, "column": col},
                    evidence={"finding_code": finding_code},
                ))

    if finding_code.startswith("metric_") and finding_code.endswith("_unresolved"):
        options.append(ClarificationOption(
            option_id="needs_business_review",
            label="Needs business-owner review — keep this metric unresolved",
            value={"action": "needs_review"},
            evidence={"finding_code": finding_code},
        ))

    if finding_code == "missing_kpi_metric_binding":
        # Single placeholder until agent-run metrics are available
        options.append(ClarificationOption(
            option_id="no_compatible_metrics",
            label="No compatible metrics found — rejecting",
            value={"action": "reject"},
            evidence={"finding_code": finding_code},
        ))

    return options


def _build_input_contract(
    finding_code: str,
    options: List[ClarificationOption],
    domain_override: Optional[str] = None,
) -> InputContract:
    """Build InputContract reflecting allowed actions for a finding code."""
    allowed = _FINDING_ALLOWED_ACTIONS.get(finding_code, ["select", "reject"])
    if finding_code.startswith("metric_") and finding_code.endswith("_unresolved"):
        allowed = ["select", "provide", "reject"]
    allow_structured = "provide" in allowed
    schema_name = None
    domain = domain_override or _FINDING_TO_DOMAIN.get(finding_code)
    if finding_code.startswith("metric_") and finding_code.endswith("_unresolved"):
        domain = "metric"
    if allow_structured:
        if domain == "metric":
            schema_name = "MetricFormulaInput"
        elif domain == "kpi":
            schema_name = "KpiBindingInput"
        elif domain == "business_rule":
            schema_name = "BusinessRuleInput"
        elif domain == "glossary":
            schema_name = "GlossaryDefinitionInput"

    return InputContract(
        allow_option_ids=[o.option_id for o in options],
        allow_structured_value=allow_structured,
        schema_name=schema_name,
    )


async def generate_and_persist_gate2_questions(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    round_num: int = 1,
    round: Optional[int] = None,
    validations: Optional[List[Tuple[KBKnowledgeRule, ExpressionValidation]]] = None,
    conflict_groups: Optional[List[Dict[str, Any]]] = None,
    supersedes_question_id: Optional[str] = None,
) -> int:
    """
    Generate Gate 2 (semantic_clarification) questions from expression validation
    findings and optional Agent 12 conflict groups.

    For each (rule, validation) pair, creates one question per finding code.
    Deduplicates on (run_id, gate, round, subject_key, finding_code, claim_id).

    Returns count of new blocking questions created.
    """
    if not validations and not conflict_groups:
        return 0

    actual_round = round if round is not None else round_num
    queue_rows = []

    if validations:
        for rule, validation in validations:
            if validation.status in ("valid", "valid_with_warning", "accepted"):
                continue

            finding_codes = getattr(validation, "finding_codes", None) or (
                [getattr(validation, "finding_code")] if getattr(validation, "finding_code", None) else []
            )

            for finding_code in finding_codes:
                if not finding_code:
                    continue
                # Soft metric checklist gaps are autofilled/parked — never ask.
                code = str(finding_code)
                if code.startswith("metric_") and code.endswith("_unresolved"):
                    continue

                subject_key = rule.record_key or f"{rule.rule_type}:{rule.rule_name}"
                q_id = generate_question_id(
                    run_id=run_id,
                    gate=Gate.SEMANTIC_CLARIFICATION.value,
                    round_num=actual_round,
                    subject_key=subject_key,
                    finding_code=finding_code,
                )

                domain = RULE_TYPE_TO_GATE2_DOMAIN.get(
                    getattr(rule, "rule_type", ""),
                    _FINDING_TO_DOMAIN.get(
                        finding_code, getattr(rule, "rule_type", "relationship")
                    ),
                )
                options = _build_gate2_options(finding_code, rule, validation)
                question_text = _build_gate2_question_text(finding_code, rule, validation)
                input_contract = _build_input_contract(finding_code, options)
                linked_kind = "relationship" if hasattr(rule, "left_table") or not hasattr(rule, "rule_type") else "rule"

                question_model = ClarificationQuestion(
                    question_id=q_id,
                    run_id=run_id,
                    gate=Gate.SEMANTIC_CLARIFICATION.value,
                    round=actual_round,
                    domain=domain,
                    subject_key=subject_key,
                    linked_kind=linked_kind,
                    linked_id=rule.id,
                    blocking=True,
                    finding_code=finding_code,
                    question_text=question_text,
                    options=options,
                    input_contract=input_contract,
                    schema_reality={
                        "finding_code": finding_code,
                        "validation_status": validation.status,
                        "formula_sql": getattr(rule, "formula_sql", None),
                        "dependency_keys": getattr(validation, "dependency_keys", []),
                        "errors": getattr(validation, "errors", [getattr(validation, "reason", "")]),
                        "warnings": getattr(validation, "warnings", []),
                    },
                )

                queue_rows.append({
                    "company_code": company_code,
                    "connection_id": connection_id,
                    "run_id": run_id,
                    "gate": Gate.SEMANTIC_CLARIFICATION.value,
                    "round": actual_round,
                    "question_type": finding_code,
                    "domain": domain,
                    "subject_key": subject_key,
                    "linked_kind": linked_kind,
                    "linked_id": rule.id,
                    "blocking": 1,
                    "question_id": q_id,
                    "payload_json": question_model.model_dump_json(),
                    "supersedes_question_id": supersedes_question_id,
                })

    if conflict_groups:
        for group in conflict_groups:
            finding_code = group.get("finding_code", "semantic_agent_flag")
            subject_key = str(group.get("subject_key", group.get("record_key", "conflict_group")))
            group_domain = group.get("domain") or _FINDING_TO_DOMAIN.get(finding_code, "metric")

            q_id = generate_question_id(
                run_id=run_id,
                gate=Gate.SEMANTIC_CLARIFICATION.value,
                round_num=actual_round,
                subject_key=subject_key,
                finding_code=finding_code,
            )

            question_text = group.get(
                "question_text",
                f"Semantic agent flagged an issue for '{subject_key}'. Review the evidence below.",
            )
            raw_opts = group.get("options", [])
            parsed_opts = [
                ClarificationOption(
                    option_id=opt["option_id"],
                    label=opt.get("label", opt["option_id"]),
                    value=opt.get("value", {}),
                    evidence=opt.get("evidence", {}),
                )
                for opt in raw_opts
            ]

            question_model = ClarificationQuestion(
                question_id=q_id,
                run_id=run_id,
                gate=Gate.SEMANTIC_CLARIFICATION.value,
                round=actual_round,
                domain=group_domain,
                subject_key=subject_key,
                linked_kind="rule",
                linked_id=group.get("linked_id"),
                blocking=True,
                finding_code=finding_code,
                question_text=question_text,
                options=parsed_opts,
                input_contract=_build_input_contract(
                    finding_code, parsed_opts, domain_override=group_domain
                ),
                schema_reality=group.get("schema_reality", {}),
            )

            queue_rows.append({
                "company_code": company_code,
                "connection_id": connection_id,
                "run_id": run_id,
                "gate": Gate.SEMANTIC_CLARIFICATION.value,
                "round": actual_round,
                "question_type": finding_code,
                "domain": group_domain,
                "subject_key": subject_key,
                "linked_kind": "rule",
                "linked_id": group.get("linked_id"),
                "blocking": 1,
                "question_id": q_id,
                "payload_json": question_model.model_dump_json(),
                "supersedes_question_id": supersedes_question_id,
            })

    if not queue_rows:
        return 0

    return await bulk_add_questions(db, queue_rows)
