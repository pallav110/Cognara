"""Tests for table cards, join cards, and SQL slice builders."""

from __future__ import annotations

from jev_nlsql.cards import build_join_card, build_sql_slice, build_table_card
from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.tests.catalog_fixtures import name_tier_catalog
from jev_nlsql.types import CatalogSnapshot, Column, JoinEdge, Table


def _contacts_catalog():
    return CatalogSnapshot(
        dialect="mysql",
        tables={
            "contacts": Table(
                name="contacts",
                comment="People directory",
                columns={
                    "contact_id": Column(
                        name="contact_id",
                        type_family="int",
                        nullable=False,
                        is_pk=True,
                        ordinal=1,
                    ),
                    "display_name": Column(
                        name="display_name",
                        type_family="string",
                        nullable=True,
                        ordinal=2,
                    ),
                    "status": Column(
                        name="status",
                        type_family="string",
                        nullable=True,
                        enum_values=("open", "dead", "won"),
                        ordinal=3,
                    ),
                    "deleted_at": Column(
                        name="deleted_at",
                        type_family="time",
                        nullable=True,
                        ordinal=4,
                    ),
                    "sales_rep_fk": Column(
                        name="sales_rep_fk",
                        type_family="int",
                        nullable=True,
                        comment="Brand Advisor",
                        ordinal=5,
                    ),
                },
                primary_key=("contact_id",),
            ),
            "groups": Table(
                name="groups",
                columns={
                    "group_id": Column(
                        name="group_id",
                        type_family="int",
                        nullable=False,
                        is_pk=True,
                        ordinal=1,
                    )
                },
                primary_key=("group_id",),
            ),
            "oim_jobs": Table(
                name="oim_jobs",
                columns={
                    "job_id": Column(
                        name="job_id",
                        type_family="int",
                        nullable=False,
                        is_pk=True,
                        ordinal=1,
                    ),
                    "sales_rep_fk": Column(
                        name="sales_rep_fk",
                        type_family="int",
                        nullable=True,
                        comment="Brand Advisor",
                        ordinal=2,
                    ),
                    "group_fk": Column(
                        name="group_fk",
                        type_family="int",
                        nullable=True,
                        ordinal=3,
                    ),
                },
                primary_key=("job_id",),
            ),
        },
    )


def test_build_table_card_includes_pk_comments_enums_and_neighbors():
    catalog = _contacts_catalog()
    edges = [
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("group_fk",),
            right_table="groups",
            right_columns=("group_id",),
            evidence="declared",
        ),
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
            comment="Brand Advisor",
        ),
    ]

    card = build_table_card(catalog.tables["contacts"], edges)

    assert "contacts — People directory" in card
    assert "pk: contact_id" in card
    assert "sales_rep_fk (Brand Advisor)" in card
    assert "status: open|dead|won" in card
    assert "deleted_at" in card
    assert "joins:" in card


def test_build_join_card_includes_predicate_comment_and_evidence():
    edge = JoinEdge(
        left_table="oim_jobs",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
        comment="Brand Advisor",
    )

    card = build_join_card(edge)

    assert card.splitlines()[0] == "oim_jobs.sales_rep_fk = contacts.contact_id"
    assert "column comment: Brand Advisor" in card
    assert "evidence: name" in card


def test_build_join_card_includes_topology_when_enabled():
    cross_edge = JoinEdge(
        left_table="oim_jobs",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )
    self_edge = JoinEdge(
        left_table="contacts",
        left_columns=("sales_rep_fk",),
        right_table="contacts",
        right_columns=("contact_id",),
        evidence="name",
    )

    cross_card = build_join_card(
        cross_edge,
        grounded_tables=["oim_jobs", "contacts", "proposals"],
        include_topology=True,
    )
    self_card = build_join_card(self_edge, include_topology=True)

    assert "connects oim_jobs to contacts" in cross_card
    assert "other grounded tables not directly touched: 1" in cross_card
    assert "self-reference within contacts (hierarchy lookup)" in self_card


def test_build_sql_slice_lists_predicates_and_soft_delete_hint():
    catalog = _contacts_catalog()
    edges = [
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
            comment="Brand Advisor",
        )
    ]

    slice_text, predicates = build_sql_slice(
        catalog,
        ["contacts", "oim_jobs"],
        edges,
        "count contacts by sales representative",
    )

    assert "soft-delete column present" in slice_text
    assert "enum=open|dead|won" in slice_text
    assert predicates == ["oim_jobs.sales_rep_fk = contacts.contact_id"]


def test_parallel_edges_produce_separate_join_cards():
    graph = compile_join_graph(name_tier_catalog(), enable_inclusion=False)
    order_edges = [edge for edge in graph.edges if edge.left_table == "orders"]

    cards = [build_join_card(edge) for edge in order_edges]

    assert len(cards) == 2
    assert cards[0].splitlines()[0] != cards[1].splitlines()[0]
