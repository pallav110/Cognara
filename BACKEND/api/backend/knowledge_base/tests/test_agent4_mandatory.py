"""
Unit tests for agent4's mandatory filter tagging logic in _normalize_constraint().

These tests verify the changes made to agent4_constraints.py:
  1. Mandatory filter detection — by explicit is_mandatory boolean field
  2. "mandatory_filter" tag is added to metadata.tags for mandatory filters
  3. is_mandatory_filter=True is set in structureddata for mandatory filters
  4. Cross-table primary_entity: BOTH the filter's SQL table AND the primary_entity are
     added to metadata.tables so MatchAny(any=["entity"]) finds cross-table filters
  5. requires_join_table and requires_join_condition are preserved in structureddata

These are pure synchronous unit tests — no Qdrant, no LLM, no async.

Run:
    cd backend && python -m pytest knowledge_base/tests/test_agent4_mandatory.py -v
"""
from __future__ import annotations

from knowledge_base.agents.agent4_constraints import _normalize_constraint


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_item(**kwargs) -> dict:
    """Build a fully-bound constraint item (post _bind_constraint) with sensible defaults."""
    defaults = {
        "description": "some constraint rule",
        "table": "orders",
        "column": "status",
        "operator": "=",
        "values": ["active"],
        "sql_fragment": None,
        "confidence": 0.8,
        "primary_entity": None,
        "requires_join_table": None,
        "requires_join_condition": None,
        "is_mandatory": False,
        # Fields set by _bind_constraint:
        "bound": True,
        "column_id": "orders.status",
        "unbound": False,
    }
    return {**defaults, **kwargs}


def _normalize(item: dict) -> dict:
    """Normalize a constraint item and return the full record."""
    return _normalize_constraint(item, record_index=0)


# ===========================================================================
# Mandatory filter detection — explicit field
# ===========================================================================

class TestMandatoryFilterDetection:

    def test_explicit_is_mandatory_tags_mandatory(self):
        """is_mandatory=True → tagged as mandatory."""
        item = _make_item(
            description="exclude_deleted: soft-deleted orders must be excluded",
            sql_fragment="orders.deleted_at IS NULL",
            confidence=0.95,
            is_mandatory=True,
        )
        record = _normalize(item)
        assert "mandatory_filter" in record["metadata"]["tags"]

    def test_explicit_is_mandatory_sets_is_mandatory_in_structureddata(self):
        """is_mandatory_filter=True is stored in structureddata for mandatory constraints."""
        item = _make_item(
            description="active_only: only active records",
            sql_fragment="orders.is_active = 1",
            confidence=0.9,
            is_mandatory=True,
        )
        record = _normalize(item)
        assert record["structureddata"]["is_mandatory_filter"] is True

    def test_explicit_is_mandatory_false_no_tag(self):
        """is_mandatory=False is not tagged."""
        item = _make_item(
            description="order amount should be positive for financial integrity",
            sql_fragment="orders.amount > 0",
            confidence=0.7,
            is_mandatory=False,
        )
        record = _normalize(item)
        assert "mandatory_filter" not in record["metadata"]["tags"]
        assert record["structureddata"]["is_mandatory_filter"] is False


# ===========================================================================
# Cross-table primary_entity: dual metadata.tables
# ===========================================================================

class TestCrossTablePrimaryEntityInMetadata:

    def test_cross_table_filter_adds_both_tables(self):
        """When primary_entity differs from table, BOTH are in metadata.tables.

        This enables MatchAny(any=["proposals"]) to find filters stored on
        "groups" table that guard the "proposals" entity.
        """
        item = _make_item(
            description="exclude_testing: groups.is_testing_account = 0",
            table="groups",
            column="is_testing_account",
            sql_fragment="groups.is_testing_account = 0",
            confidence=0.95,
            primary_entity="proposals",
            bound=False,
            column_id=None,
            is_mandatory=True,
        )
        record = _normalize(item)
        tables = record["metadata"]["tables"]
        assert "groups" in tables, "Filter's own SQL table must be in metadata.tables"
        assert "proposals" in tables, "primary_entity must be in metadata.tables for cross-table discovery"

    def test_same_table_primary_entity_no_duplicate(self):
        """When primary_entity == table, metadata.tables has no duplicate entries."""
        item = _make_item(
            description="active_orders: orders are active",
            table="orders",
            column="is_active",
            sql_fragment="orders.is_active = 1",
            confidence=0.95,
            primary_entity="orders",  # Same as table
            is_mandatory=True,
        )
        record = _normalize(item)
        tables = record["metadata"]["tables"]
        assert tables.count("orders") == 1, (
            f"'orders' appears {tables.count('orders')} times in metadata.tables, expected 1"
        )

    def test_no_primary_entity_only_table_in_metadata(self):
        """When primary_entity is None/empty, only the SQL table is in metadata.tables."""
        item = _make_item(
            description="parent_only: top-level records",
            table="proposals",
            column="parent_id",
            sql_fragment="proposals.parent_id IS NULL",
            confidence=0.95,
            primary_entity=None,
            is_mandatory=True,
        )
        record = _normalize(item)
        tables = record["metadata"]["tables"]
        assert tables == ["proposals"], (
            f"Expected only ['proposals'] in tables, got {tables}"
        )

    def test_non_mandatory_constraint_no_primary_entity_dual_tables(self):
        """Non-mandatory constraints never get dual tables regardless of primary_entity."""
        item = _make_item(
            description="amount should be positive",
            table="groups",
            column="revenue",
            sql_fragment="groups.revenue >= 0",
            confidence=0.7,
            primary_entity="proposals",  # Would be dual only if mandatory
            is_mandatory=False,
        )
        record = _normalize(item)
        tables = record["metadata"]["tables"]
        # Non-mandatory → primary_entity NOT added (only the filter's own table)
        assert "proposals" not in tables, (
            "Non-mandatory constraints should not add primary_entity to metadata.tables"
        )
        assert "groups" in tables


# ===========================================================================
# requires_join fields stored in structureddata
# ===========================================================================

class TestRequiresJoinFieldsInStructureddata:

    def test_requires_join_table_stored_correctly(self):
        """requires_join_table is preserved in structureddata."""
        item = _make_item(
            description="testing_accounts: groups.is_testing_account = 0",
            table="groups",
            column="is_testing_account",
            sql_fragment="groups.is_testing_account = 0",
            confidence=0.95,
            primary_entity="proposals",
            requires_join_table="groups",
            requires_join_condition="proposals.group_fk = groups.group_id",
            bound=False,
            column_id=None,
            is_mandatory=True,
        )
        record = _normalize(item)
        sd = record["structureddata"]
        assert sd["requires_join_table"] == "groups"
        assert sd["requires_join_condition"] == "proposals.group_fk = groups.group_id"
        assert sd["primary_entity"] == "proposals"

    def test_no_join_required_fields_empty(self):
        """Same-table filter has empty requires_join_table and requires_join_condition."""
        item = _make_item(
            description="parent_only: exclude child proposals",
            table="proposals",
            column="parent_id",
            sql_fragment="proposals.parent_id IS NULL",
            confidence=0.95,
            primary_entity="proposals",
            requires_join_table=None,
            requires_join_condition=None,
            is_mandatory=True,
        )
        record = _normalize(item)
        sd = record["structureddata"]
        assert sd["requires_join_table"] == ""
        assert sd["requires_join_condition"] == ""


# ===========================================================================
# Tags structure integrity
# ===========================================================================

class TestTagsStructure:

    def test_constraint_tag_always_present(self):
        """The 'constraint' base tag is always present regardless of mandatory status."""
        for is_mandatory in [True, False]:
            item = _make_item(
                description=(
                    "always_active: active orders"
                    if is_mandatory else "order amount check"
                ),
                sql_fragment="orders.is_active = 1" if is_mandatory else None,
                confidence=0.95 if is_mandatory else 0.7,
                is_mandatory=is_mandatory,
            )
            record = _normalize(item)
            assert "constraint" in record["metadata"]["tags"], (
                f"'constraint' base tag missing for is_mandatory={is_mandatory}"
            )

    def test_mandatory_tags_contain_both_constraint_and_mandatory_filter(self):
        """Mandatory constraints have exactly ['constraint', 'mandatory_filter'] tags."""
        item = _make_item(
            description="parent_id: exclude child records",
            sql_fragment="proposals.parent_id IS NULL",
            confidence=0.95,
            is_mandatory=True,
        )
        record = _normalize(item)
        tags = record["metadata"]["tags"]
        assert "constraint" in tags
        assert "mandatory_filter" in tags

    def test_non_mandatory_has_only_constraint_tag(self):
        """Non-mandatory constraints have only the 'constraint' tag."""
        item = _make_item(
            description="status should be active",
            sql_fragment=None,
            confidence=0.7,
            is_mandatory=False,
        )
        record = _normalize(item)
        tags = record["metadata"]["tags"]
        assert "constraint" in tags
        assert "mandatory_filter" not in tags
        assert len(tags) == 1, f"Expected only ['constraint'], got {tags}"
