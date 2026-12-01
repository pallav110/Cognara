"""
Governed Relationship Validator for the KB Pipeline.

Validates proposed joins and document relationship claims against a SchemaCatalog.
Every result carries independent flags:
  structural_valid, semantic_valid, approved, sql_safe

Hard failures (missing endpoints, type mismatch, identifier-to-description,
low referential coverage, destructive fanout, …) are status=invalid and
non-overridable by human approval.
"""

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from knowledge_base.governance.schema_catalog import SchemaCatalog, ColumnSpec
from knowledge_base.governance.relationship_flags import (
    RelationshipValidityFlags,
    flags_for_finding,
)
from knowledge_base.governance.join_profile import parse_join_profile, evaluate_join_profile


SEMANTIC_KEY_MISMATCH = "semantic_key_mismatch"

# Copied from agent3 ROLE_SUFFIXES and agent2 _IDENTIFIER_HINTS so governance
# does not import agent modules.
_ROLE_SUFFIXES = ("_fk", "_id", "_key", "_ref", "_code", "_uuid", "_no", "_num")
_IDENTIFIER_HINTS = {"id", "key", "code", "emp_no", "uuid", "num", "no"}


def is_identifier_column(spec: ColumnSpec) -> bool:
    """True when the column is a PK/unique key or uses an identifier name pattern."""
    if spec.is_primary_key or spec.is_unique:
        return True
    name = str(spec.name or "").lower().strip()
    if not name:
        return False
    for sfx in _ROLE_SUFFIXES:
        if name.endswith(sfx) and len(name) > len(sfx):
            return True
    tokens = set(name.split("_"))
    return bool(tokens & _IDENTIFIER_HINTS)


class ValidationResult(BaseModel):
    status: str = Field(
        ...,
        description="'accepted' | 'clarification_required' | 'invalid' | 'rejected'",
    )
    finding_code: str = Field(..., description="Finding code")
    reason: str = Field(..., description="Human readable explanation")
    details: Dict[str, Any] = Field(default_factory=dict)
    flags: RelationshipValidityFlags = Field(default_factory=RelationshipValidityFlags)


def _result(
    *,
    status: str,
    finding_code: str,
    reason: str,
    details: Optional[Dict[str, Any]] = None,
    approved: bool = False,
) -> ValidationResult:
    flags = flags_for_finding(status=status, finding_code=finding_code, approved=approved)
    return ValidationResult(
        status=status,
        finding_code=finding_code,
        reason=reason,
        details=details or {},
        flags=flags,
    )


def validate_relationship_candidate(
    catalog: SchemaCatalog,
    candidate: Dict[str, Any],
) -> ValidationResult:
    """
    Validate a single relationship candidate against SchemaCatalog.

    Candidate expected shape:
        {
            "left_table": str,
            "left_column": str,
            "right_table": str,
            "right_column": str,
            "relationship_type": Optional[str],
            "confidence": Optional[float],
            "join_profile": Optional[dict],
        }
    """
    left_table = str(candidate.get("left_table", "")).strip()
    left_column = str(candidate.get("left_column", "")).strip()
    right_table = str(candidate.get("right_table", "")).strip()
    right_column = str(candidate.get("right_column", "")).strip()
    rel_type = str(
        candidate.get("relationship_type")
        or candidate.get("edge_type")
        or candidate.get("type")
        or "INFERRED"
    ).upper()
    origin = str(candidate.get("origin") or "").lower()
    is_ddl_backed = bool(candidate.get("is_ddl_backed"))

    # 1. Endpoint existence
    if not catalog.has_endpoint(left_table, left_column):
        return _result(
            status="invalid",
            finding_code="invalid_endpoint_document_claim",
            reason=(
                f"Left endpoint '{left_table}.{left_column}' does not exist "
                "in schema snapshot"
            ),
            details={"missing_endpoint": f"{left_table}.{left_column}"},
        )

    if not catalog.has_endpoint(right_table, right_column):
        return _result(
            status="invalid",
            finding_code="invalid_endpoint_document_claim",
            reason=(
                f"Right endpoint '{right_table}.{right_column}' does not exist "
                "in schema snapshot"
            ),
            details={"missing_endpoint": f"{right_table}.{right_column}"},
        )

    l_spec = catalog.require_column(left_table, left_column)
    r_spec = catalog.require_column(right_table, right_column)

    # 2. Type-family compatibility
    if l_spec.type_family != "unknown" and r_spec.type_family != "unknown":
        if l_spec.type_family != r_spec.type_family:
            return _result(
                status="invalid",
                finding_code="type_incompatible",
                reason=(
                    f"Type family mismatch: {left_table}.{left_column} "
                    f"({l_spec.type_family}) vs {right_table}.{right_column} "
                    f"({r_spec.type_family})"
                ),
                details={
                    "left_type": l_spec.type_family,
                    "right_type": r_spec.type_family,
                },
            )

    # 3. Declared DDL foreign key detection
    is_declared_fk = rel_type == "DDL_FOREIGN_KEY" or origin == "ddl" or is_ddl_backed
    if not is_declared_fk:
        for fk in catalog.foreign_keys:
            if (
                catalog.tables.get(left_table)
                and catalog.tables.get(right_table)
                and fk.left_table.lower() == left_table.lower()
                and fk.right_table.lower() == right_table.lower()
                and left_column.lower() in [c.lower() for c in fk.left_columns]
                and right_column.lower() in [c.lower() for c in fk.right_columns]
            ):
                is_declared_fk = True
                break

    # 4. Identifier / key semantics — non-overridable
    left_is_id = is_identifier_column(l_spec)
    right_is_id = is_identifier_column(r_spec)
    if not is_declared_fk and left_is_id != right_is_id:
        id_side = (
            f"{left_table}.{left_column}" if left_is_id else f"{right_table}.{right_column}"
        )
        other_side = (
            f"{right_table}.{right_column}" if left_is_id else f"{left_table}.{left_column}"
        )
        return _result(
            status="invalid",
            finding_code=SEMANTIC_KEY_MISMATCH,
            reason=(
                f"Identifier/non-identifier mismatch: '{id_side}' looks like a join key "
                f"but '{other_side}' does not. Human approval cannot override this."
            ),
            details={
                "left_is_identifier": left_is_id,
                "right_is_identifier": right_is_id,
            },
        )

    # 5. Profile-based checks when sampled stats present.
    # Declared DDL FKs ignore sampled referential failures, but null coverage,
    # uniqueness and fanout remain analytical safety checks.
    profile_raw = candidate.get("join_profile") or candidate.get("technical_evidence")
    profile = parse_join_profile(profile_raw)
    if profile_raw and profile is None:
        return _result(
            status="invalid",
            finding_code="invalid_join_profile",
            reason="Relationship evidence is malformed and cannot be validated safely",
        )
    if profile is not None:
        profile_res = evaluate_join_profile(
            profile,
            trust_declared_fk=is_declared_fk,
        )
        if not profile_res.ok:
            return _result(
                status="invalid",
                finding_code=str(profile_res.finding_code),
                reason=str(profile_res.reason),
                details=profile_res.details,
            )

    if is_declared_fk:
        return _result(
            status="accepted",
            finding_code="declared_fk_valid",
            reason=(
                f"Relationship '{left_table}.{left_column} -> {right_table}.{right_column}' "
                "is backed by declared DDL foreign key"
            ),
            details={
                "is_declared_fk": True,
                "join_profile": profile.model_dump(exclude_none=True) if profile else {},
            },
        )

    has_multiple = bool(candidate.get("has_multiple_candidates"))
    confidence = float(candidate.get("confidence", 0.0))

    # 6. Unverified document claims → business clarification
    if origin == "document" and not is_declared_fk:
        return _result(
            status="clarification_required",
            finding_code="document_claim_unverified",
            reason=(
                f"Document claim '{left_table}.{left_column} -> {right_table}.{right_column}' "
                "is not backed by a declared DDL foreign key and requires clarification."
            ),
            details={
                "origin": "document",
                "confidence": confidence,
                "is_declared_fk": False,
            },
        )

    is_pk_match = bool(
        l_spec.is_primary_key or r_spec.is_primary_key or l_spec.is_unique or r_spec.is_unique
    )
    if is_pk_match and not has_multiple and confidence >= 0.70:
        return _result(
            status="accepted",
            finding_code="inferred_unique_pk_match",
            reason=(
                f"Relationship '{left_table}.{left_column} -> {right_table}.{right_column}' "
                "matches verified primary/unique key endpoint"
            ),
            details={"is_pk_match": True, "confidence": confidence},
        )

    if confidence >= 0.70 and not has_multiple:
        return _result(
            status="accepted",
            finding_code="inferred_high_confidence",
            reason=(
                f"Relationship '{left_table}.{left_column} -> {right_table}.{right_column}' "
                f"has high confidence ({confidence:.2f})"
            ),
            details={"confidence": confidence},
        )

    finding = "multiple_valid_targets" if has_multiple else "generic_key_without_discriminator"
    return _result(
        status="clarification_required",
        finding_code=finding,
        reason=(
            f"Ambiguous join choice for {left_table}.{left_column} "
            f"(candidate {right_table}.{right_column}). "
            "Needs a business identity/grain decision."
        ),
        details={
            "confidence": confidence,
            "left_table": left_table,
            "left_column": left_column,
            "right_table": right_table,
            "right_column": right_column,
        },
    )
