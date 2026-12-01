"""
Synthetic Knowledge Base for nlsql.agent_core integration tests.

build_synthetic_kb() creates an in-memory QdrantClient pre-populated with test
records for all 7 KB record types (table, join, metric, constraint,
derived_logic, business_rule, query_pattern) in a simple e-commerce domain:
  tables: orders, customers, products, order_items

Dense vectors:  unit vectors [1/√768] * 768 — every stored record gets cosine
                similarity 1.0 against any non-zero query vector, so all
                filter-matching records are returned (good for correctness
                tests; not for ranking tests).

Sparse vectors: minimal handcrafted BM25-style indices — sufficient for the
                RRF fusion step in KBAdapter without requiring fastembed at
                data-insertion time. Real BM25 is used at query time by
                KBAdapter (with graceful dense-only fallback if unavailable).
"""
from __future__ import annotations

import math
from uuid import uuid4

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    PointStruct,
    SparseIndexParams,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)
from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name

COMPANY_CODE = "TEST_CO"
CONNECTION_ID = 1
KB_COLLECTION = get_kb_collection_name(COMPANY_CODE, CONNECTION_ID)
DENSE_DIM = 768

# All stored records share this unit vector.
# cosine(UNIT_VEC, UNIT_VEC) = 1.0  →  all filter-matched records score equally.
UNIT_VEC: list[float] = [1.0 / math.sqrt(DENSE_DIM)] * DENSE_DIM


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sv(indices: list[int], values: list[float]) -> SparseVector:
    return SparseVector(indices=indices, values=values)


def _record(type_: str, payload: dict, sparse: SparseVector) -> PointStruct:
    payload = dict(payload)  # copy
    payload.update({"type": type_, "status": "accepted", "confidence": 0.9})
    sd = payload.get("structureddata", {})
    if sd:
        payload["is_mandatory"] = bool(sd.get("is_mandatory_filter", False))
    return PointStruct(
        id=str(uuid4()),
        vector={"dense": UNIT_VEC, "sparse": sparse},
        payload=payload,
    )


# ---------------------------------------------------------------------------
# Synthetic record definitions  (e-commerce domain)
# ---------------------------------------------------------------------------

def _make_records(company_code: str, connection_id: int) -> list[PointStruct]:
    base = {"company_code": company_code, "connection_id": connection_id}

    return [
        # ------------------------------------------------------------------ #
        # Agent 1 — Tables (4 records)
        # ------------------------------------------------------------------ #
        _record("table", {
            **base,
            "tables": ["orders"], "columns": [],
            "table": "orders", "table_type": "fact",
            "has_status_column": True, "has_time_columns": True,
            "business_purpose": "Stores all customer orders with status and timestamps",
        }, _sv([1, 5, 10], [0.8, 0.5, 0.3])),

        _record("table", {
            **base,
            "tables": ["customers"], "columns": [],
            "table": "customers", "table_type": "dimension",
            "has_status_column": False, "has_time_columns": False,
            "business_purpose": "Contains customer profiles and contact information",
        }, _sv([2, 6, 11], [0.9, 0.4, 0.3])),

        _record("table", {
            **base,
            "tables": ["products"], "columns": [],
            "table": "products", "table_type": "dimension",
            "has_status_column": False, "has_time_columns": False,
            "business_purpose": "Product catalog with pricing and inventory metadata",
        }, _sv([3, 7, 12], [0.7, 0.5, 0.2])),

        _record("table", {
            **base,
            "tables": ["order_items"], "columns": [],
            "table": "order_items", "table_type": "fact",
            "has_status_column": False, "has_time_columns": False,
            "business_purpose": "Line-item details for each order: quantity and unit price",
        }, _sv([4, 8, 13], [0.8, 0.6, 0.3])),

        # ------------------------------------------------------------------ #
        # Agent 3 — Joins (3 records, agent3D-exact format)
        # ------------------------------------------------------------------ #
        _record("join", {
            **base,
            "tables": ["orders", "customers"],
            "columns": ["customer_id", "customer_id"],
            "tags": ["join", "fk"],
            "structureddata": {
                "left_table": "orders",
                "left_column": "customer_id",
                "right_table": "customers",
                "right_column": "customer_id",
                "jointype": "INNER",
                "joinsql": "orders.customer_id = customers.customer_id",
                "origin": "ddl",
                "edgetype": "FK",
                "nullable": False,
                "annotations": {
                    "confidence_reason": "explicit_foreign_key_constraint",
                    "flagged_for_review": False,
                },
            },
        }, _sv([1, 2, 9], [0.7, 0.7, 0.4])),

        _record("join", {
            **base,
            "tables": ["orders", "order_items"],
            "columns": ["order_id", "order_id"],
            "tags": ["join", "fk"],
            "structureddata": {
                "left_table": "orders",
                "left_column": "order_id",
                "right_table": "order_items",
                "right_column": "order_id",
                "jointype": "INNER",
                "joinsql": "orders.order_id = order_items.order_id",
                "origin": "ddl",
                "edgetype": "FK",
                "nullable": False,
                "annotations": {
                    "confidence_reason": "explicit_foreign_key_constraint",
                    "flagged_for_review": False,
                },
            },
        }, _sv([1, 4, 14], [0.8, 0.6, 0.3])),

        _record("join", {
            **base,
            "tables": ["order_items", "products"],
            "columns": ["product_id", "product_id"],
            "tags": ["join", "inferred"],
            "structureddata": {
                "left_table": "order_items",
                "left_column": "product_id",
                "right_table": "products",
                "right_column": "product_id",
                "jointype": "INNER",
                "joinsql": "order_items.product_id = products.product_id",
                "origin": "heuristic",
                "edgetype": "INFERRED",
                "nullable": True,
                "annotations": {
                    "confidence_reason": "suffix_match: 'product_id' ends with '_id' → 'products.id'",
                    "flagged_for_review": True,
                },
            },
        }, _sv([3, 4, 15], [0.7, 0.7, 0.4])),

        # ------------------------------------------------------------------ #
        # Agent 5 — Metrics (2 records)
        # ------------------------------------------------------------------ #
        _record("metric", {
            **base,
            "tables": ["orders"], "columns": ["order_amount"],
            "table": "orders", "column": "order_amount",
            "metric_name": "total_revenue",
            "aggregation": "sum",
            "bound": "numeric",
            "business_impact": "Total revenue from all customer orders",
        }, _sv([1, 5, 16], [0.8, 0.5, 0.3])),

        _record("metric", {
            **base,
            "tables": ["orders"], "columns": ["order_id"],
            "table": "orders", "column": "order_id",
            "metric_name": "order_count",
            "aggregation": "count_distinct",
            "bound": "numeric",
            "business_impact": "Total number of unique orders placed",
        }, _sv([1, 10, 17], [0.7, 0.6, 0.4])),

        # ------------------------------------------------------------------ #
        # Agent 4 — Constraints (2 records, exact agent4 structureddata format)
        # Payload mirrors what kb_record_to_qdrant_payload() produces from
        # agent4 output: structureddata always present, sql_fragment is the
        # condition text, and "bound" inside structureddata is a boolean flag.
        # ------------------------------------------------------------------ #
        _record("constraint", {
            **base,
            "tables": ["orders"], "columns": ["order_amount"],
            "tags": ["constraint"],
            "structureddata": {
                "table": "orders",
                "column": "order_amount",
                "column_id": "orders.order_amount",
                "operator": ">=",
                "values": [],
                "sql_fragment": "orders.order_amount >= 0",
                "description": "Order amounts must be non-negative",
                "bound": True,   # boolean schema-bind flag — NOT the condition text
                "is_mandatory_filter": False,
                "primary_entity": "orders",
                "requires_join_table": "",
                "requires_join_condition": "",
            },
        }, _sv([1, 5, 18], [0.7, 0.5, 0.3])),

        _record("constraint", {
            **base,
            "tables": ["orders"], "columns": ["status"],
            "tags": ["constraint"],
            "structureddata": {
                "table": "orders",
                "column": "status",
                "column_id": "orders.status",
                "operator": "IN",
                "values": ["pending", "confirmed", "shipped", "delivered", "cancelled"],
                "sql_fragment": None,  # no sql_fragment → adapter must use values list
                "description": "Order status must be one of the valid lifecycle states",
                "bound": True,
                "is_mandatory_filter": False,
                "primary_entity": "orders",
                "requires_join_table": "",
                "requires_join_condition": "",
            },
        }, _sv([1, 19, 20], [0.6, 0.5, 0.4])),

        # ------------------------------------------------------------------ #
        # Agent 4 — Mandatory Filter: same-table, tagged (new KB format)
        # tests: Pass 1 scroll finds this record for get_mandatory_filters(["orders"])
        # ------------------------------------------------------------------ #
        _record("constraint", {
            **base,
            "tables": ["orders"],
            "columns": ["deleted_at"],
            "table": "orders",
            "tags": ["constraint", "mandatory_filter"],
            "structureddata": {
                "sql_fragment": "orders.deleted_at IS NULL",
                "description": "Mandatory filter exclude_deleted_orders: Only include non-deleted order records",
                "primary_entity": "orders",
                "table": "orders",
                "column": "deleted_at",
                "operator": "IS NULL",
                "values": [],
                "is_mandatory_filter": True,
                "requires_join_table": "",
                "requires_join_condition": "",
            },
        }, _sv([1, 30, 31], [0.8, 0.5, 0.3])),

        # ------------------------------------------------------------------ #
        # Agent 4 — Mandatory Filter: cross-table, tagged (new KB format)
        # SQL is on "test_accounts" but guards "orders" entity.
        # Both tables in metadata.tables so MatchAny(any=["orders"]) finds it.
        # tests: Pass 1 cross-table discovery, requires_join fields
        # ------------------------------------------------------------------ #
        _record("constraint", {
            **base,
            "tables": ["test_accounts", "orders"],   # BOTH tables — cross-table discovery
            "columns": ["is_testing"],
            "table": "test_accounts",
            "tags": ["constraint", "mandatory_filter"],
            "structureddata": {
                "sql_fragment": "test_accounts.is_testing = 0",
                "description": "Mandatory filter exclude_testing_accounts: Exclude testing accounts from order reporting",
                "primary_entity": "orders",
                "table": "test_accounts",
                "column": "is_testing",
                "operator": "=",
                "values": [0],
                "is_mandatory_filter": True,
                "requires_join_table": "test_accounts",
                "requires_join_condition": "orders.account_id = test_accounts.account_id",
            },
        }, _sv([2, 30, 32], [0.7, 0.6, 0.3])),

        # ------------------------------------------------------------------ #
        # Agent 4 — Mandatory Filter: legacy backward-compat (no tags)
        # Has description starting with "Mandatory filter" → found via Pass 2
        # (semantic search + description-pattern Python filter).
        # tests: backward-compat path for KB built before agent4 tagging was added
        # ------------------------------------------------------------------ #
        _record("constraint", {
            **base,
            "tables": ["orders"],
            "columns": ["is_active"],
            "table": "orders",
            # Deliberately NO "tags" field — simulates pre-tag KB data
            "structureddata": {
                "sql_fragment": "orders.is_active = 1",
                "description": "Mandatory filter legacy_active_orders: Only include active order records",
                "primary_entity": "orders",
                "table": "orders",
                "column": "is_active",
                "operator": "=",
                "values": [1],
                "is_mandatory_filter": True,
                "requires_join_table": "",
                "requires_join_condition": "",
            },
        }, _sv([1, 33, 34], [0.8, 0.4, 0.3])),

        # ------------------------------------------------------------------ #
        # Agent 6 — Derived Logic (1 legacy record using flat "bound" field)
        # tests: backward-compat — old KB data where sql expression is in "bound"
        # ------------------------------------------------------------------ #
        _record("derived_logic", {
            **base,
            "tables": ["orders"], "columns": ["order_amount", "discount"],
            "table": "orders",
            "output_column": "net_amount",
            "bound": (
                "CASE WHEN discount > 0 "
                "THEN order_amount * (1 - discount) "
                "ELSE order_amount END"
            ),
            "affected_columns": ["order_amount", "discount"],
            "logic_type": "calculation",
            "business_context": "Net order amount after applying discount percentage",
        }, _sv([1, 5, 21], [0.8, 0.5, 0.2])),

        # ------------------------------------------------------------------ #
        # Agent 6 — Derived Logic (agent6 format: sql_case_when in structureddata)
        # tests: the field-name fix — bound comes from structureddata.sql_case_when
        # Note: NO flat "bound" key here — adapter must use structureddata.sql_case_when
        # ------------------------------------------------------------------ #
        _record("derived_logic", {
            **base,
            "tables": ["orders"], "columns": ["order_amount", "tax_rate"],
            "table": "orders",
            # Intentionally no flat "bound" key — must read from structureddata
            "structureddata": {
                "output_column": "tax_inclusive_amount",
                "sql_case_when": (
                    "CASE WHEN tax_rate > 0 "
                    "THEN order_amount * (1 + tax_rate) "
                    "ELSE order_amount END"
                ),
                "table": "orders",
                "affected_columns": ["order_amount", "tax_rate"],
            },
            "affected_columns": ["order_amount", "tax_rate"],
            "logic_type": "calculation",
            "business_context": "Tax-inclusive order amount when tax rate is applicable",
        }, _sv([1, 5, 28], [0.8, 0.5, 0.2])),

        # ------------------------------------------------------------------ #
        # Agent 6 — Derived Logic (null output_column — rule-style logic)
        # tests: records with null output_column are now returned (only bound required)
        # ------------------------------------------------------------------ #
        _record("derived_logic", {
            **base,
            "tables": ["orders"], "columns": ["status", "created_at"],
            "table": "orders",
            # No flat "bound" or "output_column" — both in structureddata
            "structureddata": {
                "output_column": None,   # rule-style: no named output column
                "sql_case_when": (
                    "CASE WHEN status = 'pending' "
                    "AND created_at < DATE_SUB(NOW(), INTERVAL 7 DAY) "
                    "THEN 'overdue' ELSE status END"
                ),
                "table": "orders",
                "affected_columns": ["status", "created_at"],
            },
            "affected_columns": ["status", "created_at"],
            "logic_type": "rule",
            "business_context": "Mark pending orders as overdue when older than 7 days",
        }, _sv([1, 19, 29], [0.7, 0.5, 0.2])),

        # ------------------------------------------------------------------ #
        # Agent 2 — Columns (8 records, type="column")
        # Payloads mirror exactly what kb_record_to_qdrant_payload() produces
        # from agent2c output (structureddata passed through unchanged).
        # ------------------------------------------------------------------ #

        # PK column — is_primary=True, nullhandling=STRICT, aggregation=COUNT
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["order_id"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "order_id", "datatype": "INT",
                "role": "identifier",
                "is_primary": True, "is_foreign": False,
                "aggregation": "COUNT", "nullable": False,
                "nullhandling": "STRICT",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 41], [0.9, 0.5])),

        # FK column — is_foreign=True, nullhandling=IGNORE, aggregation=COUNT
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["customer_id"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "customer_id", "datatype": "INT",
                "role": "identifier",
                "is_primary": False, "is_foreign": True,
                "aggregation": "COUNT", "nullable": True,
                "nullhandling": "IGNORE",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 42], [0.9, 0.5])),

        # Metric column — role=metric, aggregation=SUM, nullhandling=COALESCE
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["order_amount"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "order_amount", "datatype": "DECIMAL(10,2)",
                "role": "metric",
                "is_primary": False, "is_foreign": False,
                "aggregation": "SUM", "nullable": True,
                "nullhandling": "COALESCE",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 43], [0.9, 0.5])),

        # Temporal column — role=temporal, nullhandling=STRICT, DATE type
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["order_date"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "order_date", "datatype": "DATE",
                "role": "temporal",
                "is_primary": False, "is_foreign": False,
                "aggregation": "NONE", "nullable": False,
                "nullhandling": "STRICT",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 44], [0.9, 0.5])),

        # Regular column — role=regular, no hints, no PK/FK
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["status"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "status", "datatype": "VARCHAR(50)",
                "role": "regular",
                "is_primary": False, "is_foreign": False,
                "aggregation": "NONE", "nullable": True,
                "nullhandling": "IGNORE",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 45], [0.9, 0.5])),

        # BLOB column — formatter must suppress this column entirely
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["notes"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "notes", "datatype": "BLOB",
                "role": "regular",
                "is_primary": False, "is_foreign": False,
                "aggregation": "NONE", "nullable": True,
                "nullhandling": "IGNORE",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 46], [0.9, 0.5])),

        # customers table PK — for table-scoping isolation tests
        _record("column", {
            **base,
            "tables": ["customers"], "columns": ["customer_id"],
            "tags": ["column"],
            "structureddata": {
                "table": "customers", "column": "customer_id", "datatype": "INT",
                "role": "identifier",
                "is_primary": True, "is_foreign": False,
                "aggregation": "COUNT", "nullable": False,
                "nullhandling": "STRICT",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([47, 48], [0.9, 0.5])),

        # Legacy column — no is_primary/is_foreign in structureddata.
        # Simulates KB data ingested before the agent2c fix; adapter must
        # return False safely without crashing.
        _record("column", {
            **base,
            "tables": ["orders"], "columns": ["discount"],
            "tags": ["column"],
            "structureddata": {
                "table": "orders", "column": "discount", "datatype": "DECIMAL(5,4)",
                "role": "metric",
                # Deliberately omit is_primary and is_foreign
                "aggregation": "SUM", "nullable": True,
                "nullhandling": "COALESCE",
                "annotations": {"semanticlabel": None, "currencylike": False},
            },
        }, _sv([40, 49], [0.9, 0.5])),

        # ------------------------------------------------------------------ #
        # Agent 7 — Business Rules (2 records, type="business_rule")
        # Fields match KBBusinessRuleResult / get_business_rules adapter exactly:
        #   description (required — validity filter), rule_id, rule_type,
        #   affected_tables, affected_columns, has_schema_binding, sql_hint.
        # ------------------------------------------------------------------ #
        _record("business_rule", {
            **base,
            "tables": ["orders"], "columns": ["status"],
            "rule_id": "exclude_cancelled_orders",
            "rule_type": "restriction",
            "description": "Exclude cancelled orders unless the user explicitly requests them",
            "sql_hint": "status != 'cancelled'",
            "affected_tables": ["orders"],
            "affected_columns": ["orders.status"],
            "unknown_tables": [],
            "unknown_columns": [],
            "has_schema_binding": True,
        }, _sv([1, 22, 23], [0.7, 0.5, 0.3])),

        _record("business_rule", {
            **base,
            "tables": [], "columns": [],
            "rule_id": "exclude_tax_from_revenue",
            "rule_type": "calculation",
            "description": "All revenue figures must exclude tax unless stated otherwise",
            "sql_hint": "",
            "affected_tables": [],
            "affected_columns": [],
            "unknown_tables": [],
            "unknown_columns": [],
            "has_schema_binding": False,
        }, _sv([24, 25, 26], [0.8, 0.6, 0.4])),

        # ------------------------------------------------------------------ #
        # Agent 8 — Role Mappings (3 records, exact agent8 structureddata format)
        # Records mirror what kb_record_to_qdrant_payload() produces from agent8:
        #   structureddata = {role_name, description, table, column, column_id,
        #                     match_type, bound (bool)}
        # ------------------------------------------------------------------ #

        # Exact match — bound=True, column validated against schema
        _record("role_mapping", {
            **base,
            "tables": ["orders"], "columns": ["manager_id"],
            "tags": ["role_mapping"],
            "structureddata": {
                "role_name": "manager",
                "description": "Sales manager responsible for approving orders and managing quotas",
                "table": "orders",
                "column": "manager_id",
                "column_id": "orders.manager_id",
                "match_type": "exact",
                "bound": True,
            },
        }, _sv([60, 61, 62], [0.9, 0.6, 0.3])),

        # Partial match — bound=True, column in schema but not an exact keyword match
        _record("role_mapping", {
            **base,
            "tables": ["orders"], "columns": ["owner_fk"],
            "tags": ["role_mapping"],
            "structureddata": {
                "role_name": "owner",
                "description": "Account owner who originated and maintains the order",
                "table": "orders",
                "column": "owner_fk",
                "column_id": "orders.owner_fk",
                "match_type": "partial",
                "bound": True,
            },
        }, _sv([60, 63, 64], [0.8, 0.5, 0.3])),

        # Semantic/unbound — bound=False; adapter must exclude this from results
        _record("role_mapping", {
            **base,
            "tables": [], "columns": [],
            "tags": ["role_mapping"],
            "structureddata": {
                "role_name": "approver",
                "description": "Person who approves the order for processing",
                "table": "",
                "column": "",
                "column_id": None,
                "match_type": "semantic",
                "bound": False,
            },
        }, _sv([60, 65, 66], [0.7, 0.4, 0.3])),

        # ------------------------------------------------------------------ #
        # Agent 11 — Query Patterns (1 record)
        # ------------------------------------------------------------------ #
        _record("query_pattern", {
            **base,
            "tables": ["customers", "orders"],
            "columns": ["customer_id", "customer_name", "order_id", "order_amount"],
            "pattern_name": "customer_order_summary",
            "pattern_type": "aggregation",
            "sql_template": (
                "SELECT c.customer_id, c.customer_name, "
                "COUNT(o.order_id) AS order_count, "
                "SUM(o.order_amount) AS total_spent "
                "FROM customers c "
                "LEFT JOIN orders o ON c.customer_id = o.customer_id "
                "GROUP BY c.customer_id, c.customer_name"
            ),
            "pattern_description": "Summarises total order activity per customer",
            "sql_valid": True,
        }, _sv([2, 1, 27], [0.9, 0.7, 0.4])),
    ]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_synthetic_kb(
    company_code: str = COMPANY_CODE,
    connection_id: int = CONNECTION_ID,
) -> QdrantClient:
    """Return an in-memory QdrantClient pre-populated with synthetic KB records.

    Records cover all 8 KB types across an e-commerce domain (orders, customers,
    products, order_items).  Additional records exercise the new changes:

    - 2 extra derived_logic records using structureddata.sql_case_when (agent6 format)
      so tests can verify the field-name fix in get_derived_logic().
    - 3 constraint records that are mandatory filters:
        * 1 same-table tagged filter (Pass 1 scroll)
        * 1 cross-table tagged filter — SQL on test_accounts, guards orders entity
          (Pass 1 cross-table discovery via dual metadata.tables)
        * 1 legacy untagged filter — found only by Pass 2 description-pattern fallback

    Collection uses named vectors:
    - "dense":  768-dim cosine  (mirrors kb_adapter.py prefetch key)
    - "sparse": sparse BM25-style  (mirrors kb_adapter.py prefetch key)

    All records have company_code=company_code, status="accepted", confidence=0.9.
    """
    client = QdrantClient(":memory:")
    collection_name = get_kb_collection_name(company_code, connection_id)
    client.create_collection(
        collection_name=collection_name,
        vectors_config={
            "dense": VectorParams(size=DENSE_DIM, distance=Distance.COSINE),
        },
        sparse_vectors_config={
            "sparse": SparseVectorParams(index=SparseIndexParams()),
        },
    )
    records = _make_records(company_code, connection_id)
    client.upsert(collection_name=collection_name, points=records)
    return client
