"""Offline tests for candidate retriever and semantic resolver validation."""

from __future__ import annotations

import json

from jev_nlsql.candidate_retriever import (
    ParentCandidate,
    ResolutionBundle,
    people_hub_score,
    worth_semantic_resolution,
)
from jev_nlsql.semantic_join_resolver import (
    SemanticJoinResult,
    parse_batch_response,
    validate_resolution,
)
from jev_nlsql.types import CatalogSnapshot, Column, Table


def _bundle(**overrides) -> ResolutionBundle:
    defaults = {
        "source_table": "orders",
        "source_column": "assigned_rep_fk",
        "type_family": "int",
        "comment": "",
        "sibling_columns": ("customer_fk", "billing_party_fk"),
        "settled_sibling_joins": (),
        "candidate_parents": (
            ParentCandidate(
                table="people",
                pk_column="person_id",
                kind="hub",
                residual=50,
                sample_columns=("email", "display_name", "first_name"),
            ),
        ),
    }
    defaults.update(overrides)
    return ResolutionBundle(**defaults)


def test_parse_many_to_one_alias():
    raw = json.dumps(
        [
            {
                "source_table": "orders",
                "source_column": "assigned_rep_fk",
                "target_table": "people",
                "target_column": "person_id",
                "relationship_type": "many_to_one",
                "confidence": "HIGH",
                "reasoning": "role fk",
            }
        ]
    )
    results = parse_batch_response(raw)
    assert len(results) == 1
    assert results[0].relationship_type == "fk"
    assert results[0].confidence == "HIGH"


def test_people_hub_score_from_sample_columns():
    parent = ParentCandidate(
        table="party_accounts",
        pk_column="id",
        kind="hub",
        residual=50,
        sample_columns=("email", "display_name"),
    )
    assert people_hub_score(parent) >= 2


def test_worth_semantic_skips_role_columns():
    assert worth_semantic_resolution(_bundle()) is False


def test_worth_semantic_accepts_entity_tie():
    bundle = _bundle(
        source_column="widget_fk",
        candidate_parents=(
            ParentCandidate(
                table="catalog_widgets",
                pk_column="widget_id",
                kind="name",
                residual=0,
                sample_columns=("name",),
            ),
            ParentCandidate(
                table="inventory_widgets",
                pk_column="widget_id",
                kind="name",
                residual=0,
                sample_columns=("name",),
            ),
        ),
    )
    assert worth_semantic_resolution(bundle) is True


def test_validate_rejects_parent_outside_candidates():
    catalog = CatalogSnapshot(
        tables={
            "orders": Table(
                name="orders",
                columns={"assigned_rep_fk": Column(name="assigned_rep_fk", type_family="int")},
            ),
            "people": Table(
                name="people",
                columns={"person_id": Column(name="person_id", type_family="int", is_pk=True)},
                primary_key=("person_id",),
            ),
            "regions": Table(
                name="regions",
                columns={"region_id": Column(name="region_id", type_family="int", is_pk=True)},
                primary_key=("region_id",),
            ),
        }
    )
    bundle = _bundle()
    result = SemanticJoinResult(
        source_table="orders",
        source_column="assigned_rep_fk",
        target_table="regions",
        target_column="region_id",
        relationship_type="fk",
        confidence="HIGH",
        reasoning="wrong",
    )
    assert validate_resolution(catalog, bundle, result) is None

    good = SemanticJoinResult(
        source_table="orders",
        source_column="assigned_rep_fk",
        target_table="people",
        target_column="person_id",
        relationship_type="fk",
        confidence="HIGH",
        reasoning="role fk",
    )
    edge = validate_resolution(catalog, bundle, good)
    assert edge is not None
    assert edge.evidence == "semantic"
    assert edge.predicate() == "orders.assigned_rep_fk = people.person_id"
