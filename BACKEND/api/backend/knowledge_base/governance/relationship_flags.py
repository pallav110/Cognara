"""
Independent relationship validity flags.

Hard rule: every relationship carries:
  structural_valid, semantic_valid, approved, sql_safe

Human may set approved (business intent) only when structural_valid and
semantic_valid are already true. sql_safe requires all three.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel


# Findings a human cannot override via Gate 1 / final review.
NON_OVERRIDABLE_FINDING_CODES = frozenset(
    {
        "invalid_endpoint_document_claim",
        "type_incompatible",
        "semantic_key_mismatch",
        "low_referential_coverage",
        "high_null_coverage",
        "uniqueness_violation",
        "destructive_fanout",
        "cardinality_unsafe",
        "invalid_join_profile",
    }
)

STRUCTURAL_FAIL_CODES = frozenset(
    {
        "invalid_endpoint_document_claim",
        "type_incompatible",
        "low_referential_coverage",
        "high_null_coverage",
        "uniqueness_violation",
        "invalid_join_profile",
    }
)

SEMANTIC_FAIL_CODES = frozenset(
    {
        "semantic_key_mismatch",
        "destructive_fanout",
        "cardinality_unsafe",
    }
)

# Soft / business findings that may surface as Gate 1 choices.
BUSINESS_CLARIFICATION_FINDING_CODES = frozenset(
    {
        "multiple_valid_targets",
        "generic_key_without_discriminator",
        "document_claim_unverified",
        "identity_grain_ambiguous",
        "low_confidence",
        "orphan_join",
        "origin_disagreement",
    }
)


class RelationshipValidityFlags(BaseModel):
    structural_valid: bool = True
    semantic_valid: bool = True
    approved: bool = False
    sql_safe: bool = False

    def recompute(self) -> "RelationshipValidityFlags":
        self.sql_safe = bool(
            self.structural_valid and self.semantic_valid and self.approved
        )
        return self


def is_non_overridable(
    finding_code: Optional[str],
    status: Optional[str] = None,
) -> bool:
    code = str(finding_code or "").strip()
    if code in NON_OVERRIDABLE_FINDING_CODES:
        return True
    if str(status or "").lower() == "invalid":
        return True
    return False


def flags_for_finding(
    *,
    status: str,
    finding_code: str,
    approved: bool = False,
) -> RelationshipValidityFlags:
    """Derive independent flags from a validator outcome."""
    status_l = str(status or "").lower()
    code = str(finding_code or "").strip()

    structural_valid = True
    semantic_valid = True

    if status_l == "invalid" or code in NON_OVERRIDABLE_FINDING_CODES:
        if code in STRUCTURAL_FAIL_CODES or (
            status_l == "invalid" and code not in SEMANTIC_FAIL_CODES
        ):
            structural_valid = False
        if code in SEMANTIC_FAIL_CODES:
            semantic_valid = False
        # Unknown invalid codes → structural fail (safe default)
        if (
            status_l == "invalid"
            and code not in STRUCTURAL_FAIL_CODES
            and code not in SEMANTIC_FAIL_CODES
        ):
            structural_valid = False

    if not structural_valid or not semantic_valid:
        approved = False

    flags = RelationshipValidityFlags(
        structural_valid=structural_valid,
        semantic_valid=semantic_valid,
        approved=bool(approved) and structural_valid and semantic_valid,
    )
    return flags.recompute()


def merge_flags_into_validation_payload(
    validation: Dict[str, Any],
    *,
    approved: Optional[bool] = None,
) -> Dict[str, Any]:
    """Ensure validation_json carries the four independent flags."""
    payload = dict(validation or {})
    existing = payload.get("flags") if isinstance(payload.get("flags"), dict) else {}
    status = str(payload.get("status") or "")
    finding_code = str(payload.get("finding_code") or "")

    approved_val = (
        bool(approved)
        if approved is not None
        else bool(existing.get("approved", False))
    )
    flags = flags_for_finding(
        status=status,
        finding_code=finding_code,
        approved=approved_val,
    )
    if isinstance(existing, dict):
        if existing.get("structural_valid") is False:
            flags.structural_valid = False
        if existing.get("semantic_valid") is False:
            flags.semantic_valid = False
        flags.approved = bool(
            flags.structural_valid and flags.semantic_valid and approved_val
        )
        flags.recompute()

    payload["flags"] = flags.model_dump()
    return payload


def extract_flags(validation_json: Any) -> RelationshipValidityFlags:
    data = validation_json if isinstance(validation_json, dict) else {}
    raw = data.get("flags") if isinstance(data.get("flags"), dict) else {}
    flags = RelationshipValidityFlags(
        structural_valid=bool(raw.get("structural_valid", True)),
        semantic_valid=bool(raw.get("semantic_valid", True)),
        approved=bool(raw.get("approved", False)),
        sql_safe=bool(raw.get("sql_safe", False)),
    )
    return flags.recompute()


def apply_human_approval(validation: Dict[str, Any]) -> Dict[str, Any]:
    """
    Mark business approval. Raises ValueError if hard flags block it.
    """
    payload = merge_flags_into_validation_payload(validation, approved=False)
    flags = extract_flags(payload)
    if not flags.structural_valid or not flags.semantic_valid:
        raise ValueError(
            "Cannot approve relationship: structural_valid and semantic_valid "
            "must both be true before human approval"
        )
    if is_non_overridable(payload.get("finding_code"), payload.get("status")):
        raise ValueError(
            f"Cannot override non-overridable finding '{payload.get('finding_code')}'"
        )
    return merge_flags_into_validation_payload(payload, approved=True)
