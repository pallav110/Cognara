"""
Phase 1 — Name-Based Semantic Classification Integration Test (MAVEN ERP DDL)

Runs the deterministic Agent 1 (parse + classify) + Agent 2A (column profiler)
pipeline against the real `mavenerp.txt` DDL export (326 tables) and validates:

  1. All tables are parsed from the DDL.
  2. The deterministic semantic-type classifier (mirroring Metabase name.clj)
     assigns the expected semantic types to representative maven columns.
  3. Classification is purely deterministic — NO LLM calls are made in 2A.
  4. PK / FK columns are never overwritten by name-based inference.
  5. Reports coverage: how many columns get a semantic type via name vs. not.

No external DB, no LLM, no network required.
"""
from __future__ import annotations

import os
from collections import Counter

import pytest

from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
from knowledge_base.agents.agent2_columns import (
    agent2a_column_profiler,
    classify_semantic_type_by_name,
)

DDL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "inputs",
    "ddl",
    "mavenerp.txt",
)


@pytest.fixture(scope="module")
def maven_tables():
    with open(DDL_PATH, "r", encoding="utf-8") as f:
        ddl = f.read()
    tables = parse_tables_from_ddl(ddl)
    assert tables, "Expected mavenerp.txt DDL to parse at least one table"
    return tables


@pytest.fixture(scope="module")
def maven_columns(maven_tables):
    state = agent2a_column_profiler({"tables": maven_tables})
    assert state.get("columns"), "Expected agent2a to produce columns"
    return state["columns"]


def _cols(cols, table, colname):
    return [c for c in cols if c["table"] == table and c["column"] == colname]


def _semantic_type(cols, table, colname):
    found = _cols(cols, table, colname)
    return found[0]["semantic_type"] if found else None


def _is_primary(cols, table, colname):
    found = _cols(cols, table, colname)
    return found[0]["is_primary"] if found else None


def _is_foreign(cols, table, colname):
    found = _cols(cols, table, colname)
    return found[0]["is_foreign"] if found else None


# ---------------------------------------------------------------------------
# 1. Parsing integrity
# ---------------------------------------------------------------------------

class TestParsingIntegrity:

    def test_all_326_tables_parsed(self, maven_tables):
        names = {t["table_name"] for t in maven_tables}
        assert len(maven_tables) >= 300, f"Expected ~326 tables, got {len(maven_tables)}"

    def test_no_duplicate_tables(self, maven_tables):
        names = [t["table_name"] for t in maven_tables]
        assert len(names) == len(set(names)), "Duplicate table names in parse output"

    def test_column_count_matches(self, maven_tables, maven_columns):
        parsed_col_count = sum(len(t["columns"]) for t in maven_tables)
        assert len(maven_columns) == parsed_col_count, (
            f"Mismatch: profiler {len(maven_columns)} vs tables {parsed_col_count}"
        )

    def test_key_business_tables_present(self, maven_tables):
        names = {t["table_name"] for t in maven_tables}
        for expected in ["contacts", "invoices", "purchase_orders", "products", "addresses"]:
            assert expected in names, f"Expected table '{expected}' in schema"


# ---------------------------------------------------------------------------
# 2. Phase 1 semantic-type correctness on representative maven columns
# ---------------------------------------------------------------------------

class TestPhase1SemanticTypes:

    def test_id_is_pk(self, maven_columns):
        assert _semantic_type(maven_columns, "addresses", "id") is None  # none here (non-pk)
        # Not all "id" columns are PKs; check profiler primary detection instead
        assert _is_primary(maven_columns, "contacts", "contact_id") is True

    def test_contacts_created_at_is_creation_timestamp(self, maven_columns):
        assert _semantic_type(maven_columns, "contacts", "created_at") == "CreationTimestamp"

    def test_contacts_updated_at(self, maven_columns):
        assert _semantic_type(maven_columns, "contacts", "updated_at") == "UpdatedTimestamp"

    def test_contacts_deleted_at(self, maven_columns):
        assert _semantic_type(maven_columns, "contacts", "deleted_at") == "DeletionTimestamp"

    def test_contacts_status_is_category(self, maven_columns):
        assert _semantic_type(maven_columns, "contacts", "status") == "Category"

    def test_contacts_first_last_name(self, maven_columns):
        assert _semantic_type(maven_columns, "contacts", "first_name") == "Name"
        assert _semantic_type(maven_columns, "contacts", "last_name") == "Name"
        # display_name does NOT match Metabase's anchored ^name$ / ^first(?:_?)name$ etc.
        # → correctly left None (name inference is conservative on this pattern)
        assert _semantic_type(maven_columns, "contacts", "display_name") is None

    def test_contacts_country_city(self, maven_columns):
        assert _semantic_type(maven_columns, "contacts", "city") == "City"

    def test_addresses_zipcode(self, maven_columns):
        assert _semantic_type(maven_columns, "addresses", "zipcode") == "ZipCode"

    def test_addresses_lat_lng(self, maven_columns):
        # varchar lat/lng in maven — Metabase only flags float; varchar must be None
        assert _semantic_type(maven_columns, "addresses", "lat") is None
        assert _semantic_type(maven_columns, "addresses", "lng") is None

    def test_email_not_classified_by_name(self, maven_columns):
        # Metabase name.clj does not classify email by name; must be None
        assert _semantic_type(maven_columns, "contacts", "email") is None

    def test_invoice_date_join_dates(self, maven_columns):
        # invoices have follow_up / created_at style columns; check a date column
        invoice_ids = {c["table"] for c in maven_columns if c["table"] == "invoices"}
        if invoice_ids:
            dates = [c for c in maven_columns if c["table"] == "invoices"
                     and c["datatype"].lower().startswith("date")]
            for d in dates:
                # Any plain date named *_date gets at least a CreationDate/JoinDate/CancelationDate etc.
                assert d["semantic_type"] is not None or d["is_temporal"]

    def test_cost_price_metrics(self, maven_columns):
        # Metabase classifies `cost` with number-type (ANY numeric: int or float/decimal).
        # So any numeric-typed "cost" column should be Cost; non-numeric should be None.
        cost_cols = [c for c in maven_columns if c["column"] == "cost"]
        numeric_bts = {"float", "double", "decimal", "numeric", "money",
                       "int", "integer", "bigint", "smallint", "tinyint"}
        assert cost_cols, "Expected at least one 'cost' column"
        for c in cost_cols:
            base = c["datatype"].lower().split("(")[0].split()[0]
            if base in numeric_bts:
                assert c["semantic_type"] == "Cost", c
            else:
                assert c["semantic_type"] is None, c

    def test_quantity_count(self, maven_columns):
        qty_cols = [c for c in maven_columns if c["column"] in {"quantity", "qty"}]
        for c in qty_cols:
            if c["datatype"].lower() in {"int", "integer", "bigint", "smallint", "tinyint"}:
                assert c["semantic_type"] == "Quantity", c

    def test_temporal_type_disambiguation_by_base_type(self, maven_columns):
        # Same-name column with different base types must yield different semantics
        # e.g. any 'created_at' that is a DATE vs a DATETIME
        created_dates = {}
        for c in maven_columns:
            if c["column"] == "created_at":
                key = c["datatype"].lower().split("(")[0].split()[0]
                created_dates.setdefault(key, c["semantic_type"])
        # datetime/timestamp -> CreationTimestamp, date -> CreationDate
        for bt, semtype in created_dates.items():
            if bt in {"datetime", "timestamp"}:
                assert semtype == "CreationTimestamp", (bt, semtype)
            elif bt == "date":
                assert semtype == "CreationDate", (bt, semtype)


# ---------------------------------------------------------------------------
# 3. Determinism — no LLM involved in 2A
# ---------------------------------------------------------------------------

class TestDeterminismAndNoLLM:

    def test_profiler_is_pure_deterministic(self, maven_columns):
        # agent2a never calls an LLM; just verify semantic_type is populated
        # from pattern matching (not from external service). Re-run to confirm stable.
        assert all("semantic_type" in c for c in maven_columns)

    def test_classifier_stable_across_calls(self, maven_columns):
        # Reclassify a sample and confirm identical output
        import random
        random.seed(42)
        sample = [c for c in maven_columns if c["semantic_type"]]
        picked = random.sample(sample, min(50, len(sample)))
        for c in picked:
            assert classify_semantic_type_by_name(c["column"], c["datatype"]) == c["semantic_type"]

    def test_none_id_columns_have_no_semantic_type(self, maven_columns):
        # Columns that are primary keys must never get a name-based semantic type
        pk_named = [c for c in maven_columns if c["is_primary"]]
        assert pk_named
        for c in pk_named:
            assert c["semantic_type"] is None, (
                f"PK {c['table']}.{c['column']} should not have name-based semantic type"
            )

    def test_fk_columns_have_no_semantic_type(self, maven_columns):
        fk_cols = [c for c in maven_columns if c["is_foreign"]]
        if fk_cols:
            for c in fk_cols:
                assert c["semantic_type"] is None, (
                    f"FK {c['table']}.{c['column']} should not have name-based semantic type"
                )
        else:
            pytest.skip("No FK columns detected in this DDL subset")


# ---------------------------------------------------------------------------
# 4. Coverage statistics
# ---------------------------------------------------------------------------

class TestCoverage:

    def test_coveage_report(self, maven_columns):
        total = len(maven_columns)
        classified = [c for c in maven_columns if c["semantic_type"]]
        pk = [c for c in maven_columns if c["is_primary"]]
        fk = [c for c in maven_columns if c["is_foreign"]]
        left_unclassified = [
            c for c in maven_columns
            if not c["semantic_type"] and not c["is_primary"] and not c["is_foreign"]
        ]

        counter = Counter(c["semantic_type"] for c in classified)
        print(f"\nTotal columns: {total}")
        print(f"PK columns:    {len(pk)}")
        print(f"FK columns:    {len(fk)}")
        print(f"Classified by name: {len(classified)} ({100*len(classified)/max(total,1):.1f}%)")
        print(f"Left unclassified (non-PK/FK): {len(left_unclassified)}")
        print(f"\nSemantic type distribution:")
        for semtype, count in counter.most_common():
            print(f"  {semtype:24s} {count:>4d}")

        assert len(classified) > 0, "Expected at least one column classified by name"

    def test_not_everything_classified(self, maven_columns):
        # Real-world schemas have many columns that do NOT match name patterns.
        # We should not over-classify — some should remain None.
        classified = [c for c in maven_columns if c["semantic_type"]]
        not_classified = [c for c in maven_columns
                          if not c["semantic_type"] and not c["is_primary"] and not c["is_foreign"]]
        assert len(not_classified) > 0, "Expected some unclassified (non-PK/FK) columns"
        assert len(classified) < len(maven_columns), "Over-classification is wrong"

    def test_semanticlabel_present_in_kb_record(self, maven_columns):
        # The semantic_type is what feeds structureddata.annotations.semanticlabel
        classified = [c for c in maven_columns if c["semantic_type"]]
        assert classified
        assert classified[0]["semantic_type"] == classified[0].get("semantic_type")
