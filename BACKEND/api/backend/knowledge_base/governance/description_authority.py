"""Single authority resolver for table/column descriptions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional


@dataclass(frozen=True)
class DescriptionResolution:
    text: str
    source: str
    confidence: float
    authoritative: bool
    evidence_ids: tuple[str, ...]


def _clean(value: Optional[str]) -> Optional[str]:
    value = str(value or "").strip()
    return value or None


def resolve_description(
    *,
    approved_semantic_definition: Optional[str] = None,
    approved_glossary: Optional[str] = None,
    approved_business_rule: Optional[str] = None,
    approved_business_description: Optional[str] = None,
    verified_source_description: Optional[str] = None,
    ai_proposed_description: Optional[str] = None,
    physical_name: str,
    llm_hypothesis: Optional[str] = None,
    ai_confidence: Optional[float] = None,
    evidence_ids: Iterable[str] = (),
    allow_proposals: bool = True,
) -> DescriptionResolution:
    """Resolve text using approved sources first, then AI prose, then physical name.

    LLM hypotheses rank above bare physical names so no-docs Stage4 does not
    collapse to description_confidence=0.25 when Agent1/2 prose exists.
    """
    ids = tuple(dict.fromkeys(str(item) for item in evidence_ids if str(item).strip()))
    authoritative = (
        (approved_semantic_definition, "approved_semantic_definition"),
        (approved_glossary, "approved_glossary_business_rule"),
        (approved_business_rule, "approved_glossary_business_rule"),
        (approved_business_description, "approved_business_description"),
        (verified_source_description, "verified_source"),
    )
    for value, source in authoritative:
        if text := _clean(value):
            return DescriptionResolution(text, source, 1.0, True, ids)

    if allow_proposals and (text := _clean(ai_proposed_description)):
        confidence = max(0.0, min(1.0, float(ai_confidence or 0.0)))
        return DescriptionResolution(text, "ai_proposal", confidence, False, ids)

    # Prefer hypothesized AI prose over a bare physical column/table name.
    if allow_proposals and (text := _clean(llm_hypothesis)):
        return DescriptionResolution(text, "llm_hypothesis", 0.45, False, ids)

    if text := _clean(physical_name):
        return DescriptionResolution(text, "physical_name", 0.25, False, ids)

    return DescriptionResolution("Unknown physical object", "physical_name", 0.0, False, ids)
