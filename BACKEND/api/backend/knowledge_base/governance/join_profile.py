"""
Deterministic join profile checks for inferred relationships.

When a candidate carries a ``join_profile`` dict (from sampling), these checks
enforce uniqueness, referential match, null coverage, cardinality, and fanout.
Missing profile → checks skipped (schema-only validation still applies).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


# Thresholds (fail-closed when profile present and below/above bounds)
MIN_REFERENTIAL_MATCH_PCT = 0.50
MAX_NULL_COVERAGE_PCT = 0.50
MIN_UNIQUE_RATIO_FOR_ONE_SIDE = 0.95
MAX_SAFE_FANOUT_FACTOR = 10.0


class JoinProfile(BaseModel):
    """Sampled join integrity stats attached to a relationship candidate."""

    left_row_count: Optional[int] = Field(default=None, ge=0)
    right_row_count: Optional[int] = Field(default=None, ge=0)
    left_distinct_ratio: Optional[float] = Field(
        default=None, ge=0, le=1, description="distinct(left_col) / count(left_col non-null)"
    )
    right_distinct_ratio: Optional[float] = Field(
        default=None, ge=0, le=1, description="distinct(right_col) / count(right_col non-null)"
    )
    referential_match_pct: Optional[float] = Field(
        default=None,
        ge=0,
        le=1,
        description="Fraction of non-null left values found in right column",
    )
    left_null_pct: Optional[float] = Field(default=None, ge=0, le=1)
    right_null_pct: Optional[float] = Field(default=None, ge=0, le=1)
    cardinality: Optional[str] = Field(
        default=None,
        description="one_to_one | one_to_many | many_to_one | many_to_many",
    )
    fanout_factor: Optional[float] = Field(
        default=None,
        ge=0,
        description="Avg right rows per left key after join (measure grain risk)",
    )


def parse_join_profile(raw: Any) -> Optional[JoinProfile]:
    if not raw or not isinstance(raw, dict):
        return None
    try:
        normalized = dict(raw)
        aliases = {
            "left_null_ratio": "left_null_pct",
            "right_null_ratio": "right_null_pct",
            "left_unique_ratio": "left_distinct_ratio",
            "right_unique_ratio": "right_distinct_ratio",
            "fanout_impact": "fanout_factor",
        }
        for source, target in aliases.items():
            if target not in normalized and source in normalized:
                normalized[target] = normalized[source]
        if "referential_match_pct" not in normalized and normalized.get("referential_match_percent") is not None:
            normalized["referential_match_pct"] = float(normalized["referential_match_percent"]) / 100.0
        return JoinProfile.model_validate(normalized)
    except Exception:
        return None


class ProfileCheckResult(BaseModel):
    ok: bool = True
    finding_code: Optional[str] = None
    reason: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


def evaluate_join_profile(
    profile: JoinProfile,
    *,
    trust_declared_fk: bool = False,
) -> ProfileCheckResult:
    """
    Run required deterministic profile tests (16–23 subset that need data).

    Schema-only tests (endpoint, type, identifier semantics) live in
    relationship_validator. This covers:
      - left/right uniqueness
      - referential match %
      - null coverage
      - cardinality safety
      - fanout impact

    When trust_declared_fk=True, sampled referential failures are ignored because
    the DDL already asserts the relationship. Null coverage remains an analytical
    safety signal because a valid foreign key may still be mostly NULL.
    """
    details: Dict[str, Any] = profile.model_dump(exclude_none=True)

    # Null coverage
    for side, pct in (("left", profile.left_null_pct), ("right", profile.right_null_pct)):
        if pct is not None and pct > MAX_NULL_COVERAGE_PCT:
            return ProfileCheckResult(
                ok=False,
                finding_code="high_null_coverage",
                reason=(
                    f"{side} join key null coverage {pct:.0%} exceeds "
                    f"{MAX_NULL_COVERAGE_PCT:.0%} — join is unsafe for analytics"
                ),
                details=details,
            )

    # Referential match
    if not trust_declared_fk and profile.referential_match_pct is not None:
        if profile.referential_match_pct < MIN_REFERENTIAL_MATCH_PCT:
            return ProfileCheckResult(
                ok=False,
                finding_code="low_referential_coverage",
                reason=(
                    f"Referential match {profile.referential_match_pct:.0%} is below "
                    f"{MIN_REFERENTIAL_MATCH_PCT:.0%} — most left keys missing on right"
                ),
                details=details,
            )

    card = (profile.cardinality or "").lower().replace("-", "_")
    # Uniqueness vs declared/inferred cardinality
    if card in {"many_to_one", "one_to_one"} and profile.right_distinct_ratio is not None:
        if profile.right_distinct_ratio < MIN_UNIQUE_RATIO_FOR_ONE_SIDE:
            return ProfileCheckResult(
                ok=False,
                finding_code="uniqueness_violation",
                reason=(
                    f"Cardinality '{card}' requires unique right keys, but "
                    f"right distinct ratio is {profile.right_distinct_ratio:.2f}"
                ),
                details=details,
            )
    if card in {"one_to_many", "one_to_one"} and profile.left_distinct_ratio is not None:
        if profile.left_distinct_ratio < MIN_UNIQUE_RATIO_FOR_ONE_SIDE:
            return ProfileCheckResult(
                ok=False,
                finding_code="uniqueness_violation",
                reason=(
                    f"Cardinality '{card}' requires unique left keys, but "
                    f"left distinct ratio is {profile.left_distinct_ratio:.2f}"
                ),
                details=details,
            )

    # many_to_many without explicit fanout control is unsafe for common measures
    if card == "many_to_many":
        fanout = profile.fanout_factor
        if fanout is None or fanout > MAX_SAFE_FANOUT_FACTOR:
            return ProfileCheckResult(
                ok=False,
                finding_code="cardinality_unsafe",
                reason=(
                    "many_to_many join risks measure fanout; "
                    "refuse until grain is resolved or fanout is bounded"
                ),
                details=details,
            )

    # Destructive fanout on common measures
    if profile.fanout_factor is not None and profile.fanout_factor > MAX_SAFE_FANOUT_FACTOR:
        return ProfileCheckResult(
            ok=False,
            finding_code="destructive_fanout",
            reason=(
                f"Join fanout factor {profile.fanout_factor:.1f} exceeds safe bound "
                f"{MAX_SAFE_FANOUT_FACTOR:.0f} — aggregations would inflate"
            ),
            details=details,
        )

    return ProfileCheckResult(ok=True, details=details)
