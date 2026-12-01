"""Pipeline orchestration tests with mocked LLM/Jev calls."""

from __future__ import annotations

from collections import defaultdict
from unittest.mock import MagicMock

from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.pipeline import (
    PipelineConfig,
    generate_sql_with_checker,
    phase2_score_tables,
    phase3_score_joins,
    phase4_generate_sql,
    run_pipeline,
    run_pipeline_for_tables,
)
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog, name_tier_catalog
from jev_nlsql.types import CatalogSnapshot, Column, JoinEdge, JoinGraph, Table


class _FakeResponse:
    def __init__(self, content: str):
        self.content = content


def _mock_llm(responses: list[str]) -> MagicMock:
    llm = MagicMock()
    llm.invoke.side_effect = [_FakeResponse(value) for value in responses]
    return llm


def _mock_classifier(table_scores: dict[str, float], join_scores: list[float]) -> MagicMock:
    classifier = MagicMock()

    def _invoke(payload):
        questions = payload["questions"]
        nouls = {}
        if any(key.startswith("need__") for key in questions):
            for key in questions:
                table_name = key.removeprefix("need__")
                score = table_scores.get(table_name, 0.1)
                nouls[key] = MagicMock(noul=score)
        else:
            for index, key in enumerate(questions):
                score = join_scores[index] if index < len(join_scores) else 0.1
                nouls[key] = MagicMock(noul=score)
        response = MagicMock()
        response.nouls = nouls
        return response

    classifier.invoke.side_effect = _invoke
    return classifier


def test_phase2_keeps_top_tables_when_threshold_not_met():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    classifier = _mock_classifier(
        {"employees": 0.2, "departments": 0.1},
        [],
    )

    grounded = phase2_score_tables(
        classifier,
        "count employees by department",
        catalog,
        graph,
        config=PipelineConfig(table_score_threshold=0.35, table_cap=2),
    )

    assert [name for name, _ in grounded] == ["employees", "departments"]


def test_phase3_keeps_parallel_edges_as_separate_candidates():
    catalog = name_tier_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    classifier = _mock_classifier({}, [0.9, 0.85])

    selected, bridge_tables, low_confidence = phase3_score_joins(
        classifier,
        "list orders with their customers",
        ["orders", "customers"],
        catalog,
        graph,
        config=PipelineConfig(join_score_threshold=0.4),
    )

    assert len(selected) == 2
    assert bridge_tables == []
    assert low_confidence is False


def test_phase4_generate_sql_uses_system_and_user_messages():
    catalog = declared_fk_catalog()
    llm = _mock_llm(["SELECT COUNT(*) FROM employees"])

    sql = phase4_generate_sql(
        "how many employees",
        "count all employees",
        ["employees"],
        [],
        catalog,
        llm,
        structured_intent={"metric": "employee count"},
    )

    assert sql.startswith("SELECT")
    messages = llm.invoke.call_args.args[0]
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert "SQL REQUIREMENTS" in messages[1]["content"]
    assert "how many employees" in messages[1]["content"]


def test_generate_sql_with_checker_retries_once_on_failure():
    catalog = declared_fk_catalog()
    edges = [
        JoinEdge(
            left_table="employees",
            left_columns=("department_id",),
            right_table="departments",
            right_columns=("id",),
            evidence="declared",
        )
    ]
    llm = _mock_llm(
        [
            "SELECT mystery_column FROM employees",
            "SELECT e.id FROM employees e JOIN departments d ON e.department_id = d.id",
        ]
    )

    sql, errors = generate_sql_with_checker(
        "count employees",
        "count employees grouped by department",
        ["employees", "departments"],
        edges,
        catalog,
        llm,
    )

    assert llm.invoke.call_count == 2
    assert "department_id" in sql
    assert errors == []


def test_run_pipeline_for_tables_filters_rbac_scope():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    llm = _mock_llm(
        [
            "Count employees by department name.",
            "SELECT COUNT(*) FROM employees",
        ]
    )
    classifier = _mock_classifier({"employees": 0.9}, [])

    result = run_pipeline_for_tables(
        "how many employees",
        catalog,
        graph,
        ["employees"],
        llm=llm,
        classifier=classifier,
    )

    assert result.grounded_tables == ["employees"]
    assert result.validation_passed is True
    assert "phase1_expand" in result.phase_timings


def test_run_pipeline_marks_low_confidence_when_no_join_passes_threshold():
    catalog = name_tier_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    llm = _mock_llm(
        [
            "List orders with customer names.",
            "SELECT o.id FROM orders o JOIN customers c ON o.customer_id = c.id",
            "SELECT o.id FROM orders o JOIN customers c ON o.customer_id = c.id",
        ]
    )
    classifier = _mock_classifier(
        {"orders": 0.9, "customers": 0.8},
        [0.1, 0.05],
    )

    result = run_pipeline(
        "show orders and customers",
        catalog,
        graph,
        llm=llm,
        classifier=classifier,
        config=PipelineConfig(join_score_threshold=0.4),
    )

    assert result.low_confidence_joins is True
    assert len(result.selected_edges) == 1


def _incident_428_catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        dialect="mysql",
        tables={
            "proposals": Table(
                name="proposals",
                columns={
                    "proposal_id": Column(name="proposal_id", type_family="int", is_pk=True),
                    "sales_rep_fk": Column(name="sales_rep_fk", type_family="int"),
                },
                primary_key=("proposal_id",),
            ),
            "oim_jobs": Table(
                name="oim_jobs",
                columns={
                    "job_id": Column(name="job_id", type_family="int", is_pk=True),
                    "proposal_fk": Column(name="proposal_fk", type_family="int"),
                    "sales_rep_fk": Column(name="sales_rep_fk", type_family="int"),
                },
                primary_key=("job_id",),
            ),
            "contacts": Table(
                name="contacts",
                columns={
                    "contact_id": Column(name="contact_id", type_family="int", is_pk=True),
                    "sales_rep_fk": Column(
                        name="sales_rep_fk",
                        type_family="int",
                        comment="Brand Advisor",
                    ),
                },
                primary_key=("contact_id",),
            ),
            "status": Table(
                name="status",
                columns={
                    "status_id": Column(name="status_id", type_family="int", is_pk=True),
                },
                primary_key=("status_id",),
            ),
        },
    )


def _incident_428_graph() -> JoinGraph:
    edges = [
        JoinEdge(
            left_table="contacts",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
            comment="Brand Advisor",
        ),
        JoinEdge(
            left_table="proposals",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
        ),
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("sales_rep_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
        ),
        JoinEdge(
            left_table="oim_jobs",
            left_columns=("proposal_fk",),
            right_table="proposals",
            right_columns=("proposal_id",),
            evidence="declared",
        ),
    ]
    adj: dict[str, list[JoinEdge]] = defaultdict(list)
    for edge in edges:
        adj[edge.left_table].append(edge)
        adj[edge.right_table].append(edge)
    return JoinGraph(edges=edges, adj=dict(adj))


def test_phase3_incident_query_avoids_contacts_self_edge_when_defer_on(monkeypatch):
    monkeypatch.setenv("JEV_JOIN_DEFER_SELF_EDGES", "on")
    catalog = _incident_428_catalog()
    graph = _incident_428_graph()
    classifier = _mock_classifier({}, [0.99, 0.9, 0.88, 0.87])

    selected, _, _ = phase3_score_joins(
        classifier,
        "yesterday's quoted opportunities with pending job status including brand advisor",
        ["proposals", "oim_jobs", "contacts"],
        catalog,
        graph,
        config=PipelineConfig(join_score_threshold=0.4),
    )

    assert all(edge.left_table != edge.right_table for edge in selected)


def test_phase3_outputs_match_legacy_when_all_flags_off(monkeypatch):
    monkeypatch.delenv("JEV_JOIN_DEFER_SELF_EDGES", raising=False)
    monkeypatch.delenv("JEV_JOIN_CARD_TOPOLOGY", raising=False)
    monkeypatch.delenv("JEV_JOIN_CONNECTIVITY_REPAIR", raising=False)

    catalog = name_tier_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    classifier = _mock_classifier({}, [0.9, 0.85])

    selected, bridge_tables, low_confidence = phase3_score_joins(
        classifier,
        "list orders with their customers",
        ["orders", "customers"],
        catalog,
        graph,
        config=PipelineConfig(join_score_threshold=0.4),
    )

    assert len(selected) == 2
    assert bridge_tables == []
    assert low_confidence is False
