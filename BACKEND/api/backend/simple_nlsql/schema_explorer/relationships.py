"""Relationship validator — trace-only scoring (Phase 2, no SQL gate)."""

from __future__ import annotations

import re
from typing import Iterable

from simple_nlsql.schema_explorer.contracts import (
    EvidenceNotebook,
    ObservedTable,
    RejectedPath,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.merge import (
    MergeState,
    _extract_dangling_stem,
    _is_polymorphic_pair,
    stem_matches_table,
)

_INTEGER_TYPES = frozenset({"int", "integer", "bigint", "smallint", "mediumint", "tinyint"})
_DECIMAL_TYPES = frozenset({"decimal", "numeric", "float", "double", "real"})
_STRING_TYPES = frozenset({"varchar", "char", "text", "mediumtext", "longtext", "blob"})
_UUID_TYPES = frozenset({"uuid", "uniqueidentifier"})

_BACKUP_LIFECYCLES = frozenset({"backup", "temp"})


def _type_family(data_type: str) -> str:
    cleaned = re.sub(r"\(.*\)", "", data_type.strip().lower())
    cleaned = cleaned.replace(" unsigned", "").strip()
    token = cleaned.split()[0] if cleaned else ""
    if token in _INTEGER_TYPES:
        return "integer"
    if token in _DECIMAL_TYPES:
        return "decimal"
    if token in _STRING_TYPES:
        return "string"
    if token in _UUID_TYPES:
        return "uuid"
    return token or "unknown"


def types_compatible(left_type: str, right_type: str) -> bool:
    left = _type_family(left_type)
    right = _type_family(right_type)
    if left == right:
        return True
    if left == "integer" and right == "decimal":
        return False
    if left == "decimal" and right == "integer":
        return False
    if left in {"uuid", "string"} and right in {"uuid", "string"}:
        return left == right
    return False


def _get_column(table: ObservedTable | None, column: str) -> tuple[str, str] | None:
    if table is None or not column:
        return None
    for col in table.columns:
        if col.name == column:
            return col.name, col.data_type
    return None


def _column_is_unique(table: ObservedTable, column: str) -> bool:
    if column in table.primary_key:
        return True
    upper = table.create_ddl.upper()
    return f"UNIQUE KEY" in upper and f"(`{column}`" in upper


def _find_role_comment_match(
    *,
    stem: str,
    dangling_column: str,
    parent_table: ObservedTable,
) -> bool:
    """True when COMMENT or table-name evidence links the dangling key to the parent."""
    if stem_matches_table(stem, parent_table.table):
        return False
    for col in parent_table.columns:
        if col.comment and stem in col.comment.lower():
            return True
    parent_lower = parent_table.table.lower()
    role_tokens = ("rep", "contact", "user", "customer", "advisor", "owner", "manager")
    if any(token in dangling_column.lower() for token in role_tokens):
        if any(token in parent_lower for token in ("contact", "user", "customer", "rep")):
            return True
    return False


def _validate_pair_columns(
    candidate: RelationshipCandidate,
    *,
    left_table: ObservedTable,
    right_table: ObservedTable,
    local_col: str,
    remote_col: str,
    reasons: list[str],
) -> RelationshipCandidate | None:
    """Validate one column pair; return rejected candidate or None when pair is OK."""
    left_col = _get_column(left_table, local_col)
    right_col = _get_column(right_table, remote_col)
    if left_col is None or right_col is None:
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["column_not_read"]},
        )

    left_columns = [col.name for col in left_table.columns]
    if _is_polymorphic_pair(left_columns, local_col, remote_col):
        return candidate.model_copy(
            update={
                "status": "untrusted",
                "reasons": reasons + ["polymorphic_pair"],
            },
        )

    _, left_type = left_col
    _, right_type = right_col
    if not types_compatible(left_type, right_type):
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["type_mismatch"]},
        )
    return None


def validate_relationship(
    candidate: RelationshipCandidate,
    *,
    notebook: EvidenceNotebook,
    effective_tables: frozenset[str],
    table_index: dict,
) -> RelationshipCandidate:
    """Score one edge; returns updated candidate (trace only)."""
    reasons: list[str] = list(candidate.reasons)
    left_table = notebook.observed_catalog.get(candidate.left_table)
    right_table = notebook.observed_catalog.get(candidate.right_table)

    from simple_nlsql.schema_explorer.table_names import table_in_collection

    if not table_in_collection(candidate.left_table, effective_tables) or not table_in_collection(
        candidate.right_table, effective_tables
    ):
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["out_of_rbac_scope"]},
        )

    if not table_in_collection(candidate.left_table, frozenset(table_index)) or not table_in_collection(
        candidate.right_table, frozenset(table_index)
    ):
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["table_not_in_snapshot"]},
        )

    left_lifecycle = str((table_index.get(candidate.left_table) or {}).get("lifecycle") or "production")
    right_lifecycle = str((table_index.get(candidate.right_table) or {}).get("lifecycle") or "production")
    if left_lifecycle in _BACKUP_LIFECYCLES or right_lifecycle in _BACKUP_LIFECYCLES:
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["backup_or_temp_endpoint"]},
        )

    if left_table is None or right_table is None:
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["endpoint_not_read"]},
        )

    pair_list = candidate.pairs or [[candidate.left_column, candidate.right_column]]
    for local_col, remote_col in pair_list:
        rejected = _validate_pair_columns(
            candidate,
            left_table=left_table,
            right_table=right_table,
            local_col=local_col,
            remote_col=remote_col,
            reasons=reasons,
        )
        if rejected is not None:
            return rejected

    authority = candidate.authority
    confidence = candidate.confidence

    if authority == "declared_fk":
        if candidate.is_composite:
            remote_cols = {pair[1] for pair in pair_list}
            parent_key = set(right_table.primary_key)
            if remote_cols <= parent_key:
                return candidate.model_copy(
                    update={
                        "status": "validated",
                        "confidence": "high",
                        "reasons": reasons + ["declared_fk_composite_type_match"],
                    },
                )
            return candidate.model_copy(
                update={"status": "rejected", "reasons": reasons + ["declared_fk_parent_not_key"]},
            )
        if candidate.right_column in right_table.primary_key or _column_is_unique(
            right_table,
            candidate.right_column,
        ):
            return candidate.model_copy(
                update={
                    "status": "validated",
                    "confidence": "high",
                    "reasons": reasons + ["declared_fk_type_match"],
                },
            )
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["declared_fk_parent_not_key"]},
        )

    if authority in {"suffix_pk_type", "role_comment", "model_hypothesis"}:
        stem = _extract_dangling_stem(candidate.left_column)
        parent_is_pk = candidate.right_column in right_table.primary_key
        if not parent_is_pk:
            return candidate.model_copy(
                update={"status": "rejected", "reasons": reasons + ["parent_not_primary_key"]},
            )

        if authority == "model_hypothesis" and stem:
            if stem_matches_table(stem, candidate.right_table):
                authority = "suffix_pk_type"
                reasons.append("promoted_suffix_from_hypothesis")
            elif _find_role_comment_match(
                stem=stem,
                dangling_column=candidate.left_column,
                parent_table=right_table,
            ):
                authority = "role_comment"
                reasons.append("promoted_role_comment_from_hypothesis")

        if authority == "suffix_pk_type":
            if stem and (stem_matches_table(stem, candidate.right_table) or candidate.left_table == candidate.right_table):
                return candidate.model_copy(
                    update={
                        "authority": authority,
                        "status": "untrusted",
                        "confidence": "medium",
                        "reasons": reasons + ["suffix_pk_type_match"],
                    },
                )
            return candidate.model_copy(
                update={"status": "rejected", "reasons": reasons + ["suffix_stem_mismatch"]},
            )

        if authority == "role_comment" and stem:
            if _find_role_comment_match(
                stem=stem,
                dangling_column=candidate.left_column,
                parent_table=right_table,
            ):
                return candidate.model_copy(
                    update={
                        "status": "validated",
                        "confidence": "medium",
                        "reasons": reasons + ["role_comment_match"],
                    },
                )
            return candidate.model_copy(
                update={"status": "rejected", "reasons": reasons + ["role_comment_mismatch"]},
            )

        if authority == "model_hypothesis":
            return candidate.model_copy(
                update={"status": "rejected", "reasons": reasons + ["unvalidated_hypothesis"]},
            )

    if authority == "shared_business_key":
        left_unique = _column_is_unique(left_table, candidate.left_column)
        right_unique = _column_is_unique(right_table, candidate.right_column)
        if candidate.left_column.lower() == candidate.right_column.lower() and (left_unique or right_unique):
            return candidate.model_copy(
                update={
                    "status": "validated",
                    "confidence": "medium",
                    "reasons": reasons + ["shared_business_key_match"],
                },
            )
        return candidate.model_copy(
            update={"status": "rejected", "reasons": reasons + ["shared_key_not_unique"]},
        )

    return candidate.model_copy(update={"status": "untrusted", "reasons": reasons + ["no_promotion_rule"]})


def _detect_ambiguous_parents(
    edges: list[RelationshipCandidate],
) -> tuple[list[RelationshipCandidate], list[RejectedPath]]:
    """When two traceable parents share a dangling column, demote and reject."""
    traceable_by_source: dict[tuple[str, str], list[RelationshipCandidate]] = {}
    for edge in edges:
        if edge.status not in {"validated", "untrusted"}:
            continue
        key = (edge.left_table, edge.left_column)
        traceable_by_source.setdefault(key, []).append(edge)

    rejected: list[RejectedPath] = []
    ambiguous_keys: set[str] = set()
    for (left_table, left_column), group in traceable_by_source.items():
        parents = {edge.right_table for edge in group}
        if len(parents) <= 1:
            continue
        edge_keys = [edge.edge_key for edge in group]
        rejected.append(
            RejectedPath(
                reason=f"ambiguous_parent_for_{left_table}.{left_column}",
                edge_keys=edge_keys,
            ),
        )
        ambiguous_keys.update(edge_keys)

    if not ambiguous_keys:
        return edges, rejected

    updated: list[RelationshipCandidate] = []
    for edge in edges:
        if edge.edge_key in ambiguous_keys and edge.status in {"validated", "untrusted"}:
            updated.append(
                edge.model_copy(
                    update={
                        "status": "untrusted",
                        "reasons": edge.reasons + ["ambiguous_multiple_parents"],
                    },
                ),
            )
        else:
            updated.append(edge)
    return updated, rejected


def validate_all_relationships(
    notebook: EvidenceNotebook,
    *,
    effective_tables: Iterable[str],
    table_index: dict,
) -> EvidenceNotebook:
    """Run validator on all relationship candidates; update notebook trace fields."""
    allowed = frozenset(str(name) for name in effective_tables)
    updated: list[RelationshipCandidate] = []
    for candidate in notebook.relationships:
        scored = validate_relationship(
            candidate,
            notebook=notebook,
            effective_tables=allowed,
            table_index=table_index,
        )
        updated.append(scored)

    final_edges, rejected_paths = _detect_ambiguous_parents(updated)

    return notebook.model_copy(
        update={
            "relationships": final_edges,
            "rejected_paths": rejected_paths,
        },
    )


def apply_validation_to_state(
    state: MergeState,
    *,
    effective_tables: Iterable[str],
    table_index: dict,
) -> EvidenceNotebook:
    """Run relationship validation and persist results on MergeState."""
    notebook = state.to_notebook()
    validated = validate_all_relationships(
        notebook,
        effective_tables=effective_tables,
        table_index=table_index,
    )
    state.relationships = {edge.edge_key: edge for edge in validated.relationships}
    state.rejected_paths = list(validated.rejected_paths)
    return state.to_notebook()


def validate_merge_state(
    state: MergeState,
    *,
    effective_tables: Iterable[str],
    table_index: dict,
) -> EvidenceNotebook:
    """Validate relationships on a MergeState and return the updated notebook."""
    notebook = state.to_notebook()
    return validate_all_relationships(
        notebook,
        effective_tables=effective_tables,
        table_index=table_index,
    )
