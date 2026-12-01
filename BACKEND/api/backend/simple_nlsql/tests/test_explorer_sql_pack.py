"""SQL-from-evidence pack builder and isolation."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain
from simple_nlsql.schema_explorer.contracts import (
    DanglingKeyFact,
    ExplorerRequest,
    ExplorerResult,
    ExplorerStats,
    ObservedColumn,
    ObservedTable,
    RejectedPath,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.ranking import _SATELLITE_SUFFIXES
from simple_nlsql.schema_explorer.merge import new_merge_state
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.outcome import build_explorer_result
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.sql_from_evidence import (
    build_sql_pack,
    sql_from_evidence_system_prompt,
)
from simple_nlsql.schema_explorer.snapshot.parse_create import parse_create_table
from simple_nlsql.schema_explorer.state import ExplorerState
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema

FIXTURES_DIR = Path(__file__).parent / "fixtures"
MERGE_SCHEMA_PATH = FIXTURES_DIR / "merge_schema.sql"
SMALL_SCHEMA_PATH = FIXTURES_DIR / "small_schema.sql"

TOOL_MESSAGE_MARKERS = (
    "tool_call_id",
    '"fingerprint":',
    '"truncated":',
    '"hits":',
    "ToolMessage",
    "## Notebook summary",
)


@pytest.fixture
def merge_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "merge",
        MERGE_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=10,
        company_code="test",
        database="testdb",
    )
    return ExplorerToolContext.from_snapshot(
        snapshot,
        ["oim_jobs", "invoices", "groups", "orders"],
    )


def _explorer_result_with_path(merge_context: ExplorerToolContext) -> ExplorerResult:
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("invoices", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("oim_jobs", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("groups", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )

    request = ExplorerRequest(
        question="Revenue by job",
        snapshot_id=merge_context.snapshot.meta.snapshot_id,
        effective_tables=list(merge_context.effective_tables),
        company_code="test",
        connection_id=10,
    )
    return build_explorer_result(
        state=ExplorerState(messages=[]),
        merge_state=state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["invoice"],
    )


def _minimal_table(name: str) -> ObservedTable:
    return ObservedTable(
        table=name,
        create_ddl=f"CREATE TABLE {name} (id int PRIMARY KEY);",
        evidence_id=f"ev-{name}",
        primary_key=["id"],
    )


def test_sql_pack_excludes_canonical_path_hint(merge_context: ExplorerToolContext):
    result = _explorer_result_with_path(merge_context)
    pack = build_sql_pack("Revenue by job", result, dialect="mysql")

    assert "## Weak name-match hint" not in pack
    assert "canonical" not in pack.lower()
    assert "you may ignore" not in pack.lower()
    assert "Suggested join path" not in pack
    assert len(result.canonical_path) >= 1


def test_sql_pack_includes_all_read_tables_not_only_path(merge_context: ExplorerToolContext):
    result = _explorer_result_with_path(merge_context)
    pack = build_sql_pack("Revenue by job", result, dialect="mysql")

    assert "### invoices" in pack
    assert "### oim_jobs" in pack
    assert "### groups" in pack
    assert "### orders" not in pack


def test_sql_pack_no_tool_message_leakage(merge_context: ExplorerToolContext):
    state = new_merge_state(merge_context.snapshot.meta.snapshot_id)
    apply_merge_after_tool(
        state,
        "search_schema",
        search_schema("invoice", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("invoices", merge_context),
        table_index=merge_context.table_index,
        effective_tables=merge_context.effective_tables,
    )

    request = ExplorerRequest(
        question="Total invoices",
        snapshot_id=merge_context.snapshot.meta.snapshot_id,
        effective_tables=list(merge_context.effective_tables),
        company_code="test",
        connection_id=10,
    )
    result = build_explorer_result(
        state=ExplorerState(messages=[]),
        merge_state=state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["invoice"],
    )
    pack = build_sql_pack("Total invoices", result, dialect="mysql")

    for marker in TOOL_MESSAGE_MARKERS:
        assert marker not in pack


def test_sql_pack_includes_rejected_paths_summary():
    edge = RelationshipCandidate(
        left_table="invoices",
        left_column="job_fk",
        right_table="jobs",
        right_column="job_id",
        authority="suffix_pk_type",
        confidence="medium",
        status="rejected",
        reasons=["ambiguous parent"],
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "invoices": ObservedTable(
                table="invoices",
                create_ddl="CREATE TABLE invoices (invoice_id int, job_fk int);",
                evidence_id="ev1",
                primary_key=["invoice_id"],
            ),
        },
        canonical_path=[],
        rejected_paths=[
            RejectedPath(
                reason="Skipped jobs — shorter path via oim_jobs",
                edge_keys=[edge.edge_key],
            ),
        ],
        relationships=[edge],
    )
    pack = build_sql_pack("Revenue", result, dialect="mysql")

    assert "## Rejected paths" in pack
    assert "Skipped jobs" in pack
    assert "## Join candidates" not in pack


def test_sql_pack_includes_unread_candidates_section():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "orders": ObservedTable(
                table="orders",
                create_ddl="CREATE TABLE orders (id int PRIMARY KEY);",
                evidence_id="ev1",
                primary_key=["id"],
            ),
        },
        unread_candidates=["invoices", "customers"],
    )
    pack = build_sql_pack("Monthly revenue", result, dialect="mysql")

    assert "## Unread candidates (not in mini-DDL — do not use these names)" in pack
    assert "- invoices" in pack
    assert "### invoices" not in pack


def test_sql_pack_single_table_fallback(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "small",
        SMALL_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("orders", context),
        table_index=context.table_index,
        effective_tables=context.effective_tables,
    )
    request = ExplorerRequest(
        question="How many orders?",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=list(context.effective_tables),
        company_code="test",
        connection_id=1,
    )
    result = build_explorer_result(
        state=ExplorerState(messages=[]),
        merge_state=state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["order"],
    )
    pack = build_sql_pack("How many orders?", result, dialect="mysql")

    assert "### orders" in pack
    assert "### customers" not in pack
    assert "## How to choose grain" not in pack


def test_sql_from_evidence_system_prompt_has_honest_join_rules():
    prompt = sql_from_evidence_system_prompt()
    lowered = prompt.lower()

    assert "name/type guesses" in lowered
    assert "Use the Recommended join path exactly" not in prompt
    assert "billing or posted" not in lowered
    assert "deleted_at" in prompt
    assert "cached" in lowered
    assert "unread candidates" in lowered
    assert "hypothesis menu" in lowered
    assert "polymorphic" in lowered
    assert "module_id" in prompt.lower()
    assert "rejected_alternatives" in lowered
    assert "is_cancelled" in lowered
    assert "header" in lowered and "line" in lowered
    assert "display_name" in lowered
    assert "invoices" not in lowered
    assert "oim_jobs" not in lowered
    assert "invoiced" not in lowered
    assert "posted" not in lowered
    assert "billed" not in lowered
    assert "coalesce" in lowered
    assert "count(distinct" in lowered
    assert "group by" in lowered
    assert "comment" in lowered and "enum" in lowered
    assert "actual" in lowered and "expected" in lowered
    assert "actual_gp" not in lowered
    assert "prefer parent" not in lowered
    assert "child document" not in lowered
    assert "budget" in lowered
    assert "worksheet" in lowered or "satellite" in lowered
    assert "grain selection" in lowered
    assert "locked hypothesis" in lowered or "retry_same_grain" in lowered
    assert "mixed-grain" in lowered or "multi-metric" in lowered
    assert "aggregate-then-join" in lowered
    assert "join-then-deduplicate" in lowered
    assert "approved join topology" in lowered or "enforced join paths" in lowered


def test_sql_compile_rules_cover_paraphrase_and_actual_expected():
    prompt = sql_from_evidence_system_prompt().lower()
    assert "abbreviation" in prompt or "abbreviated" in prompt
    assert "forecast" in prompt or "estimated" in prompt
    assert "realized" in prompt or "actual" in prompt
    assert "gp" in prompt
    assert "comment" in prompt


def _table_with_ddl(name: str, ddl: str) -> ObservedTable:
    return ObservedTable(
        table=name,
        create_ddl=ddl.strip(),
        evidence_id=f"ev-{name}",
        primary_key=["id"],
    )


def test_sql_prompt_no_parent_header_bias_for_child_document_fk():
    prompt = sql_from_evidence_system_prompt().lower()

    assert "grain selection" in prompt
    assert "prefer parent" not in prompt
    assert "child document" not in prompt
    assert "company-wide totals or averages" not in prompt
    assert "invoiced" not in prompt
    assert "billed" not in prompt
    assert "posted" not in prompt
    assert "invoices" not in prompt
    assert "oim_jobs" not in prompt


def test_sql_pack_parent_and_child_for_company_wide_total():
    tickets_ddl = """
CREATE TABLE `tickets` (
  `ticket_id` int NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`ticket_id`)
);
"""
    invoice_docs_ddl = """
CREATE TABLE `invoice_docs` (
  `doc_id` int NOT NULL,
  `ticket_fk` int NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`doc_id`)
);
"""
    edge = RelationshipCandidate(
        left_table="invoice_docs",
        left_column="ticket_fk",
        right_table="tickets",
        right_column="ticket_id",
        authority="suffix_pk_type",
        confidence="medium",
        status="validated",
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "tickets": _table_with_ddl("tickets", tickets_ddl),
            "invoice_docs": _table_with_ddl("invoice_docs", invoice_docs_ddl),
        },
        canonical_path=[edge],
        relationships=[edge],
        dangling_keys=[
            DanglingKeyFact(
                table="invoice_docs",
                column="ticket_fk",
                stem="ticket",
                data_type="int",
                evidence_id="ev-ticket-fk",
            )
        ],
    )
    pack = build_sql_pack("total revenue", result, dialect="mysql")
    prompt = sql_from_evidence_system_prompt().lower()

    assert "### tickets" in pack
    assert "### invoice_docs" in pack
    assert "ticket_fk" in pack
    assert "Structural grain facts" in pack
    assert "invoice_docs.ticket_fk" in pack
    assert "matches read table tickets" in pack
    assert "prefer parent" not in pack.lower()
    assert "unnamed child" not in pack


def test_sql_prompt_forbids_budget_satellite_for_actual_total():
    prompt = sql_from_evidence_system_prompt().lower()

    assert "satellite" in prompt or "*_details" in prompt
    assert "budget" in prompt
    assert "actual" in prompt
    assert "gp" in prompt


def test_sql_pack_budget_and_header_both_present_for_gross_profit():
    orders_ddl = """
CREATE TABLE `orders` (
  `order_id` int NOT NULL,
  `actual_gp` decimal(15,2) NOT NULL,
  PRIMARY KEY (`order_id`)
);
"""
    budget_lines_ddl = """
CREATE TABLE `budget_lines` (
  `line_id` int NOT NULL,
  `gross_profit` decimal(15,2) NOT NULL,
  PRIMARY KEY (`line_id`)
);
"""
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "orders": _table_with_ddl("orders", orders_ddl),
            "budget_lines": _table_with_ddl("budget_lines", budget_lines_ddl),
        },
    )
    pack = build_sql_pack("total gross profit", result, dialect="mysql")

    assert "### orders" in pack
    assert "### budget_lines" in pack
    assert "actual_gp" in pack
    assert "gross_profit" in pack


def _table_with_parsed_columns(name: str, ddl: str) -> ObservedTable:
    parsed = parse_create_table(ddl)
    columns = [
        ObservedColumn(
            name=col.name,
            data_type=col.data_type,
            nullable=col.nullable,
            comment=col.comment,
        )
        for col in (parsed.columns if parsed else [])
    ]
    return ObservedTable(
        table=name,
        create_ddl=ddl.strip(),
        evidence_id=f"ev-{name}",
        primary_key=list(parsed.primary_key) if parsed else [],
        columns=columns,
    )


def _wide_jobs_create_ddl() -> str:
    """CREATE > 4000 chars with measure/lifecycle columns after the old cut point."""
    lines = [
        "CREATE TABLE `oim_jobs` (",
        "  `job_id` int(11) unsigned NOT NULL AUTO_INCREMENT,",
        "  `gross_estimated_profit` decimal(15,2) NOT NULL DEFAULT 0.00,",
    ]
    for index in range(120):
        lines.append(
            f"  `padding_col_{index:03d}` varchar(255) DEFAULT NULL "
            f"COMMENT 'filler to push ddl past 4000 bytes',"
        )
    lines.extend(
        [
            "  `actual_gp` decimal(15,2) NOT NULL DEFAULT 0.00,",
            "  `is_cancelled` tinyint(1) NOT NULL DEFAULT 0,",
            "  `deleted_at` datetime DEFAULT NULL,",
            "  PRIMARY KEY (`job_id`)",
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;",
        ]
    )
    ddl = "\n".join(lines)
    assert len(ddl) > 4000
    cut = ddl[:4000]
    assert "gross_estimated_profit" in cut
    assert "actual_gp" not in cut
    assert "is_cancelled" not in cut
    assert "deleted_at" not in cut
    return ddl


def test_sql_pack_wide_create_includes_columns_after_old_truncation_point():
    ddl = _wide_jobs_create_ddl()
    table = _table_with_parsed_columns("oim_jobs", ddl)
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={"oim_jobs": table},
    )
    pack = build_sql_pack("total gross profit", result, dialect="mysql")

    assert "### oim_jobs" in pack
    assert "gross_estimated_profit" in pack
    assert "actual_gp" in pack
    assert "is_cancelled" in pack
    assert "deleted_at" in pack
    assert "-- ... truncated ..." not in pack
    assert "KEY `" not in pack
    assert "INDEX `" not in pack


def test_sql_pack_prompt_has_no_tenant_table_names():
    prompt = sql_from_evidence_system_prompt().lower()

    assert "oim_jobs" not in prompt
    assert "invoices" not in prompt


def test_sql_pack_includes_all_read_tables_not_only_first_edge():
    proposals = _minimal_table("proposals")
    proposal_items = _minimal_table("proposal_items")
    edge = RelationshipCandidate(
        left_table="proposal_items",
        left_column="proposal_fk",
        right_table="proposals",
        right_column="proposal_id",
        authority="suffix_pk_type",
        confidence="medium",
        status="validated",
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "proposals": proposals,
            "proposal_items": proposal_items,
        },
        canonical_path=[edge],
        relationships=[edge],
    )
    pack = build_sql_pack("How many open proposals?", result, dialect="mysql")

    assert "### proposals" in pack
    assert "### proposal_items" in pack


def test_sql_pack_includes_join_candidates_when_path_exists():
    edge = RelationshipCandidate(
        left_table="invoice_items",
        left_column="invoice_fk",
        right_table="invoices",
        right_column="invoice_id",
        authority="suffix_pk_type",
        confidence="medium",
        status="validated",
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "invoices": _minimal_table("invoices"),
            "invoice_items": _minimal_table("invoice_items"),
        },
        canonical_path=[edge],
        relationships=[edge],
    )
    pack = build_sql_pack("Monthly revenue", result, dialect="mysql")

    assert "## Approved join paths (enforced" not in pack
    assert "## Join candidates (supplemental — enforced list above)" in pack
    assert "invoice_items.invoice_fk" in pack
    assert "name/type candidate" in pack
    assert "## Suggested join path" not in pack


def test_sql_pack_includes_approved_join_paths_for_declared_fk():
    edge = RelationshipCandidate(
        left_table="order_items",
        left_column="order_id",
        right_table="orders",
        right_column="order_id",
        authority="declared_fk",
        confidence="high",
        status="validated",
        constraint="fk_order_items_order",
        pairs=[["order_id", "order_id"]],
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "orders": _minimal_table("orders"),
            "order_items": _minimal_table("order_items"),
        },
        canonical_path=[edge],
        relationships=[edge],
    )
    pack = build_sql_pack("Monthly revenue", result, dialect="mysql")

    assert "## Approved join paths (enforced" in pack
    assert "order_items ↔ orders" in pack


def test_sql_pack_join_candidates_without_canonical_path_hint():
    pack = build_sql_pack(
        "Count orders",
        ExplorerResult(
            outcome="ready_for_sql",
            snapshot_id="snap",
            observed_catalog={"orders": _minimal_table("orders")},
        ),
        dialect="mysql",
    )

    assert "## Weak name-match hint" not in pack
    assert "canonical" not in pack.lower()
    assert "### orders" in pack


def _table_with_measure(name: str, measure: str = "total") -> ObservedTable:
    return ObservedTable(
        table=name,
        create_ddl=f"CREATE TABLE `{name}` (`id` int PRIMARY KEY, `{measure}` decimal(15,2));",
        evidence_id=f"ev-{name}",
        primary_key=["id"],
        columns=[],
    )


def from_join_tables(sql: str) -> set[str]:
    tables: set[str] = set()
    for match in re.finditer(r"(?i)\b(?:from|join)\s+`?([a-zA-Z_][a-zA-Z0-9_]*)`?", sql):
        tables.add(match.group(1).lower())
    return tables


def is_satellite_name(table: str) -> bool:
    parts = table.lower().split("_")
    return bool(parts) and parts[-1] in _SATELLITE_SUFFIXES


def sql_uses_satellite_only(sql: str, catalog: dict[str, ObservedTable]) -> bool:
    used = from_join_tables(sql)
    if not used:
        return False
    parents = {
        name
        for name in catalog
        if not is_satellite_name(name)
    }
    if not parents:
        return False
    return used.isdisjoint(parents) and any(is_satellite_name(name) for name in used)


def test_pack_with_hypothesis_menu_keeps_competing_fact_tables():
    jobs = _table_with_measure("jobs", "total")
    invoices = _table_with_measure("invoices", "total")
    grains = [
        CandidateGrain(
            grain_id="g0",
            fact_table="invoices",
            metric_column="total",
        ),
        CandidateGrain(
            grain_id="g1",
            fact_table="jobs",
            metric_column="total",
        ),
    ]
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={"jobs": jobs, "invoices": invoices},
    )

    pack = build_sql_pack(
        "jobs with revenue",
        result,
        candidate_grains=grains,
    )

    assert "### jobs" in pack
    assert "### invoices" in pack
    assert "## Measure hypotheses" in pack
    assert "fact=invoices.total" in pack
    assert "## Active grain" not in pack


def test_first_sql_pack_omits_active_grain_hint():
    jobs = _table_with_measure("jobs", "total")
    job_items = _table_with_measure("job_items", "qty")
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={"jobs": jobs, "job_items": job_items},
    )

    pack = build_sql_pack("top 10 highest revenue jobs", result)

    assert "### jobs" in pack
    assert "### job_items" in pack
    assert "## Active grain" not in pack
    assert "## Locked hypothesis" not in pack
    assert "fact=job_items" not in pack


def test_sql_pack_includes_structured_intent_and_tried_grains():
    jobs = _table_with_measure("jobs", "total")
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={"jobs": jobs},
    )
    pack = build_sql_pack(
        "top revenue jobs",
        result,
        structured_intent={
            "metric": "sales revenue",
            "dimensions": ["salesperson"],
            "output_preference": "ranking",
        },
        tried_grains=[
            {
                "grain_id": "g0",
                "fact_table": "contacts",
                "metric_column": "country_fk",
                "rows_count": 0,
                "reason": "invoice path unsupported by evidence",
            }
        ],
        candidate_grains=[
            CandidateGrain(
                grain_id="g1",
                fact_table="jobs",
                metric_column="total",
            )
        ],
    )

    assert "## Structured intent" in pack
    assert "metric: sales revenue" in pack
    assert "## Measure hypotheses" in pack
    assert "## Already tried" in pack
    assert "contacts.country_fk" in pack
    assert "0 rows" in pack


def test_subject_grain_prompt_is_schema_driven():
    prompt = sql_from_evidence_system_prompt().lower()
    assert "billing or posted" not in prompt
    assert "grain selection" in prompt
    assert "hypothesis menu" in prompt


def test_sql_pack_named_grain_marks_child_preferred():
    claims_ddl = """
CREATE TABLE `claims` (
  `claim_id` int NOT NULL,
  `encounter_fk` int NOT NULL,
  `amount` decimal(15,2) NOT NULL,
  PRIMARY KEY (`claim_id`)
);
"""
    encounters_ddl = """
CREATE TABLE `encounters` (
  `encounter_id` int NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`encounter_id`)
);
"""
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "claims": _table_with_ddl("claims", claims_ddl),
            "encounters": _table_with_ddl("encounters", encounters_ddl),
        },
        dangling_keys=[
            DanglingKeyFact(
                table="claims",
                column="encounter_fk",
                stem="encounter",
                data_type="int",
                evidence_id="ev-encounter-fk",
            )
        ],
    )
    pack = build_sql_pack("total claims this month", result, dialect="mysql")

    assert "question named claims" in pack
    assert "prefer child" not in pack


def test_rule_8_requires_naming_rejected_paths_in_hypothesis():
    assert "rejected_alternatives" in sql_from_evidence_system_prompt().lower()


def test_sql_uses_satellite_only_helper_detects_wrong_grain():
    sql = "SELECT COUNT(*) FROM ticket_items"
    catalog = {
        "tickets": _table_with_measure("tickets", "status"),
        "ticket_items": _table_with_measure("ticket_items", "qty"),
    }
    assert sql_uses_satellite_only(sql, catalog) is True


def test_count_question_pack_includes_parent_and_child():
    tickets = _table_with_measure("tickets", "status")
    ticket_items = _table_with_measure("ticket_items", "qty")
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={"tickets": tickets, "ticket_items": ticket_items},
    )
    pack = build_sql_pack("how many tickets", result, dialect="mysql")
    prompt = sql_from_evidence_system_prompt().lower()

    assert "### tickets" in pack
    assert "### ticket_items" in pack
    assert "header" in prompt
    assert "entity-level counts" in prompt or "entity-level count" in prompt
