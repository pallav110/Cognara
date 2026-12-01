"""Evidence notebook, paths, completeness, prompts, merge clerk."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from langchain_core.messages import AIMessage

from simple_nlsql.schema_explorer.completeness import (
    bridge_stem_nudge,
    evidence_sufficient,
    format_gap_nudge,
    is_named_grain_table,
    should_suggest_parent_follow,
    _question_needs_metric_table_read,
)
from simple_nlsql.schema_explorer.contracts import (
    DanglingKeyFact,
    EvidenceNotebook,
    ExplorerRequest,
    ExplorerStats,
    ObservedColumn,
    ObservedTable,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.graph import _initial_agent_state
from simple_nlsql.schema_explorer.index_message import format_table_index_message
from simple_nlsql.schema_explorer.merge import (
    inject_table_index,
    merge_decision_record,
    merge_tool_result,
    new_merge_state,
    render_notebook_text,
    render_scratchpad_for_model,
    stem_matches_table,
)
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.outcome import build_explorer_result, determine_outcome
from simple_nlsql.schema_explorer.parent_follow import apply_parent_follow_after_read
from simple_nlsql.schema_explorer.path_selection import score_edge, select_canonical_path
from simple_nlsql.schema_explorer.prompts import (
    EXPLORER_SYSTEM,
    TRACE_GAP_PROTOCOL,
    TRACE_JOIN_PLAYBOOK,
)
from simple_nlsql.schema_explorer.relationships import apply_validation_to_state
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.state import ExplorerState
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema
from simple_nlsql.schema_explorer.term_expand import expand_search_terms_sync, prioritize_subject_terms
from simple_nlsql.schema_explorer.turn_prompt import build_turn_system_prompt
from simple_nlsql.schema_explorer.unread_candidates import MAX_UNREAD_CANDIDATES, list_unread_candidates
from simple_nlsql.schema_explorer import merge as merge_module

FIXTURE = Path(__file__).parent / "fixtures" / "small_schema.sql"
FIXTURES_DIR = Path(__file__).parent / "fixtures"
MERGE_SCHEMA_PATH = FIXTURES_DIR / "merge_schema.sql"
SMALL_SCHEMA_PATH = FIXTURES_DIR / "small_schema.sql"


def test_inject_table_index_adds_observation(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(state, ["orders", "customers"], table_index=snapshot.table_index)
    assert len(state.observations) == 1
    assert state.observations[0].kind == "index"
    assert "orders" in state.seen_tables
    assert "customers" in state.seen_tables


def test_index_message_lists_all_effective_tables():
    message = format_table_index_message(
        ["customers", "orders"],
        "How many orders?",
    )

    assert "orders" in message
    assert "customers" in message
    assert message.count("How many orders?") == 1
    assert "Authorized tables" in message


def test_index_message_excludes_non_effective(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    message = format_table_index_message(
        ["orders"],
        "Count orders",
        table_index=snapshot.table_index,
    )

    assert "orders" in message
    assert "customers" not in message


def test_initial_state_message_contains_index():
    request = ExplorerRequest(
        question="Revenue by customer",
        snapshot_id="snap-1",
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
    )
    state = _initial_agent_state(request, search_terms=["order"])

    content = state["messages"][0].content
    assert "Authorized tables" in content
    assert "Revenue by customer" in content
    assert "orders" in content


def test_explorer_system_prompt_does_not_claim_hidden_index():
    assert "was injected" not in EXPLORER_SYSTEM.lower()
    assert "first message contains" in EXPLORER_SYSTEM.lower()


def test_explorer_system_contains_trace_and_gap_protocol():
    lowered = EXPLORER_SYSTEM.lower()
    assert "anchor discovery" in lowered
    assert "trace & audit" in lowered
    assert "formulate the information gap" in lowered
    assert "expand search & verify join" in lowered
    assert "trace & gap protocol" in TRACE_GAP_PROTOCOL.lower()


def test_explorer_prompts_have_no_domain_wordlists():
    combined = f"{EXPLORER_SYSTEM}\n{TRACE_JOIN_PLAYBOOK}\n{TRACE_GAP_PROTOCOL}".lower()
    for banned in (
        "revenue",
        "sales_rep",
        "invoice_type",
        "metric synonym",
        "entity-like",
        "salesperson",
        "maven",
        "oim_",
    ):
        assert banned not in combined


def test_search_with_new_hits_has_positive_gain(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)

    result = merge_tool_result(
        state,
        "search_schema",
        search_schema("orders", context),
        table_index=context.table_index,
    )
    assert result.information_gain >= 1
    assert result.streak_eligible is False


def test_repeat_search_on_known_tables_has_neutral_gain(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap_repeat",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(state, ["orders", "customers"], table_index=context.table_index)
    state.compute_information_gain()

    result = merge_tool_result(
        state,
        "search_schema",
        search_schema("orders", context),
        table_index=context.table_index,
    )
    assert result.information_gain == 0
    assert result.streak_eligible is False


def test_empty_search_has_streak_eligible_zero_gain(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap_empty",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    state.compute_information_gain()

    result = merge_tool_result(
        state,
        "search_schema",
        search_schema("zzzznonexistent", context),
        table_index=context.table_index,
    )
    assert result.information_gain == 0
    assert result.streak_eligible is True


def test_read_turn_has_positive_gain(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap2",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)

    result = merge_tool_result(
        state,
        "read_schema",
        read_schema("orders", context),
        table_index=context.table_index,
    )
    assert result.information_gain >= 1


def test_rejected_path_does_not_count_as_gain():
    state = new_merge_state("snap3")
    state.compute_information_gain()
    merge_decision_record(
        state,
        highest_gap="hub choice",
        thinking_summary="reject satellite",
        rejected_paths=["inventory_items as qty source"],
        open_questions=[],
        hypotheses=[],
    )
    gain = state.compute_information_gain()
    assert gain == 0


_RICH_DDL = """
CREATE TABLE `status_rows` (
  `row_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` enum('open','closed') NOT NULL,
  `note` varchar(100) DEFAULT NULL COMMENT 'Row note',
  `event_date` date NOT NULL,
  PRIMARY KEY (`row_id`),
  KEY `idx_status_event` (`status`, `event_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

def test_column_with_comment_appears_in_notebook_text(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "small",
        SMALL_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("customers", context),
        table_index=context.table_index,
    )

    text = render_notebook_text(state)
    assert "comment: 'Customer full name'" in text
    assert "columns:" in text
    assert "- name (" in text


def test_enum_values_appear_in_notebook_text(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rich",
        _RICH_DDL,
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["status_rows"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("status_rows", context),
        table_index=context.table_index,
    )

    text = render_notebook_text(state)
    assert "enum('open','closed')" in text
    assert "indexed with event_date" in text


def test_renderer_has_no_tenant_specific_strings():
    import inspect

    from simple_nlsql.schema_explorer import merge as merge_module

    source = inspect.getsource(merge_module.render_notebook_text)
    for banned in ("maven", "oim_", "invoice_type", "sales_rep"):
        assert banned not in source



_WIDE_DDL = """
CREATE TABLE `wide_fact` (
  `fact_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` enum('open','closed') NOT NULL,
  `note` varchar(100) DEFAULT NULL COMMENT 'Row note',
  `amount` decimal(10,2) NOT NULL,
  `event_date` date NOT NULL,
  `parent_fk` int(11) DEFAULT NULL,
  `col01` int(11) DEFAULT NULL,
  `col02` int(11) DEFAULT NULL,
  `col03` int(11) DEFAULT NULL,
  `col04` int(11) DEFAULT NULL,
  `col05` int(11) DEFAULT NULL,
  `col06` int(11) DEFAULT NULL,
  `col07` int(11) DEFAULT NULL,
  `col08` int(11) DEFAULT NULL,
  `col09` int(11) DEFAULT NULL,
  `col10` int(11) DEFAULT NULL,
  PRIMARY KEY (`fact_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_POLYMORPHIC_DDL = """
CREATE TABLE `line_items` (
  `item_id` int(11) NOT NULL AUTO_INCREMENT,
  `module` enum('product','service') NOT NULL,
  `module_id` int(11) NOT NULL,
  `quantity` int(11) DEFAULT NULL,
  PRIMARY KEY (`item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_scratchpad_labels_polymorphic_pair(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "poly",
        _POLYMORPHIC_DDL,
        connection_id=3,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["line_items"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("line_items", context),
        table_index=context.table_index,
    )

    scratchpad = render_scratchpad_for_model(state)
    assert "polymorphic" in scratchpad
    assert "module" in scratchpad
    assert "module_id" in scratchpad


_POLYMORPHIC_DDL = """
CREATE TABLE `line_items` (
  `item_id` int(11) NOT NULL AUTO_INCREMENT,
  `module` enum('product','service') NOT NULL,
  `module_id` int(11) NOT NULL,
  `quantity` int(11) DEFAULT NULL,
  PRIMARY KEY (`item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_scratchpad_labels_polymorphic_pair(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "poly",
        _POLYMORPHIC_DDL,
        connection_id=3,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["line_items"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("line_items", context),
        table_index=context.table_index,
    )

    scratchpad = render_scratchpad_for_model(state)
    assert "polymorphic" in scratchpad
    assert "module" in scratchpad
    assert "module_id" in scratchpad


def test_scratchpad_includes_comment_and_enum(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "wide",
        _WIDE_DDL,
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["wide_fact"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("wide_fact", context),
        table_index=context.table_index,
    )

    scratchpad = render_scratchpad_for_model(state)
    assert "enum('open','closed')" in scratchpad
    assert "Row note" in scratchpad
    assert "parent_fk" in scratchpad


def test_scratchpad_shorter_than_full_notebook(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "wide2",
        _WIDE_DDL,
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["wide_fact"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("wide_fact", context),
        table_index=context.table_index,
    )

    scratchpad = render_scratchpad_for_model(state)
    notebook = render_notebook_text(state)
    assert len(scratchpad) < len(notebook)



def test_record_decision_populates_rejected_paths_and_hypotheses():
    state = new_merge_state("snap1")
    merge_decision_record(
        state,
        highest_gap="choose revenue hub",
        thinking_summary="invoices has total; gongs plan does not",
        rejected_paths=["sales_rep_gongs_plans — no invoice total"],
        open_questions=[],
        hypotheses=["revenue on invoices.total"],
    )

    assert len(state.rejected_paths) == 1
    assert "gongs" in state.rejected_paths[0].reason
    assert len(state.hypotheses) >= 1
    assert any("invoices" in hyp.claim for hyp in state.hypotheses)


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


def _validated_edge(
    *,
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
    authority: str = "suffix_pk_type",
) -> RelationshipCandidate:
    return RelationshipCandidate(
        left_table=left_table,
        left_column=left_column,
        right_table=right_table,
        right_column=right_column,
        authority=authority,  # type: ignore[arg-type]
        confidence="high",
        status="validated",
        reasons=["test"],
    )


def _observed_table(table: str, *columns: str) -> ObservedTable:
    return ObservedTable(
        table=table,
        create_ddl=f"CREATE TABLE `{table}` ()",
        evidence_id=f"ev_{table}",
        primary_key=["id"],
        columns=[ObservedColumn(name=column, data_type="decimal(15,2)") for column in columns],
    )


def _notebook_with_tables(
    *,
    tables: dict[str, ObservedTable],
    relationships: list[RelationshipCandidate],
    dangling_keys: list[DanglingKeyFact] | None = None,
) -> EvidenceNotebook:
    return EvidenceNotebook(
        snapshot_id="test",
        observed_catalog=tables,
        relationships=relationships,
        dangling_keys=dangling_keys or [],
    )


def test_two_table_fixture_one_validated_edge(merge_context: ExplorerToolContext):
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
    notebook = apply_validation_to_state(
        state,
        effective_tables=merge_context.effective_tables,
        table_index=merge_context.table_index,
    )

    path = select_canonical_path(notebook, anchor_tables=["invoices", "oim_jobs"])
    assert len(path) == 1
    assert path[0].left_table == "invoices"
    assert path[0].right_table == "oim_jobs"


def test_ambiguous_job_fk_parents_returns_empty_path(tmp_path: Path):
    ddl = """
CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `job_fk` int(11) NOT NULL,
  PRIMARY KEY (`invoice_id`)
);

CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  PRIMARY KEY (`job_id`)
);

CREATE TABLE `oim_jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  PRIMARY KEY (`job_id`)
);
"""
def test_junction_penalty_prefers_direct_fk():
    from simple_nlsql.schema_explorer.contracts import EvidenceNotebook

    direct = _validated_edge(
        left_table="oim_jobs",
        left_column="sales_rep_fk",
        right_table="contacts",
        right_column="contact_id",
        authority="role_comment",
    )
    junction = _validated_edge(
        left_table="oim_jobs",
        left_column="sales_rep_fk",
        right_table="oim_project_sales_reps",
        right_column="sales_rep_id",
        authority="suffix_pk_type",
    )

    empty_notebook = EvidenceNotebook(snapshot_id="x")
    assert score_edge(direct, empty_notebook) > score_edge(junction, empty_notebook)


def test_build_explorer_result_populates_canonical_path(merge_context: ExplorerToolContext):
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

    request = ExplorerRequest(
        question="Revenue by job",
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

    assert len(result.canonical_path) == 1
    assert result.canonical_path[0].right_table == "oim_jobs"


def test_orphan_metric_table_does_not_block_canonical_path():
    notebook = _notebook_with_tables(
        tables={
            "groups": _observed_table("groups", "group_name"),
            "contacts": _observed_table("contacts", "display_name"),
            "tbl_ar_aging_payments": _observed_table("tbl_ar_aging_payments", "amount_received"),
            "oim_jobs": _observed_table("oim_jobs", "total", "subtotal"),
        },
        relationships=[
            _validated_edge(
                left_table="tbl_ar_aging_payments",
                left_column="group_id",
                right_table="groups",
                right_column="group_id",
            ),
            _validated_edge(
                left_table="tbl_ar_aging_payments",
                left_column="contact_fk",
                right_table="contacts",
                right_column="contact_id",
            ),
            _validated_edge(
                left_table="contacts",
                left_column="group_fk",
                right_table="groups",
                right_column="group_id",
            ),
        ],
    )

    path = select_canonical_path(
        notebook,
        question="give me top 10 clients in our organization.",
    )

    assert path
    path_tables = {edge.left_table for edge in path} | {edge.right_table for edge in path}
    assert "oim_jobs" not in path_tables
    sufficient, reason = evidence_sufficient(
        notebook,
        structured_intent=None,
        canonical_path=path,
        question="give me top 10 clients in our organization.",
    )
    assert sufficient is True
    assert reason is None


def test_disconnected_metric_cluster_prefers_entity_component():
    notebook = _notebook_with_tables(
        tables={
            "products": _observed_table("products", "name"),
            "oim_job_items": _observed_table("oim_job_items", "quantity", "product_fk"),
            "sales_order_items": _observed_table("sales_order_items", "qty", "total", "job_fk"),
            "sales_order": _observed_table("sales_order", "total"),
        },
        relationships=[
            _validated_edge(
                left_table="oim_job_items",
                left_column="product_fk",
                right_table="products",
                right_column="product_id",
            ),
            _validated_edge(
                left_table="sales_order_items",
                left_column="sales_order_fk",
                right_table="sales_order",
                right_column="id",
            ),
        ],
    )

    path = select_canonical_path(
        notebook,
        question="give me top 5 most sold products",
    )

    assert path
    path_tables = {edge.left_table for edge in path} | {edge.right_table for edge in path}
    assert "products" in path_tables
    assert "sales_order_items" not in path_tables


def test_bridge_stem_nudge_suggests_unread_parent_table():
    notebook = _notebook_with_tables(
        tables={
            "sales_order_items": _observed_table("sales_order_items", "qty", "job_fk"),
            "products": _observed_table("products", "name"),
        },
        relationships=[],
        dangling_keys=[
            DanglingKeyFact(
                table="sales_order_items",
                column="job_fk",
                stem="job",
                data_type="int(11)",
                evidence_id="ev_soi",
            ),
        ],
    )

    hint = bridge_stem_nudge(
        notebook,
        effective_tables=frozenset({"sales_order_items", "products", "oim_jobs", "jobs"}),
        block_reason="path slot uncovered",
    )

    assert hint is not None
    assert "job" in hint
    assert "oim_jobs" in hint or "jobs" in hint


_INVOICE_DOCS_TICKETS_DDL = """
CREATE TABLE `invoice_docs` (
  `doc_id` int(11) NOT NULL AUTO_INCREMENT,
  `ticket_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  `snh` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`doc_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `tickets` (
  `ticket_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  `snh` decimal(15,2) DEFAULT 0.00 COMMENT 'shipping',
  PRIMARY KEY (`ticket_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_bridge_stem_nudge_single_read_company_wide_total(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "invoice_docs_parent",
        _INVOICE_DOCS_TICKETS_DDL,
        connection_id=30,
        company_code="test",
        database="testdb",
    )
    effective = ["invoice_docs", "tickets"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("invoice_docs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    hint = bridge_stem_nudge(
        notebook,
        effective_tables=effective,
        question="total shipping and handling revenue",
    )

    assert hint is not None
    assert "tickets" in hint
    assert "ticket_fk" in hint
    assert "parent grain" in hint


def test_format_gap_nudge_parent_after_single_child_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "gap_parent_child",
        _INVOICE_DOCS_TICKETS_DDL,
        connection_id=31,
        company_code="test",
        database="testdb",
    )
    effective = ["invoice_docs", "tickets"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("invoice_docs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()
    question = "total shipping and handling revenue"

    gaps_after_child = format_gap_nudge(
        notebook,
        question=question,
        effective_tables=effective,
        search_patterns=["total", "shipping"],
    )
    joined = " ".join(gaps_after_child).lower()
    assert "tickets" in joined
    assert "parent grain" in joined or "ticket_fk" in joined

    merge_tool_result(
        state,
        "read_schema",
        read_schema("tickets", context),
        table_index=context.table_index,
    )
    notebook_after_parent = state.to_notebook()
    gaps_after_parent = format_gap_nudge(
        notebook_after_parent,
        question=question,
        effective_tables=effective,
        search_patterns=["total", "shipping"],
    )
    parent_gaps = [
        line
        for line in gaps_after_parent
        if "parent grain" in line.lower() or "ticket_fk" in line.lower()
    ]
    assert not parent_gaps


def test_apply_merge_after_tool_does_not_auto_read_parent(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "no_auto_parent",
        _INVOICE_DOCS_TICKETS_DDL,
        connection_id=32,
        company_code="test",
        database="testdb",
    )
    effective = ["invoice_docs", "tickets"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    child = read_schema("invoice_docs", context)

    apply_merge_after_tool(
        merge_state,
        "read_schema",
        child,
        table_index=context.table_index,
        effective_tables=effective,
        tool_context=context,
        question="total shipping and handling revenue",
    )

    assert "invoice_docs" in merge_state.observed_catalog
    assert "tickets" not in merge_state.observed_catalog


def test_find_parent_follow_target_still_suggests_parent(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "parent_hint",
        _INVOICE_DOCS_TICKETS_DDL,
        connection_id=33,
        company_code="test",
        database="testdb",
    )
    effective = ["invoice_docs", "tickets"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("invoice_docs", context),
        table_index=context.table_index,
    )

    from simple_nlsql.schema_explorer.parent_follow import find_parent_follow_target

    parent = find_parent_follow_target(
        merge_state.to_notebook(),
        "invoice_docs",
        effective,
        tool_context=context,
    )
    assert parent == "tickets"


def test_bridge_stem_nudge_not_fired_for_entity_subject_question():
    notebook = _notebook_with_tables(
        tables={"invoice_docs": _observed_table("invoice_docs", "ticket_fk", "total", "snh")},
        relationships=[],
        dangling_keys=[
            DanglingKeyFact(
                table="invoice_docs",
                column="ticket_fk",
                stem="ticket",
                data_type="int(11)",
                evidence_id="ev_doc",
            ),
        ],
    )

    hint = bridge_stem_nudge(
        notebook,
        effective_tables=["invoice_docs", "tickets"],
        question="how many open tickets",
    )

    assert hint is None


_BUDGET_HEADER_DDL = """
CREATE TABLE `budget_lines` (
  `line_id` int(11) NOT NULL AUTO_INCREMENT,
  `gross_profit` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`line_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `orders` (
  `order_id` int(11) NOT NULL AUTO_INCREMENT,
  `actual_gp` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`order_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_competing_header_gap_when_only_budget_table_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "budget_header",
        _BUDGET_HEADER_DDL,
        connection_id=40,
        company_code="test",
        database="testdb",
    )
    effective = ["budget_lines", "orders"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "search_schema",
        search_schema("profit", context, question="total gross profit"),
        table_index=context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("budget_lines", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()
    question = "total gross profit"

    gaps = format_gap_nudge(
        notebook,
        question=question,
        effective_tables=effective,
        merge_state=state,
        search_terms=["profit"],
        search_patterns=["profit"],
    )
    joined = " ".join(gaps).lower()
    assert (
        "satellite/budget" in joined
        or "production header" in joined
        or "unread tables still match" in joined
    )

    merge_tool_result(
        state,
        "read_schema",
        read_schema("orders", context),
        table_index=context.table_index,
    )
    gaps_after_header = format_gap_nudge(
        state.to_notebook(),
        question=question,
        effective_tables=effective,
        merge_state=state,
        search_terms=["profit"],
        search_patterns=["profit"],
    )
    header_gaps = [
        line
        for line in gaps_after_header
        if "production header" in line.lower() or "satellite/budget" in line.lower()
    ]
    assert not header_gaps


def test_competing_header_gap_skipped_for_budget_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "budget_question",
        _BUDGET_HEADER_DDL,
        connection_id=41,
        company_code="test",
        database="testdb",
    )
    effective = ["budget_lines", "orders"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "search_schema",
        search_schema("profit", context, question="budgeted gross profit"),
        table_index=context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("budget_lines", context),
        table_index=context.table_index,
    )

    gaps = format_gap_nudge(
        state.to_notebook(),
        question="budgeted gross profit",
        effective_tables=effective,
        merge_state=state,
        search_terms=["profit"],
        search_patterns=["profit"],
    )
    assert not any("production header" in line.lower() for line in gaps)


_RANK_ONLY_DDL = """
CREATE TABLE `groups` (
  `group_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  `rank` int(11) DEFAULT NULL,
  PRIMARY KEY (`group_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def _outcome_request(snapshot_id: str) -> ExplorerRequest:
    return ExplorerRequest(
        question="How many orders?",
        snapshot_id=snapshot_id,
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
    )


def _request(snapshot_id: str) -> ExplorerRequest:
    return ExplorerRequest(
        question="How many orders?",
        snapshot_id=snapshot_id,
        effective_tables=["orders", "customers"],
        company_code="test",
        connection_id=1,
    )


def test_outcome_ready_for_sql_when_notebook_has_table(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    ctx = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    from simple_nlsql.schema_explorer.merge import merge_read_result

    merge_read_result(merge_state, read_schema("orders", ctx), table_index=ctx.table_index)

    state: ExplorerState = ExplorerState(messages=[])
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request(snapshot.meta.snapshot_id),
        stats=ExplorerStats(),
    )
    assert outcome == "ready_for_sql"


def test_outcome_schema_insufficient_when_empty_notebook():
    merge_state = new_merge_state("abc123")
    state: ExplorerState = ExplorerState(messages=[])
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )
    assert outcome == "schema_insufficient"


def test_outcome_clarify_from_state_clarification_question():
    merge_state = new_merge_state("abc123")
    state: ExplorerState = ExplorerState(
        messages=[],
        clarification_question="Gross or net revenue?",
    )
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )
    assert outcome == "clarify"


def test_outcome_clarify_from_merge_state_clarification_question():
    merge_state = new_merge_state("abc123")
    merge_state.clarification_question = "Which date field should I use?"
    state: ExplorerState = ExplorerState(messages=[])
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )
    assert outcome == "clarify"
    assert state["clarification_question"] == "Which date field should I use?"


def test_outcome_does_not_clarify_from_final_ai_message_without_tool():
    merge_state = new_merge_state("abc123")
    state: ExplorerState = ExplorerState(
        messages=[
            AIMessage(
                content="Do you mean gross order revenue or net revenue after refunds?",
            )
        ],
    )
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )
    assert outcome != "clarify"
    assert "clarification_question" not in state


def test_build_explorer_result_clarify_populates_clarification_ask():
    merge_state = new_merge_state("abc123")
    merge_state.clarification_question = "Gross or net revenue?"
    state: ExplorerState = ExplorerState(messages=[])
    result = build_explorer_result(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
        search_terms=[],
    )
    assert result.outcome == "clarify"
    assert result.clarification is not None
    assert result.clarification.question == "Gross or net revenue?"


def test_outcome_budget_exhausted_when_empty_and_flag_set():
    merge_state = new_merge_state("abc123")
    state: ExplorerState = ExplorerState(messages=[], budget_exhausted=True)
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=_outcome_request("abc123"),
        stats=ExplorerStats(),
    )
    assert outcome == "budget_exhausted"


def test_outcome_ready_for_sql_on_budget_exhausted_with_tables(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap2",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    ctx = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    from simple_nlsql.schema_explorer.merge import merge_read_result

    merge_read_result(merge_state, read_schema("orders", ctx), table_index=ctx.table_index)

    state: ExplorerState = ExplorerState(messages=[], budget_exhausted=True)
    result = build_explorer_result(
        state=state,
        merge_state=merge_state,
        request=_outcome_request(snapshot.meta.snapshot_id),
        stats=ExplorerStats(),
        search_terms=["orders"],
    )
    assert result.outcome == "ready_for_sql"
    assert "orders" in result.observed_catalog


def test_top_n_with_only_rank_column_is_not_sufficient(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rank",
        _RANK_ONLY_DDL,
        connection_id=3,
        company_code="test",
        database="testdb",
    )
    ctx = ExplorerToolContext.from_snapshot(snapshot, ["groups"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("groups", ctx),
        table_index=ctx.table_index,
    )
    notebook = merge_state.to_notebook()
    request = ExplorerRequest(
        question="Top 10 clients by revenue",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=["groups"],
        company_code="test",
        connection_id=3,
    )

    sufficient, reason = evidence_sufficient(
        notebook,
        structured_intent=None,
        canonical_path=[],
        question=request.question,
    )
    assert sufficient is False
    assert reason == "denormalized rank shortcut unavailable"

    outcome = determine_outcome(
        state=ExplorerState(messages=[], budget_exhausted=True),
        merge_state=merge_state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["revenue"],
    )
    assert outcome == "schema_insufficient"


def test_total_customers_count_does_not_require_summable_measure_column():
    notebook = EvidenceNotebook(
        snapshot_id="x",
        observed_catalog={
            "olist_test.customers": ObservedTable(
                table="olist_test.customers",
                create_ddl="",
                evidence_id="ev_customers",
                primary_key=["customer_id"],
                columns=[
                    ObservedColumn(name="customer_id", data_type="CHAR"),
                    ObservedColumn(name="customer_unique_id", data_type="CHAR"),
                    ObservedColumn(name="customer_state", data_type="CHAR"),
                ],
            ),
        },
    )
    sufficient, reason = evidence_sufficient(
        notebook,
        structured_intent={
            "metric": "total number of customers",
            "key_entities": ["customers"],
            "output_preference": "number",
        },
        canonical_path=[],
        question="give me total customers we have",
        effective_tables=["customers", "orders", "order_payments"],
    )
    assert sufficient is True
    assert reason is None


def test_revenue_question_without_monetary_column_is_not_sufficient():
    notebook = EvidenceNotebook(
        snapshot_id="x",
        observed_catalog={
            "sellers": ObservedTable(
                table="sellers",
                create_ddl="CREATE TABLE sellers (seller_state CHAR, seller_zip_code_prefix INT)",
                evidence_id="ev_sellers",
                primary_key=["seller_id"],
                columns=[
                    ObservedColumn(name="seller_state", data_type="CHAR"),
                    ObservedColumn(name="seller_zip_code_prefix", data_type="INT"),
                ],
            ),
        },
    )
    sufficient, reason = evidence_sufficient(
        notebook,
        structured_intent={"metric": "revenue", "dimensions": ["state"]},
        canonical_path=[],
        question="Which states contribute the highest revenue?",
        effective_tables=["order_items", "orders", "sellers", "customers"],
    )
    assert sufficient is False
    assert reason == "summable measure column not read"


def test_top_n_with_metric_and_path_is_sufficient(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "merge",
        MERGE_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=10,
        company_code="test",
        database="testdb",
    )
    ctx = ExplorerToolContext.from_snapshot(snapshot, ["invoices", "oim_jobs"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    apply_merge_after_tool(
        merge_state,
        "read_schema",
        read_schema("invoices", ctx),
        table_index=ctx.table_index,
        effective_tables=ctx.effective_tables,
    )
    apply_merge_after_tool(
        merge_state,
        "read_schema",
        read_schema("oim_jobs", ctx),
        table_index=ctx.table_index,
        effective_tables=ctx.effective_tables,
    )
    notebook = merge_state.to_notebook()
    canonical_path = select_canonical_path(notebook, anchor_tables=["invoices", "oim_jobs"])
    request = ExplorerRequest(
        question="Top jobs by revenue",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=["invoices", "oim_jobs"],
        company_code="test",
        connection_id=10,
    )

    sufficient, reason = evidence_sufficient(
        notebook,
        structured_intent=None,
        canonical_path=canonical_path,
        question=request.question,
    )
    assert sufficient is True
    assert reason is None

    outcome = determine_outcome(
        state=ExplorerState(messages=[]),
        merge_state=merge_state,
        request=request,
        stats=ExplorerStats(),
        canonical_path=canonical_path,
    )
    assert outcome == "ready_for_sql"


def test_budget_exhausted_with_insufficient_evidence_is_schema_insufficient(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rank2",
        _RANK_ONLY_DDL,
        connection_id=4,
        company_code="test",
        database="testdb",
    )
    ctx = ExplorerToolContext.from_snapshot(snapshot, ["groups"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("groups", ctx),
        table_index=ctx.table_index,
    )
    request = ExplorerRequest(
        question="Top clients by revenue",
        snapshot_id=snapshot.meta.snapshot_id,
        effective_tables=["groups"],
        company_code="test",
        connection_id=4,
    )
    result = build_explorer_result(
        state=ExplorerState(messages=[], budget_exhausted=True),
        merge_state=merge_state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["client"],
    )
    assert result.outcome == "schema_insufficient"
    assert result.canonical_path == []



_RANK_DDL = """
CREATE TABLE `groups` (
  `group_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  `rank` int(11) DEFAULT NULL,
  PRIMARY KEY (`group_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_SALES_ORDER_DDL = """
CREATE TABLE `sales_order` (
  `order_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`order_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  `gl_date` date NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_PROPOSALS_DDL = """
CREATE TABLE `proposals` (
  `proposal_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`proposal_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_SALES_ORDER_DDL = """
CREATE TABLE `sales_order` (
  `order_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`order_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  `gl_date` date NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_PROPOSALS_DDL = """
CREATE TABLE `proposals` (
  `proposal_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`proposal_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


_TICKETS_WITH_ITEMS_DDL = """
CREATE TABLE `tickets` (
  `ticket_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`ticket_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `ticket_items` (
  `item_id` int(11) NOT NULL AUTO_INCREMENT,
  `ticket_id` int(11) NOT NULL,
  PRIMARY KEY (`item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_JOBS_REVENUE_DDL = """
CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_JOBS_CHARGES_DDL = """
CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `charges` (
  `charge_id` int(11) NOT NULL AUTO_INCREMENT,
  `job_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`charge_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `receipts` (
  `receipt_id` int(11) NOT NULL AUTO_INCREMENT,
  `job_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`receipt_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_PATIENTS_CHARGES_DDL = """
CREATE TABLE `patients` (
  `patient_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`patient_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `charges` (
  `charge_id` int(11) NOT NULL AUTO_INCREMENT,
  `patient_fk` int(11) NOT NULL,
  `claim_fk` int(11) DEFAULT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`charge_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_subject_unread_gap_turn_zero(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "tickets_idx",
        _TICKETS_WITH_ITEMS_DDL,
        connection_id=20,
        company_code="test",
        database="testdb",
    )
    effective = ["tickets", "ticket_items", "invoices"]
    notebook = EvidenceNotebook(snapshot_id=snapshot.meta.snapshot_id)

    gaps = format_gap_nudge(
        notebook,
        question="how many open tickets",
        effective_tables=effective,
    )

    joined = " ".join(gaps).lower()
    assert "tickets" in joined
    assert "subject" in joined or "read_schema" in joined
    assert "metric words" in joined or "before grepping" in joined


def test_subject_unread_gap_cleared_after_entity_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "tickets_read",
        _TICKETS_WITH_ITEMS_DDL,
        connection_id=21,
        company_code="test",
        database="testdb",
    )
    effective = ["tickets", "ticket_items", "invoices"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("tickets", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="how many open tickets",
        effective_tables=effective,
        search_patterns=[],
    )

    joined = " ".join(gaps).lower()
    assert "question subject matches unread" not in joined
    assert "question measure words" not in joined


def test_subject_unread_gap_when_only_metric_table_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_rev",
        _JOBS_REVENUE_DDL,
        connection_id=22,
        company_code="test",
        database="testdb",
    )
    effective = ["jobs", "invoices"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("invoices", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="jobs with revenue",
        effective_tables=effective,
        search_patterns=["revenue"],
    )
    joined = " ".join(gaps).lower()
    assert "jobs" in joined
    assert "unread index table" in joined or "question subject" in joined


def test_no_forced_entity_gap_for_monthly_revenue(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rev_only",
        _REVENUE_DDL,
        connection_id=23,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "sales_order", "customers"]
    notebook = EvidenceNotebook(snapshot_id=snapshot.meta.snapshot_id)

    gaps = format_gap_nudge(
        notebook,
        question="monthly revenue",
        effective_tables=effective,
    )

    joined = " ".join(gaps).lower()
    assert "question subject matches unread" not in joined


def test_no_validated_join_gap_when_untrusted_edges_only():
    notebook = EvidenceNotebook(
        snapshot_id="x",
        observed_catalog={
            "orders": _observed_table("orders", "customer_fk"),
            "customers": _observed_table("customers", "id"),
        },
        relationships=[
            RelationshipCandidate(
                left_table="orders",
                left_column="customer_fk",
                right_table="customers",
                right_column="id",
                authority="suffix_pk_type",
                confidence="high",
                status="untrusted",
                reasons=["suffix_match"],
            ),
        ],
    )

    gaps = format_gap_nudge(
        notebook,
        question="orders by customer",
        effective_tables=["orders", "customers"],
    )

    assert not any("no validated join" in line.lower() for line in gaps)


def test_metric_vocab_gap_still_present_for_ranking_without_metric_grep(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "sales_rank",
        _JOBS_CHARGES_DDL,
        connection_id=24,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="top salesperson of all time",
        search_patterns=[],
    )

    joined = " ".join(gaps).lower()
    assert "job_fk" in joined
    assert "reference this hub" in joined or "header total" in joined


def test_determine_outcome_still_ready_for_sql_with_denorm_catalog(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "denorm_out",
        _REVENUE_DDL,
        connection_id=25,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["sales_order"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("sales_order", context),
        table_index=context.table_index,
    )
    state: ExplorerState = ExplorerState(messages=[], budget_exhausted=True)
    outcome = determine_outcome(
        state=state,
        merge_state=merge_state,
        request=ExplorerRequest(
            question="top clients by revenue",
            snapshot_id=snapshot.meta.snapshot_id,
            effective_tables=["sales_order"],
            company_code="test",
            connection_id=25,
        ),
        stats=ExplorerStats(),
    )
    assert outcome == "ready_for_sql"


def test_evidence_sufficient_entity_table_not_read_trace_reason():
    notebook = EvidenceNotebook(
        snapshot_id="x",
        observed_catalog={
            "invoices": _observed_table("invoices", "total"),
        },
    )
    sufficient, reason = evidence_sufficient(
        notebook,
        structured_intent=None,
        canonical_path=[],
        question="jobs with revenue",
        effective_tables=["jobs", "invoices"],
    )
    assert sufficient is False
    assert reason == "entity_table_not_read"


_JOBS_INVOICING_STATUS_DDL = """
CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `inv_status` varchar(20) DEFAULT NULL COMMENT 'queue flag',
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_column_comment_grep_gap_after_entity_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_inv",
        _JOBS_INVOICING_STATUS_DDL,
        connection_id=31,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="jobs stuck in invoicing",
        search_patterns=["jobs"],
    )

    joined = " ".join(gaps).lower()
    assert "invoicing" in joined
    assert "comment" in joined or "column names" in joined


def test_column_comment_grep_gap_cleared_when_word_in_read_comment(tmp_path: Path):
    ddl = """
CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `inv_status` varchar(20) DEFAULT NULL COMMENT 'invoicing queue flag',
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "jobs_inv_comment",
        ddl,
        connection_id=33,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="jobs stuck in invoicing",
        search_patterns=["jobs", "invoicing"],
    )

    joined = " ".join(gaps).lower()
    assert "invoicing" not in joined or "not yet found" not in joined


def test_column_comment_grep_gap_cleared_after_search_without_read_match(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_inv3",
        _JOBS_INVOICING_STATUS_DDL,
        connection_id=34,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="jobs stuck in invoicing",
        search_patterns=["jobs", "invoicing"],
    )

    t5_lines = [g for g in gaps if "not yet found in searches" in g.lower()]
    assert t5_lines == []


def test_status_words_do_not_keep_column_comment_gap_open(tmp_path: Path):
    ddl = """
CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `job_status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "jobs_ready_avg",
        ddl,
        connection_id=35,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="how many ready jobs on average",
        search_patterns=[],
    )

    t5_lines = [g for g in gaps if "not yet found in searches" in g.lower()]
    assert t5_lines == []


def test_column_comment_grep_gap_absent_on_turn_zero():
    notebook = EvidenceNotebook(snapshot_id="x")

    gaps = format_gap_nudge(
        notebook,
        question="jobs stuck in invoicing",
        effective_tables=["jobs"],
        search_patterns=[],
    )

    joined = " ".join(gaps).lower()
    assert "not yet found in searches or read create/comments" not in joined
    assert "no tables read yet" in joined


def test_gross_profit_question_needs_metric_table_read():
    assert _question_needs_metric_table_read("give me total gross profit") is True
    assert _question_needs_metric_table_read("monthly revenue") is True
    assert _question_needs_metric_table_read("how many open tickets") is False


def test_gross_profit_unread_gap_after_invoices_only_read(tmp_path: Path):
    ddl = """
CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  `artwork_total` decimal(15,2) NOT NULL DEFAULT 0.00,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `oim_jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `actual_gp` decimal(15,2) NOT NULL DEFAULT 0.00,
  `gross_estimated_profit` decimal(15,2) DEFAULT NULL,
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `proposal_stats` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `project_gross_profit` decimal(15,2) DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "gp",
        ddl,
        connection_id=35,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "oim_jobs", "proposal_stats"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "search_schema",
        search_schema("profit", context),
        table_index=context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("invoices", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="give me total gross profit",
        effective_tables=effective,
        merge_state=state,
        search_terms=["profit", "gross", "total"],
        search_patterns=["profit", "total"],
    )

    joined = " ".join(gaps).lower()
    assert "unread" in joined
    assert "you may stop" not in joined


def test_specific_metric_phrase_gap_for_expected_revenue(tmp_path: Path):
    ddl = """
CREATE TABLE `proposals` (
  `proposal_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`proposal_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `proposal_stats` (
  `proposal_id` int(11) NOT NULL,
  `expected_revenue` decimal(15,2) DEFAULT NULL,
  PRIMARY KEY (`proposal_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "proposal_expected",
        ddl,
        connection_id=36,
        company_code="test",
        database="testdb",
    )
    effective = ["proposals", "proposal_stats"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("proposals", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="proposal expected revenue",
        effective_tables=effective,
        search_patterns=[],
    )

    joined = " ".join(gaps).lower()
    assert "question metric phrase" in joined
    assert "expected" in joined
    assert "question measure words" not in joined


def test_specific_metric_phrase_gap_cleared_when_word_in_read_column(tmp_path: Path):
    ddl = """
CREATE TABLE `jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `expected_revenue` decimal(15,2) DEFAULT NULL,
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "jobs_expected",
        ddl,
        connection_id=37,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="jobs by expected revenue",
        effective_tables=["jobs"],
        search_patterns=[],
    )

    assert not any("question metric phrase" in line.lower() for line in gaps)


def test_gross_profit_specific_metric_gap_instead_of_invoice_s2(tmp_path: Path):
    ddl = """
CREATE TABLE `oim_jobs` (
  `job_id` int(11) NOT NULL AUTO_INCREMENT,
  `actual_gp` decimal(15,2) NOT NULL DEFAULT 0.00,
  PRIMARY KEY (`job_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "jobs_gp",
        ddl,
        connection_id=38,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["oim_jobs"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("oim_jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="jobs revenue and gross profit",
        effective_tables=["oim_jobs"],
        search_patterns=[],
    )

    joined = " ".join(gaps).lower()
    assert "question metric phrase" in joined
    assert "gross" in joined or "profit" in joined
    assert "question measure words" not in joined


def test_prioritize_subject_terms_puts_entity_before_metric():
    index = ["ops_jobs", "invoices", "job_items"]
    terms = expand_search_terms_sync("jobs with revenue")
    ordered = prioritize_subject_terms(terms, "jobs with revenue", index)
    assert ordered
    first = ordered[0]
    assert first in {"jobs", "job"}
    metric_terms = [t for t in ordered if t in {"revenue", "total"}]
    assert metric_terms
    assert ordered.index(first) < ordered.index(metric_terms[0])


def test_prioritize_subject_terms_unchanged_for_monthly_revenue():
    index = ["invoices", "sales_order"]
    terms = expand_search_terms_sync("monthly revenue")
    ordered = prioritize_subject_terms(terms, "monthly revenue", index)
    assert ordered == terms


def test_turn_prompt_subject_hint_order_and_gap_line(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_hint",
        _JOBS_REVENUE_DDL,
        connection_id=30,
        company_code="test",
        database="testdb",
    )
    effective = ["jobs", "invoices"]
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    terms = expand_search_terms_sync("jobs with revenue")
    ordered = prioritize_subject_terms(terms, "jobs with revenue", effective)

    prompt = build_turn_system_prompt(
        phase="DISCOVER",
        merge_state=merge_state,
        question="jobs with revenue",
        search_terms=ordered,
        search_patterns=[],
        pivot=False,
        structured_intent=None,
        effective_tables=effective,
    )

    hints_line = next(line for line in prompt.splitlines() if line.startswith("Optional synonym hints:"))
    first_hint = hints_line.split(":", 1)[1].strip().split(",")[0].strip()
    assert first_hint in {"jobs", "job"}
    assert "Highest gap is the question subject" not in prompt
    assert "read the matching index table before grepping other question words" not in prompt


def test_format_gap_nudge_empty_catalog():
    from simple_nlsql.schema_explorer.contracts import EvidenceNotebook

    gaps = format_gap_nudge(
        EvidenceNotebook(snapshot_id="x"),
        question="Top clients",
    )
    assert gaps
    assert any("no tables read" in line.lower() for line in gaps)


def test_format_gap_nudge_after_read_not_only_no_read_tables(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rank",
        _RANK_DDL,
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["groups"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("groups", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="Top 10 clients by revenue",
    )
    assert not any(line == "Evidence gap: no_read_tables" for line in gaps)
    assert gaps


def test_metric_vocab_gap_when_ranking_question_has_header_total_only(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "sales",
        _JOBS_CHARGES_DDL,
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="top salesperson of all time",
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "job_fk" in joined
    assert "reference this hub" in joined or "header total" in joined
    assert "invoice" not in joined
    assert "you may stop" not in joined
    assert gaps


def test_metric_vocab_gap_cleared_after_question_token_search(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "sales2",
        _JOBS_CHARGES_DDL,
        connection_id=3,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="top salesperson of all time",
        search_patterns=["salesperson"],
    )
    joined = " ".join(gaps).lower()
    assert "job_fk" in joined
    assert "question measure words" not in joined


def test_inbound_gap_after_hub_read_ranking_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_hub",
        _JOBS_CHARGES_DDL,
        connection_id=40,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="top salesperson of all time",
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "job_fk" in joined
    assert "invoice" not in joined
    assert gaps


def test_inbound_gap_after_inbound_grep_with_unread_child(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_grep",
        _JOBS_CHARGES_DDL,
        connection_id=41,
        company_code="test",
        database="testdb",
    )
    effective = ["jobs", "charges", "receipts"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    merge_tool_result(
        state,
        "search_schema",
        search_schema("job_fk", context),
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="top salesperson of all time",
        search_patterns=["job_fk"],
        merge_state=state,
        effective_tables=effective,
    )
    joined = " ".join(gaps).lower()
    assert "read one of" in joined or "charges" in joined or "receipts" in joined


def test_inbound_gap_cleared_when_child_measure_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs_child",
        _JOBS_CHARGES_DDL,
        connection_id=42,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("charges", context),
        table_index=context.table_index,
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="top salesperson of all time",
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "job_fk" not in joined or "header total" not in joined


def test_no_inbound_gap_for_count_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "tickets_count",
        _TICKETS_WITH_ITEMS_DDL,
        connection_id=43,
        company_code="test",
        database="testdb",
    )
    effective = ["tickets", "ticket_items", "invoices"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("tickets", context),
        table_index=context.table_index,
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="how many open tickets",
        effective_tables=effective,
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "ticket_fk" not in joined
    assert "header total" not in joined


def test_no_inbound_gap_when_named_fact_table_read(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "list_invoices",
        _SALES_ORDER_DDL,
        connection_id=44,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["sales_order", "invoices"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("invoices", context),
        table_index=context.table_index,
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="list invoices",
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "invoice_fk" not in joined
    assert "header total" not in joined


def test_inbound_or_specific_metric_gap_for_expected_revenue_on_proposals(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "proposals_expected",
        _PROPOSALS_DDL,
        connection_id=45,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["proposals"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("proposals", context),
        table_index=context.table_index,
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="expected revenue",
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "expected" in joined or "proposal_fk" in joined


def test_inbound_gap_healthcare_shape_uses_patient_fk_not_claim(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "patients_rank",
        _PATIENTS_CHARGES_DDL,
        connection_id=46,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["patients", "charges"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("patients", context),
        table_index=context.table_index,
    )
    gaps = format_gap_nudge(
        state.to_notebook(),
        question="top patients by charges",
        search_patterns=[],
    )
    joined = " ".join(gaps).lower()
    assert "patient_fk" in joined
    assert "claim" not in joined


def test_no_metric_vocab_gap_for_count_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "props",
        _PROPOSALS_DDL,
        connection_id=4,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["proposals"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("proposals", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="open proposals",
        search_patterns=[],
    )
    assert not any("question measure words" in line.lower() for line in gaps)


def test_metric_vocab_gap_cleared_by_reading_invoices_for_revenue_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rev",
        _SALES_ORDER_DDL,
        connection_id=5,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["sales_order", "invoices"])
    state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("invoices", context),
        table_index=context.table_index,
    )
    notebook = state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="monthly revenue",
        search_patterns=["revenue"],
    )
    assert not any("question measure words" in line.lower() for line in gaps)



_REVENUE_DDL = """
CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  `gl_date` date NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `sales_order` (
  `order_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  `ttm_revenue` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`order_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `customers` (
  `customer_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`customer_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_JOB_ITEMS_DDL = """
CREATE TABLE `products` (
  `product_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`product_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `job_items` (
  `item_id` int(11) NOT NULL AUTO_INCREMENT,
  `product_fk` int(11) DEFAULT NULL,
  `quantity` int(11) DEFAULT NULL,
  PRIMARY KEY (`item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_TICKETS_DDL = """
CREATE TABLE `tickets` (
  `ticket_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`ticket_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_JOB_ITEMS_DDL = """
CREATE TABLE `products` (
  `product_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`product_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `job_items` (
  `item_id` int(11) NOT NULL AUTO_INCREMENT,
  `product_fk` int(11) DEFAULT NULL,
  `quantity` int(11) DEFAULT NULL,
  PRIMARY KEY (`item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


_TICKETS_DDL = """
CREATE TABLE `tickets` (
  `ticket_id` int(11) NOT NULL AUTO_INCREMENT,
  `status` varchar(20) DEFAULT NULL,
  PRIMARY KEY (`ticket_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoices` (
  `invoice_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`invoice_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def test_search_hit_lists_invoices_for_top_salesperson_without_invoice_term(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "sales",
        _REVENUE_DDL,
        connection_id=10,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "sales_order", "customers"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)
    merge_tool_result(
        merge_state,
        "search_schema",
        search_schema("sales", context),
        table_index=context.table_index,
    )
    # Simulate invoice also appearing in a prior grep hit (e.g. from a later search).
    merge_tool_result(
        merge_state,
        "search_schema",
        search_schema("invoice", context),
        table_index=context.table_index,
    )

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="top salesperson of all time",
        search_terms=["salesperson", "sales"],
    )

    by_table = {item.table: item for item in unread}
    assert "invoices" in by_table
    assert by_table["invoices"].reason == "search_hit"


def test_index_metric_tokens_do_not_surface_invoices_for_top_salesperson(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "sales_idx",
        _REVENUE_DDL,
        connection_id=11,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "sales_order", "customers"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="top salesperson of all time",
        search_terms=["salesperson", "sales"],
    )

    by_table = {item.table: item for item in unread}
    assert "invoices" not in by_table or by_table["invoices"].reason != "index_name_match"


def test_count_question_does_not_require_invoices_from_metric_tokens(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "tickets",
        _TICKETS_DDL,
        connection_id=12,
        company_code="test",
        database="testdb",
    )
    effective = ["tickets", "invoices"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="how many open tickets",
        search_terms=["open", "ticket"],
    )

    assert "invoices" not in [item.table for item in unread]


def test_index_name_match_does_not_list_invoices_for_revenue_only_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rev",
        _REVENUE_DDL,
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "sales_order", "customers"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="monthly revenue",
        search_terms=["revenue"],
    )

    index_matches = [item for item in unread if item.reason == "index_name_match"]
    assert "invoices" not in [item.table for item in index_matches]


def test_unread_candidates_surface_metric_tables_for_revenue_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "olist",
        _REVENUE_DDL,
        connection_id=99,
        company_code="test",
        database="testdb",
    )
    effective = ["order_items", "orders", "order_payments", "customers", "sellers"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("customers", context),
        table_index=context.table_index,
    )

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="Which states contribute the highest revenue?",
        search_terms=["state", "revenue"],
        structured_intent={"metric": "revenue", "dimensions": ["state"]},
    )

    metric_tables = [item.table for item in unread if item.reason == "metric_table_match"]
    assert "order_items" in metric_tables
    assert "order_payments" in metric_tables


def test_read_table_excluded_from_unread_list(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "rev2",
        _REVENUE_DDL,
        connection_id=2,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "sales_order", "customers"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("invoices", context),
        table_index=context.table_index,
    )

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="monthly revenue",
        search_terms=["revenue", "invoice"],
    )

    assert "invoices" not in [item.table for item in unread]


def test_search_hit_appears_as_unread_candidate(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "jobs",
        _JOB_ITEMS_DDL,
        connection_id=3,
        company_code="test",
        database="testdb",
    )
    effective = ["products", "job_items"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)
    merge_tool_result(
        merge_state,
        "search_schema",
        search_schema("job_items", context),
        table_index=context.table_index,
    )
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("products", context),
        table_index=context.table_index,
    )

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="top sold job items",
        search_terms=["job", "items", "sold"],
    )

    by_table = {item.table: item for item in unread}
    assert "job_items" in by_table
    assert by_table["job_items"].reason == "search_hit"


def test_unread_candidates_capped_at_max(tmp_path: Path):
    ddl_parts = [
        f"CREATE TABLE `entity_{idx}` (`id` int NOT NULL, PRIMARY KEY (`id`)) "
        "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;"
        for idx in range(12)
    ]
    snapshot = write_snapshot_files(
        tmp_path / "many",
        "\n".join(ddl_parts),
        connection_id=4,
        company_code="test",
        database="testdb",
    )
    effective = [f"entity_{idx}" for idx in range(12)]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)

    unread = list_unread_candidates(
        merge_state=merge_state,
        effective_tables=effective,
        question="top entity tables",
        search_terms=["entity"],
    )

    assert len(unread) <= MAX_UNREAD_CANDIDATES


def test_format_gap_nudge_with_denorm_and_unread_invoice_match(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "denorm",
        _REVENUE_DDL,
        connection_id=5,
        company_code="test",
        database="testdb",
    )
    effective = ["invoices", "sales_order", "customers"]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    inject_table_index(merge_state, effective, table_index=context.table_index)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("sales_order", context),
        table_index=context.table_index,
    )
    merge_tool_result(
        merge_state,
        "search_schema",
        search_schema("invoice", context),
        table_index=context.table_index,
    )
    notebook = merge_state.to_notebook()

    gaps = format_gap_nudge(
        notebook,
        question="Top clients by revenue",
        effective_tables=effective,
        merge_state=merge_state,
        search_terms=["revenue", "client"],
        search_patterns=["revenue"],
    )

    joined = " ".join(gaps).lower()
    assert "unread" in joined
    assert "denormalized" in joined or "rank/ttm/cached" in joined



def test_build_turn_system_prompt_contains_scratchpad(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "snap",
        FIXTURE.read_text(encoding="utf-8"),
        connection_id=1,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["orders", "customers"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("orders", context),
        table_index=context.table_index,
    )

    prompt = build_turn_system_prompt(
        phase="TRACE",
        merge_state=merge_state,
        question="How many orders?",
        search_terms=["orders"],
        search_patterns=["orders"],
        pivot=False,
        structured_intent=None,
        effective_tables=["orders", "customers"],
    )

    assert "## Scratchpad" in prompt
    assert "orders" in prompt
    assert "## Unread candidates" in prompt
    assert "## Possible remaining slots (hints — you decide)" in prompt
    assert "## Already used searches" in prompt
    assert "  - orders" in prompt
    assert "record_decision" not in prompt
    assert "call NO tools" not in prompt
    assert "you may stop" not in prompt.lower()
    assert "you judge the question grounded" not in prompt
    assert "emit_grounded_evidence" in prompt.lower()
    assert "Expanded search terms" not in prompt
    assert "Optional synonym hints: orders" in prompt


def test_trace_join_playbook_is_short():
    assert len(TRACE_JOIN_PLAYBOOK) < 1500


def test_synonym_hints_capped_at_six():
    merge_state = new_merge_state("snap-1")
    terms = [f"term{i}" for i in range(12)]
    prompt = build_turn_system_prompt(
        phase="DISCOVER",
        merge_state=merge_state,
        question="test question",
        search_terms=terms,
        search_patterns=[],
        pivot=False,
        structured_intent=None,
        effective_tables=[],
    )
    assert "Optional synonym hints:" in prompt
    assert "term5" in prompt
    assert "term6" not in prompt
    assert "(+6 more)" in prompt
    assert "Expanded search terms" not in prompt


def test_no_synonym_hints_when_terms_empty():
    merge_state = new_merge_state("snap-1")
    prompt = build_turn_system_prompt(
        phase="DISCOVER",
        merge_state=merge_state,
        question="test question",
        search_terms=[],
        search_patterns=[],
        pivot=False,
        structured_intent=None,
        effective_tables=[],
    )
    assert "Optional synonym hints" not in prompt
    assert "Expanded search terms" not in prompt


def test_turn_prompt_empty_hints_shows_none_listed_not_stop():
    from unittest.mock import patch

    merge_state = new_merge_state("snap-1")
    with patch("simple_nlsql.schema_explorer.turn_prompt.format_structural_gap_nudge", return_value=[]):
        prompt = build_turn_system_prompt(
            phase="TRACE",
            merge_state=merge_state,
            question="How many orders?",
            search_terms=["orders"],
            search_patterns=[],
            pivot=False,
            structured_intent=None,
            effective_tables=["orders", "customers"],
        )

    assert "(none listed)" in prompt
    assert "you may stop" not in prompt.lower()
    assert "call NO tools" not in prompt
    assert "not an empty hint list" in prompt


def test_turn_prompt_shows_metric_vocab_gap_for_ranking_question(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "metric_gap",
        _JOBS_CHARGES_DDL,
        connection_id=99,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )

    prompt = build_turn_system_prompt(
        phase="TRACE",
        merge_state=merge_state,
        question="top salesperson of all time",
        search_terms=["salesperson", "sales"],
        search_patterns=[],
        pivot=False,
        structured_intent=None,
        effective_tables=["jobs", "charges"],
    )

    assert "job_fk" in prompt
    assert "(none — you may stop calling tools)" not in prompt
    assert "call NO tools" not in prompt


def test_turn_prompt_inbound_hint_when_hub_gap_open(tmp_path: Path):
    snapshot = write_snapshot_files(
        tmp_path / "inbound_hint",
        _JOBS_CHARGES_DDL,
        connection_id=100,
        company_code="test",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(snapshot, ["jobs", "charges"])
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    merge_tool_result(
        merge_state,
        "read_schema",
        read_schema("jobs", context),
        table_index=context.table_index,
    )

    prompt = build_turn_system_prompt(
        phase="TRACE",
        merge_state=merge_state,
        question="top salesperson of all time",
        search_terms=["salesperson", "sales"],
        search_patterns=[],
        pivot=False,
        structured_intent=None,
        effective_tables=["jobs", "charges"],
    )

    assert "job_fk" in prompt
    assert "Highest gap is inbound from the read hub" not in prompt
    assert "grep that PK stem before treating a header total as done" not in prompt
    assert "call NO tools" not in prompt


def test_trace_join_playbook_covers_key_stems_and_scratchpad():
    assert "_fk" in TRACE_JOIN_PLAYBOOK
    assert "scratchpad" in TRACE_JOIN_PLAYBOOK.lower()
    assert "polymorphic" in TRACE_JOIN_PLAYBOOK.lower()


def test_should_suggest_parent_follow_blocks_ranking_questions():
    assert should_suggest_parent_follow(
        "top salesperson of all time",
        "oim_jobs",
        effective_tables=["oim_jobs", "groups"],
    ) is False


_CHARGES_ENCOUNTERS_DDL = """
CREATE TABLE `charges` (
  `charge_id` int(11) NOT NULL AUTO_INCREMENT,
  `encounter_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`charge_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `encounters` (
  `encounter_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`encounter_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_RECEIPTS_ORDERS_DDL = """
CREATE TABLE `receipts` (
  `receipt_id` int(11) NOT NULL AUTO_INCREMENT,
  `order_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`receipt_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `orders` (
  `order_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`order_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_CLAIMS_ENCOUNTERS_DDL = """
CREATE TABLE `claims` (
  `claim_id` int(11) NOT NULL AUTO_INCREMENT,
  `encounter_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`claim_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `encounters` (
  `encounter_id` int(11) NOT NULL AUTO_INCREMENT,
  `total` decimal(15,2) DEFAULT 0.00,
  PRIMARY KEY (`encounter_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_BILLING_SLIPS_CUSTOMERS_DDL = """
CREATE TABLE `billing_slips` (
  `slip_id` int(11) NOT NULL AUTO_INCREMENT,
  `customer_fk` int(11) NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`slip_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `customers` (
  `customer_id` int(11) NOT NULL AUTO_INCREMENT,
  `name` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`customer_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def _run_parent_follow_case(
    tmp_path: Path,
    *,
    ddl: str,
    child: str,
    parent: str,
    question: str,
    case_id: str,
) -> None:
    snapshot = write_snapshot_files(
        tmp_path / case_id,
        ddl,
        connection_id=hash(case_id) % 900 + 100,
        company_code="test",
        database="testdb",
    )
    effective = [child, parent]
    context = ExplorerToolContext.from_snapshot(snapshot, effective)
    merge_state = new_merge_state(snapshot.meta.snapshot_id)
    child_response = read_schema(child, context)
    apply_merge_after_tool(
        merge_state,
        "read_schema",
        child_response,
        table_index=context.table_index,
        effective_tables=effective,
        tool_context=context,
        question=question,
    )
    assert parent not in merge_state.observed_catalog

    followed = apply_parent_follow_after_read(
        merge_state,
        child_table=child,
        question=question,
        effective_tables=effective,
        tool_context=context,
        table_index=context.table_index,
    )
    assert not followed
    assert parent not in merge_state.observed_catalog


@pytest.mark.parametrize(
    ("ddl", "child", "parent", "question", "case_id"),
    [
        (_INVOICE_DOCS_TICKETS_DDL, "invoice_docs", "tickets", "total revenue", "tickets"),
        (_CHARGES_ENCOUNTERS_DDL, "charges", "encounters", "total revenue", "encounters"),
        (_RECEIPTS_ORDERS_DDL, "receipts", "orders", "total revenue", "orders"),
        (_CLAIMS_ENCOUNTERS_DDL, "claims", "encounters", "total claims this month", "named_claims"),
        (_BILLING_SLIPS_CUSTOMERS_DDL, "billing_slips", "customers", "total revenue", "customers_only"),
    ],
)
def test_parent_follow_auto_read_disabled(
    tmp_path: Path,
    ddl: str,
    child: str,
    parent: str,
    question: str,
    case_id: str,
) -> None:
    _run_parent_follow_case(
        tmp_path,
        ddl=ddl,
        child=child,
        parent=parent,
        question=question,
        case_id=case_id,
    )


def test_named_grain_table_blocks_parent_follow_suggestion():
    assert is_named_grain_table("claims", "total claims this month")
    assert not is_named_grain_table("charges", "total revenue")
    assert should_suggest_parent_follow(
        "total claims this month",
        "claims",
        effective_tables=["claims", "encounters"],
    ) is False
    assert should_suggest_parent_follow(
        "total revenue",
        "charges",
        effective_tables=["charges", "encounters"],
    ) is True


@pytest.mark.parametrize(
    ("stem", "table_name", "expected"),
    [
        ("job", "oim_jobs", True),
        ("job", "oim_job_items", False),
        ("job_item", "oim_job_items", True),
        ("job_item", "order_items", False),
        ("sales_rep", "oim_project_sales_reps", False),
        ("sales_rep", "contacts", False),
        ("invoice", "invoices", True),
        ("customer", "customers", True),
    ],
)
def test_stem_matches_table(stem: str, table_name: str, expected: bool) -> None:
    assert stem_matches_table(stem, table_name) is expected
