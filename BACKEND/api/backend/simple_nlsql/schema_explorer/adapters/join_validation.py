"""Map explorer relationship evidence to validator join proofs (Phase 2D)."""

from __future__ import annotations

from simple_nlsql.schema_explorer.contracts import ExplorerResult, JoinExecutionPolicy
from simple_nlsql.schema_explorer.table_names import bare_name, normalize_table_name

_STRICT_AUTHORITIES = frozenset({"declared_fk"})
_NOTEBOOK_AUTHORITIES = frozenset({"declared_fk", "shared_business_key"})


def approved_authorities_for_policy(policy: JoinExecutionPolicy | str) -> frozenset[str]:
    normalized = str(policy or "strict").strip().lower()
    if normalized == "strict":
        return _STRICT_AUTHORITIES
    return _NOTEBOOK_AUTHORITIES


def _build_allowed_index(effective_tables: list[str]) -> dict[str, str]:
    """Map qualified or bare identifiers to the canonical effective_tables name."""
    allowed: dict[str, str] = {}
    for table in effective_tables:
        raw = str(table).strip()
        if not raw:
            continue
        canonical = raw
        norm = normalize_table_name(raw)
        allowed[norm] = canonical
        allowed[bare_name(raw)] = canonical
    return allowed


def _canonical_table(name: str, allowed: dict[str, str]) -> str | None:
    norm = normalize_table_name(name)
    if not norm:
        return None
    if norm in allowed:
        return allowed[norm]
    return allowed.get(bare_name(norm))


def _relationship_pairs(relationship) -> list[list[str]]:
    pairs = list(relationship.pairs or [])
    if pairs:
        return pairs
    left_col = str(relationship.left_column or "").strip()
    right_col = str(relationship.right_column or "").strip()
    if left_col and right_col:
        return [[left_col, right_col]]
    return []


def _relationship_proof_record(left: str, right: str, relationship) -> dict:
    pairs = _relationship_pairs(relationship)
    record = {
        "from_table": left,
        "to_table": right,
        "left_table": left,
        "right_table": right,
        "authority": relationship.authority,
    }
    if relationship.constraint:
        record["constraint"] = relationship.constraint
    if pairs:
        record["pairs"] = pairs
    return record


def approved_join_paths_from_explorer(
    result: ExplorerResult,
    *,
    effective_tables: list[str],
    join_execution_policy: JoinExecutionPolicy | str = "strict",
) -> tuple[list[dict[str, str]], dict]:
    """Return join_conditions + join_proofs for post_graph validator reuse."""
    allowed = _build_allowed_index(effective_tables)
    authorities = approved_authorities_for_policy(join_execution_policy)

    conditions: list[dict[str, str]] = []
    proofs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for relationship in result.relationships:
        if relationship.status != "validated":
            continue
        if relationship.authority not in authorities:
            continue
        left = _canonical_table(relationship.left_table, allowed)
        right = _canonical_table(relationship.right_table, allowed)
        if not left or not right:
            continue
        key = tuple(sorted((left.lower(), right.lower())))
        if key in seen:
            continue
        seen.add(key)
        record = _relationship_proof_record(left, right, relationship)
        conditions.append(record)
        proofs.append(record)

    if not proofs:
        return [], {"status": "not_needed", "proofs": []}

    return conditions, {"status": "success", "proofs": proofs}
