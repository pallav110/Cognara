"""Retry hints when join-topology validation rejects generated SQL."""

from __future__ import annotations

JOIN_GUARDRAIL_RETRY_HINT = (
    "Join repair: use only approved join path edges from the evidence pack. "
    "When a CTE derives from table A and you need table C, do not join CTE(A) "
    "directly to C on a bridge key — route through the hub table B from the "
    "approved list (A ↔ B and B ↔ C). Join separate per-metric CTEs only after "
    "each metric is aggregated at its correct grain."
)


def is_join_guardrail_error(message: str | None) -> bool:
    text = str(message or "").lower()
    if not text.strip():
        return False
    return (
        "unapproved join" in text
        or "approved join paths" in text
        or "join topology" in text
        or "join predicate mismatch" in text
    )


def join_guardrail_retry_hints(messages: list[str] | None) -> list[str]:
    """Return concrete repair hints when any message looks like a join guardrail failure."""
    if not messages:
        return []
    if not any(is_join_guardrail_error(message) for message in messages):
        return []
    return [JOIN_GUARDRAIL_RETRY_HINT]
