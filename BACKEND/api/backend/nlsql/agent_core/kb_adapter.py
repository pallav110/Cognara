"""
KBAdapter — typed KB retrieval layer for nlsql.agent_core.

KBAdapterProtocol defines the interface.
KBAdapter implements it against knowledge_base_{company_code} using:
  - Hybrid search (dense Gemini + sparse BM25 + RRF fusion) for all retrieval

All methods:
  - Are async (Qdrant client is sync → asyncio.to_thread)
  - Wrap the entire body in try/except → log warning + return [] on any failure
  - Filter by confidence >= 0.7 and status = "accepted"
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol, runtime_checkable

from qdrant_client import QdrantClient
from qdrant_client.models import (
    FieldCondition,
    Filter,
    FusionQuery,
    MatchAny,
    MatchValue,
    Prefetch,
    Range,
    SparseVector,
    Fusion,
)

from nlsql.agent_core.kb_types import (
    KBBusinessRuleResult,
    KBColumnResult,
    KBConstraintResult,
    KBDerivedLogicResult,
    KBFeedbackInstructionResult,
    KBFeedbackSQLExampleResult,
    KBJoinResult,
    KBKpiResult,
    KBMandatoryFilterResult,
    KBMetricResult,
    KBRoleMappingResult,
    KBTableResult,
    KBUserFlowResult,
    KBValueResult,
)
from services.vector_db import get_gemini_embeddings
from knowledge_base.storage.qdrant_kb_store import (
    get_qdrant_client,
    get_kb_collection_name,
    get_kb_values_collection_name,
    _require_connection_id,
    connection_id_match_filter,
)
from services.vector_db import (
    _feedback_instruction_col,
    _feedback_sql_example_col,
)
from services.llm_provider import get_llm_lite

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared column payload → KBColumnResult mapper
# ---------------------------------------------------------------------------

def _map_column_result(payload: dict, score: float | None = None) -> KBColumnResult:
    """Build a KBColumnResult from a Qdrant column payload.

    Surfaces the Phase 2 statistical fingerprint (stored under
    structureddata["fingerprint"] by services/fingerprinter.py) and the resolved
    column description onto the typed result for rich-DDL formatting.
    """
    sd = payload.get("structureddata", {}) or {}
    annotations = sd.get("annotations") or {}
    fp = sd.get("fingerprint") or {}
    if not isinstance(fp, dict):
        fp = {}
    nr = fp.get("numeric_range")
    result = KBColumnResult(
        table=sd.get("table", payload.get("table", "")),
        column=sd.get("column", payload.get("column", "")),
        datatype=sd.get("datatype", payload.get("datatype", "")),
        role=sd.get("role", "regular"),
        aggregation=sd.get("aggregation", payload.get("aggregation", "NONE")),
        null_handling=sd.get("nullhandling", sd.get("null_handling", "IGNORE")),
        is_primary=bool(sd.get("is_primary", False)),
        is_foreign=bool(sd.get("is_foreign", False)),
        # agent2 stores DDL nullable flag as "nullable" (True = column allows NULLs)
        nullable=bool(sd.get("nullable", True)),
        confidence=float(payload.get("confidence", 0.9)),
        semantic_label=annotations.get("semanticlabel") or "",
        currency_like=bool(annotations.get("currencylike", False)),
        description=sd.get("business_purpose")
        or annotations.get("businesspurpose")
        or "",
        fingerprint=fp,
        distinct_count=fp.get("distinct_count"),
        numeric_range=[nr[0], nr[1]] if isinstance(nr, (list, tuple)) and len(nr) == 2 else None,
        numeric_avg=fp.get("numeric_avg"),
        avg_length=fp.get("avg_length"),
        percent_email=fp.get("percent_email"),
        percent_url=fp.get("percent_url"),
        sample_values=fp.get("sample_values"),
    )
    if score is not None:
        result["score"] = score
    return result


# ---------------------------------------------------------------------------
# Query-Aware Retrieval: Transform user query for each record type
# ---------------------------------------------------------------------------

_TRANSFORM_QUERY_PROMPT = """\
You are a semantic search query specialist who transforms user questions into natural business prose that matches how concepts are described in a knowledge base.

Your task is to rewrite the user question into natural prose descriptions for each database record type. These descriptions will be used to search embeddings stored in a vector database. The descriptions must sound like authentic business documentation so they match the vocabulary and phrasing actually used in KB records.

For each record type below generate a natural prose passage that describes what someone would be looking for. The prose should contain rich business vocabulary relevant to the user's intent and the record type's domain. Write like you are describing real business concepts from actual documentation not like you are following a template.

For table records write prose that describes a business table in a database. Mention the types of entities the table stores what business domain it belongs to what questions it could answer. Example prose: the product catalog table maintains comprehensive information about all available products including SKU manufacturer details pricing tiers and product category classifications. This transactional table supports inventory management and sales operations across the enterprise.

For column records write prose that explains a specific data field. Describe what the column represents its business meaning what analysis it enables. Example prose: the revenue amount column in the sales transactions table captures the total monetary value of each completed sale transaction in the primary currency. This field enables financial analysis revenue forecasting and performance dashboards across business units.

For metric records write prose describing a calculated business metric. Explain what aggregation or formula it uses what it measures what insights it provides. Example prose: monthly recurring revenue metric calculated as sum of all active subscription values grouped by month. This metric tracks subscription business health and predictability across customer segments.

For constraint records write prose explaining business rules and data restrictions. Describe what values are allowed what conditions must be met why the constraint exists. Example prose: order status must be one of pending processing completed shipped or cancelled. This constraint enforces valid order lifecycle states throughout the fulfillment process.

For derived logic records write prose explaining business calculation logic. Describe what the logic computes how it transforms data why it exists. Example prose: annual revenue derived by summing all monthly sales and applying regional adjustment factors based on market conditions. This calculated field represents normalized revenue for period over period comparison.

For business rule records write prose describing important business policies. Explain what the rule enforces when it applies what outcomes it produces. Example prose: customers in high risk categories must have manager approval before order processing begins. This rule prevents potential fraud exposure and ensures compliance with risk management policies.

For role mapping records write prose explaining how business roles map to data access. Describe what roles exist how they relate to data columns what access they have. Example prose: regional sales managers are identified by the manager role code stored in the employee department hierarchy and can only view sales data for their assigned region via the region assignment column.

For flow records write prose describing business processes. Explain the stages involved terminal states and key transitions. Example prose: the contract negotiation process flows through initial draft stage client review revision cycles approval stage and final execution. Valid terminal states are executed rejected or expired.

For KPI records write prose explaining key performance indicators. Describe how they are calculated what they measure business impact. Example prose: customer acquisition cost computed as total marketing spend divided by new customers acquired in the period. This KPI indicates marketing efficiency and guides budget allocation decisions.

For join records write prose explaining how tables relate and combine. Describe the join condition why the relationship exists what data it enables. Example prose: customers join to orders on customer id matching the customer identifier in both tables. This relationship enables full customer profiles with order history and transaction analysis.

User question: "{user_query}"

Now return only valid JSON with exactly these keys. For each key provide only the natural prose description without any template markers or example labels:

{{
  "table": "natural business prose describing what table information is relevant",
  "column": "natural business prose describing what column or data field is relevant",
  "metric": "natural business prose describing what metric or calculation is relevant",
  "constraint": "natural business prose describing what business rules or data restrictions are relevant",
  "derived_logic": "natural business prose describing what calculated logic or transformation is relevant",
  "business_rule": "natural business prose describing what business policies or procedures are relevant",
  "role_mapping": "natural business prose describing what role assignments or access patterns are relevant",
  "flow": "natural business prose describing what business process or workflow is relevant",
  "kpi": "natural business prose describing what performance indicator or metric is relevant",
  "join": "natural business prose describing what data relationships or table combinations are relevant"
}}
"""


async def transform_query_for_retrieval(
    user_query: str,
    record_types: list[str] | None = None,
) -> dict[str, str]:
    """Transform a user query into type-specific retrieval phrases.

    Uses lite LLM (gpt-5.6-luna) to generate targeted search phrases for each
    KB record type, aligning search vectors with stored document vectors.

    Args:
        user_query: The raw natural language user query
        record_types: Optional list of record types to transform for.
                     Defaults to all types if not provided.

    Returns:
        Dict mapping record_type -> transformed retrieval phrase.
        Falls back to user_query for any missing/empty transformations.
    """
    if not user_query or not user_query.strip():
        return {}

    # Default to all supported record types
    if record_types is None:
        record_types = [
            "table", "column", "metric", "constraint",
            "derived_logic", "business_rule", "role_mapping",
            "flow", "kpi", "join"
        ]

    # Normalize to lowercase set for filtering
    target_types = {rt.lower() for rt in record_types}

    try:
        llm = get_llm_lite()
        prompt = _TRANSFORM_QUERY_PROMPT.format(user_query=user_query.strip())

        response = await llm.ainvoke([
            {"role": "system", "content": "You are a semantic search query specialist. Return only valid JSON."},
            {"role": "user", "content": prompt},
        ])

        content = response.content if hasattr(response, 'content') else str(response)

        # Parse JSON response with fallback handling
        import json
        try:
            transformed = json.loads(content.strip())
        except json.JSONDecodeError:
            # Try extracting JSON from markdown code blocks
            import re
            json_match = re.search(r'```(?:json)?\s*([\s\S]*?)```', content)
            if json_match:
                try:
                    transformed = json.loads(json_match.group(1).strip())
                except json.JSONDecodeError:
                    logger.warning(f"[transform_query] Failed to parse JSON from markdown: {content[:200]}")
                    return {rt: user_query for rt in record_types}
            else:
                logger.warning(f"[transform_query] Failed to parse JSON response: {content[:200]}")
                return {rt: user_query for rt in record_types}

        # Filter to requested types and ensure non-empty values
        result = {}
        for rt in record_types:
            rt_lower = rt.lower()
            value = transformed.get(rt_lower, "").strip()
            if not value:
                # Try alternate key formats
                value = transformed.get(rt, "").strip()
            result[rt] = value if value else user_query

        logger.debug(f"[transform_query] Transformed query for {len(result)} record types")
        return result

    except Exception as e:
        logger.warning(f"[transform_query] Failed to transform query: {e}")
        # Fallback: return original query for all types
        return {rt: user_query for rt in record_types}

def _kb_col(company_code: str, connection_id: Any) -> str:
    """Connection-scoped KB collection name."""
    if not company_code:
        raise ValueError(f"company_code is required for KB retrieval; got {company_code!r}")
    return get_kb_collection_name(company_code, connection_id)


def _kb_values_col(company_code: str, connection_id: Any) -> str:
    """Connection-scoped kb_values collection name."""
    if not company_code:
        raise ValueError(f"company_code is required for KB value retrieval; got {company_code!r}")
    return get_kb_values_collection_name(company_code, connection_id)


def get_kb_collection_names(company_code: str, connection_id: Any) -> dict[str, str]:
    """All Qdrant collections used by NL-SQL retrieval for one connection."""
    if not company_code:
        return {}
    try:
        _require_connection_id(connection_id)
    except Exception:
        return {}
    return {
        "kb_schema": _kb_col(company_code, connection_id),
        "kb_values": _kb_values_col(company_code, connection_id),
        "feedback_instruction": _fi_col(company_code, connection_id),
        "feedback_sql_example": _fse_col(company_code, connection_id),
        "feedback_rules": "feedback_rules",
    }


def _log_kb_read(operation: str, collection: str) -> None:
    logger.info("[kb] %s → collection=%s", operation, collection)


def _fi_col(company_code: str, connection_id: Any) -> str:
    return _feedback_instruction_col(company_code, connection_id)


def _fse_col(company_code: str, connection_id: Any) -> str:
    return _feedback_sql_example_col(company_code, connection_id)


def _scoped_kb_must(company_code: str, connection_id: Any, *extra: FieldCondition) -> list:
    """Base Qdrant must-filters for schema KB reads (company + connection scoped)."""
    if not company_code:
        raise ValueError(f"company_code is required for KB retrieval; got {company_code!r}")
    must = [
        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        connection_id_match_filter(connection_id),
    ]
    must.extend(extra)
    return must


# ---------------------------------------------------------------------------
# BM25 singleton — lazy-initialized on first call
# ---------------------------------------------------------------------------
_bm25_model = None


def _get_bm25_model():
    global _bm25_model
    if _bm25_model is None:
        from fastembed import SparseTextEmbedding
        _bm25_model = SparseTextEmbedding(model_name="Qdrant/bm25")
    return _bm25_model


# ---------------------------------------------------------------------------
# Private search helpers (synchronous — called inside asyncio.to_thread)
# ---------------------------------------------------------------------------

def _get_sparse_vector(text: str) -> tuple[list[int], list[float]]:
    """Generate BM25 sparse vector. Returns (indices, values)."""
    model = _get_bm25_model()
    result = list(model.embed([text]))[0]
    # fastembed SparseEmbedding has .indices and .values attributes
    return list(result.indices), list(result.values)


def _hybrid_search(
    client: QdrantClient,
    collection: str,
    dense_vector: list[float],
    sparse_indices: list[int],
    sparse_values: list[float],
    qdrant_filter: Filter,
    top_k: int,
    operation: str = "hybrid_search",
) -> list:
    """Dense + sparse prefetch with RRF fusion. One retry for transient disconnects."""
    import time as _time
    logger.info("[kb] %s → collection=%s top_k=%d", operation, collection, top_k)
    last_exc = None
    for attempt in range(2):
        try:
            results = client.query_points(
                collection_name=collection,
                prefetch=[
                    Prefetch(
                        query=dense_vector,
                        using="dense",
                        limit=top_k * 2,
                        filter=qdrant_filter,
                    ),
                    Prefetch(
                        query=SparseVector(
                            indices=sparse_indices,
                            values=sparse_values,
                        ),
                        using="sparse",
                        limit=top_k * 2,
                        filter=qdrant_filter,
                    ),
                ],
                query=FusionQuery(fusion=Fusion.RRF),
                limit=top_k,
                with_payload=True,
            )
            return results.points
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                _time.sleep(0.3)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Hybrid search failed without an exception being caught")



# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------

@runtime_checkable
class KBAdapterProtocol(Protocol):
    async def get_tables(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBTableResult]: ...

    async def get_table_business_purposes(
        self, company_code: str, connection_id: Any,
    ) -> dict[str, str]: ...

    async def get_joins(
        self, tables: list[str], company_code: str, connection_id: Any,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBJoinResult]: ...

    async def get_metrics(
        self, query: str, company_code: str, connection_id: Any, tables: list[str], top_k: int = 15,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBMetricResult]: ...

    async def get_constraints(
        self, query: str, tables: list[str], company_code: str, connection_id: Any, top_k: int = 20,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBConstraintResult]: ...

    async def get_derived_logic(
        self, query: str, tables: list[str], company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBDerivedLogicResult]: ...

    async def get_business_rules(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBBusinessRuleResult]: ...

    async def get_columns(
        self, tables: list[str], company_code: str, connection_id: Any,
    ) -> list[KBColumnResult]: ...

    async def get_columns_by_query(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None,
        tables: list[str] | None = None,
    ) -> list[KBColumnResult]: ...

    async def get_columns_by_exact_name(
        self, column_names: list[str], company_code: str, connection_id: Any,
    ) -> list[KBColumnResult]: ...

    async def get_similar_values(
        self, table: str, column: str, value_hint: str, company_code: str,
        connection_id: Any, top_k: int = 5,
    ) -> list[KBValueResult]: ...

    async def get_similar_values_batch(
        self, items: list[dict], company_code: str,
        connection_id: Any, top_k: int = 5,
    ) -> list[list[KBValueResult]]: ...

    async def get_mandatory_filters(
        self, tables: list[str], company_code: str, connection_id: Any, *, allow_global: bool = False
    ) -> list[KBMandatoryFilterResult]: ...

    async def get_role_mappings(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBRoleMappingResult]: ...

    async def get_feedback_rules(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
        top_k: int = 5,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[dict]: ...

    async def get_feedback_instructions(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
        top_k: int = 5,
    ) -> list[KBFeedbackInstructionResult]: ...

    async def get_feedback_sql_examples(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
        top_k: int = 5,
    ) -> list[KBFeedbackSQLExampleResult]: ...

    async def get_all_feedback_context(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
    ) -> dict: ...

    async def get_flows(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 5,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBUserFlowResult]: ...

    async def get_kpis(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBKpiResult]: ...


# ---------------------------------------------------------------------------
# Implementation
# ---------------------------------------------------------------------------

class KBAdapter:
    """
    Reads from knowledge_base_{company_code}_{connection_id} (connection-scoped collection from KB pipeline).
    All methods use hybrid search (dense Gemini + BM25 + RRF) for semantic relevance ranking.
    Table-scoped methods (metrics, constraints, derived_logic) additionally pre-filter by the
    grounded table names so only records for those tables are candidates.

    Every method requires a non-blank connection_id — missing scope raises ValueError (fail closed).
    """

    def __init__(self, connection_id: int | str | None = None):
        self.connection_id = int(connection_id) if connection_id not in (None, "") else None
        self.embedding_unavailable = False

    def _note_embedding_failure(self, exc: Exception) -> None:
        err = str(exc)
        lowered = err.lower()
        if (
            "429" in err
            or "resource_exhausted" in lowered
            or "prepayment credits" in lowered
        ):
            self.embedding_unavailable = True

    def _embed(self, texts: list[str], *, task_type: str = "RETRIEVAL_QUERY") -> list:
        try:
            return get_gemini_embeddings(texts, task_type=task_type)
        except Exception as exc:
            self._note_embedding_failure(exc)
            raise

    def _scope_conditions(self, company_code: str) -> list[FieldCondition]:
        conditions = [
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
        ]
        if self.connection_id is not None:
            conditions.append(
                FieldCondition(key="connection_id", match=MatchValue(value=self.connection_id))
            )
        return conditions

    # -----------------------------------------------------------------------
    # get_tables — hybrid search
    # -----------------------------------------------------------------------

    async def get_tables(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBTableResult]:
        _require_connection_id(connection_id)
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="table")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                ]
            )

            # Use transformed query for table record type if available
            search_query = (transformed_queries or {}).get("table", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                # RETRIEVAL_QUERY for search queries — Gemini uses asymmetric task types;
                # stored documents use RETRIEVAL_DOCUMENT (done at ingestion time).
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_tables",
                    )
                except Exception as e:
                    logger.warning(f"[KBAdapter.get_tables] Hybrid search failed, falling back to dense-only: {e}")
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=top_k,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_tables] query={search_query!r:.60} company={company_code} "
                f"raw_points={len(points)}"
            )
            results: list[KBTableResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {})
                results.append(KBTableResult(
                    # agent1c stores the name under "tablename" (no underscore); raw DDL records use "table_name"
                    table=sd.get("table_name", sd.get("tablename", sd.get("table", payload.get("table", "")))),
                    # agent1c stores as "tabletype" (no underscore)
                    table_type=sd.get("tabletype", sd.get("table_type", payload.get("table_type", "unknown"))),
                    business_purpose=sd.get(
                        "business_purpose",
                        (sd.get("annotations") or {}).get(
                            "businesspurpose", payload.get("business_purpose", "")
                        ),
                    ),
                    confidence=float(payload.get("confidence", 0.7)),
                    primary_key=sd.get("primarykey", sd.get("primary_key", [])),
                    pk_source=sd.get("pk_source", "ddl"),
                    foreign_keys=sd.get("foreignkeys", sd.get("foreign_keys", [])),
                    has_status_column=bool(sd.get("hasstatuscolumn", sd.get("has_status_column", False))),
                    has_time_columns=bool(sd.get("hastimecolumns", sd.get("has_time_columns", False))),
                    row_grain=sd.get("row_grain", {}),
                    entity_type=sd.get("entitytype", sd.get("entity_type", "")),
                    is_cruft=bool(sd.get("iscruft", sd.get("is_cruft", False))),
                    score=p.score,
                ))
            valid = [r for r in results if r["table"]]
            logger.debug(f"[get_tables] extracted={len(valid)} valid table records")
            for r in valid:
                logger.debug(
                    f"[get_tables] table={r['table']!r} "
                    f"business_purpose={r['business_purpose']!r:.80}"
                )
            return valid
        except Exception as e:
            logger.warning(f"[KBAdapter.get_tables] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_table_business_purposes — scroll (no embedding), name -> purpose map
    # -----------------------------------------------------------------------

    async def get_table_business_purposes(self, company_code: str, connection_id: Any) -> dict[str, str]:
        """Scroll all accepted table records for a company, keyed by table name.

        Used to build per-table, business-friendly retrieval phrases (feedback
        table-match search) without an extra LLM call or embedding — reuses the
        same business_purpose text get_tables() already surfaces per row.
        """
        _require_connection_id(connection_id)
        _log_kb_read("get_table_business_purposes (scroll)", _kb_col(company_code, connection_id))
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="table")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                ]
            )

            def _scroll_sync() -> dict[str, str]:
                client = get_qdrant_client()
                col = _kb_col(company_code, connection_id)
                if not client.collection_exists(col):
                    return {}
                purposes: dict[str, str] = {}
                offset = None
                while True:
                    points, offset = client.scroll(
                        collection_name=col,
                        scroll_filter=qdrant_filter,
                        limit=64,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )
                    for point in points:
                        payload = point.payload or {}
                        sd = payload.get("structureddata", {})
                        table = sd.get("table_name", sd.get("tablename", sd.get("table", payload.get("table", ""))))
                        purpose = sd.get(
                            "business_purpose",
                            (sd.get("annotations") or {}).get("businesspurpose", payload.get("business_purpose", "")),
                        )
                        if table:
                            purposes[table] = purpose or ""
                    if offset is None:
                        break
                return purposes

            return await asyncio.to_thread(_scroll_sync)
        except Exception as e:
            logger.warning(f"[KBAdapter.get_table_business_purposes] Failed: {e}")
            return {}

    # -----------------------------------------------------------------------
    # get_joins — hybrid search
    # -----------------------------------------------------------------------

    async def get_joins(
        self, tables: list[str], company_code: str, connection_id: Any,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBJoinResult]:
        _require_connection_id(connection_id)
        if not tables:
            return []
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="join")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                    FieldCondition(key="tables", match=MatchAny(any=tables)),
                ]
            )
            # Use transformed query for join record type if available
            base_query = f"joins relationships {' '.join(tables)}"
            search_query = (transformed_queries or {}).get("join", base_query) if transformed_queries else base_query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, 20,
                        operation="get_joins",
                    )
                except Exception as e:
                    logger.warning(f"[KBAdapter.get_joins] Hybrid search failed, falling back to dense-only: {e}")
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=20,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_joins] tables={tables} company={company_code} "
                f"raw_points={len(points)}"
                + (f" sample_payload={points[0].payload}" if points else "")
            )
            results: list[KBJoinResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {})
                _annotations = sd.get("annotations") or {}
                results.append(KBJoinResult(
                    left_table=sd.get("left_table", payload.get("left_table", "")),
                    right_table=sd.get("right_table", payload.get("right_table", "")),
                    left_column=sd.get("left_column", payload.get("left_column", "")),
                    right_column=sd.get("right_column", payload.get("right_column", "")),
                    join_sql=sd.get("joinsql", sd.get("join_sql", payload.get("join_sql", ""))),
                    cardinality_ratio=f"{sd.get('edgetype', '?')}/{sd.get('jointype', '?')}",
                    edge_type=sd.get("edgetype", "INFERRED"),
                    join_type=sd.get("jointype", "INNER"),
                    nullable=bool(sd.get("nullable", True)),
                    origin=sd.get("origin", "unknown"),
                    confidence=float(payload.get("confidence", 0.5)),
                    flagged_for_review=bool(_annotations.get("flagged_for_review", False)),
                    # agent3 stores the join identification rationale in annotations.confidence_reason
                    confidence_reason=_annotations.get("confidence_reason", ""),
                ))
            valid = [r for r in results if r["left_table"] and r["right_table"]]
            logger.debug(f"[get_joins] extracted={len(valid)} valid joins")
            return valid
        except Exception as e:
            logger.warning(f"[KBAdapter.get_joins] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_columns — scrolls columns for specific known tables
    # -----------------------------------------------------------------------

    async def get_columns(
        self, tables: list[str], company_code: str, connection_id: Any
    ) -> list[KBColumnResult]:
        """Retrieve ALL column records for the given tables.

        Uses a metadata-only scroll with pagination to ensure we retrieve every column
        without truncation or semantic vector bias.
        """
        _require_connection_id(connection_id)
        if not tables:
            return []
        _log_kb_read("get_columns (scroll)", _kb_col(company_code, connection_id))
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="column")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="tables", match=MatchAny(any=tables)),
                ]
            )

            def _scroll_sync() -> list:
                client = get_qdrant_client()
                all_points = []
                offset = None
                while True:
                    points, offset = client.scroll(
                        collection_name=_kb_col(company_code, connection_id),
                        scroll_filter=qdrant_filter,
                        limit=500,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )
                    all_points.extend(points)
                    if offset is None:
                        break
                return all_points

            points = await asyncio.to_thread(_scroll_sync)
            logger.debug(
                f"[get_columns] tables={tables} company={company_code} "
                f"raw_points={len(points)}"
            )
            results: list[KBColumnResult] = []
            for p in points:
                results.append(_map_column_result(p.payload or {}))
            valid = [r for r in results if r["table"] and r["column"]]
            logger.debug(f"[get_columns] extracted={len(valid)} valid column records")
            return valid
        except Exception as e:
            logger.warning(f"[KBAdapter.get_columns] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_columns_by_query — hybrid search across all column records
    # -----------------------------------------------------------------------

    async def get_columns_by_query(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None,
        tables: list[str] | None = None,
    ) -> list[KBColumnResult]:
        """Hybrid search for KB column records matching the query, across all tables.

        Unlike get_columns() (which scrolls columns for specific known tables),
        this method searches column records semantically — useful at table-grounding
        time to discover which tables own columns that match the query's entities.

        Example: query "team leads" → BM25 finds "column: groups.team_leader_fk (INT)"
        because BM25 tokenizes the underscore-separated name and matches "team".
        Pass ``tables`` to restrict the search to already-ranked tables.
        """
        _require_connection_id(connection_id)
        limit = top_k
        try:
            must = [
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                connection_id_match_filter(connection_id),
                FieldCondition(key="type", match=MatchValue(value="column")),
                FieldCondition(key="status", match=MatchValue(value="accepted")),
                FieldCondition(key="confidence", range=Range(gte=0.3)),
            ]
            if tables:
                must.append(FieldCondition(key="tables", match=MatchAny(any=list(tables))))
            qdrant_filter = Filter(must=must)

            # Use transformed query for column record type if available
            search_query = (transformed_queries or {}).get("column", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, limit,
                        operation="get_columns_by_query",
                    )
                except Exception as e:
                    logger.warning(
                        f"[KBAdapter.get_columns_by_query] Hybrid search failed, "
                        f"falling back to dense-only: {e}"
                    )
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=limit,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_columns_by_query] query={query!r:.60} company={company_code} "
                f"raw_points={len(points)}"
            )
            results: list[KBColumnResult] = []
            for p in points:
                results.append(_map_column_result(p.payload or {}, score=p.score))
            valid = [r for r in results if r["table"] and r["column"]]
            logger.debug(f"[get_columns_by_query] extracted={len(valid)} valid column records")
            return valid
        except Exception as e:
            logger.warning(f"[KBAdapter.get_columns_by_query] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_columns_by_exact_name — pure payload filter, no vector search
    # -----------------------------------------------------------------------

    async def get_columns_by_exact_name(
        self, column_names: list[str], company_code: str, connection_id: Any
    ) -> list[KBColumnResult]:
        """Exact-match lookup: returns all column records whose name is in column_names.

        Uses a Qdrant scroll with a metadata filter on the indexed `columns` field —
        no embedding, no semantic search. Intended for column_hints that are real
        column names so we avoid the top_k fan-out of get_columns_by_query.
        """
        _require_connection_id(connection_id)
        if not column_names:
            return []
        _log_kb_read("get_columns_by_exact_name (scroll)", _kb_col(company_code, connection_id))
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="column")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="columns", match=MatchAny(any=column_names)),
                ]
            )

            def _scroll_sync() -> list:
                client = get_qdrant_client()
                points, _ = client.scroll(
                    collection_name=_kb_col(company_code, connection_id),
                    scroll_filter=qdrant_filter,
                    limit=200,
                    with_payload=True,
                    with_vectors=False,
                )
                return points

            points = await asyncio.to_thread(_scroll_sync)
            logger.debug(
                "[get_columns_by_exact_name] column_names=%s company=%s raw_points=%d",
                column_names, company_code, len(points),
            )
            results: list[KBColumnResult] = []
            for p in points:
                results.append(_map_column_result(p.payload or {}))
            valid = [r for r in results if r["table"] and r["column"]]
            logger.debug("[get_columns_by_exact_name] extracted=%d valid column records", len(valid))
            return valid
        except Exception as e:
            logger.warning("[KBAdapter.get_columns_by_exact_name] Failed: %s", e)
            return []

    # -----------------------------------------------------------------------
    # get_similar_values — entity/value grounding (CHESS-style retrieve_entity)
    # -----------------------------------------------------------------------

    async def get_similar_values(
        self, table: str, column: str, value_hint: str, company_code: str,
        connection_id: Any, top_k: int = 5,
    ) -> list[KBValueResult]:
        """Find stored DB values for (table, column) similar to value_hint.

        Queries the isolated kb_values_{company_code} collection (never the
        schema-metadata collection). Used to correct a question's literal value
        (e.g. "Bengaluru") to the actual stored value (e.g. "Bangalore") before
        it's passed to SQL generation. Returns [] on any failure or if the
        column has no sampled values (e.g. skipped for high cardinality).

        connection_id scopes the lookup to one connection — pass it whenever known so
        a company with multiple connections sharing a table/column name never matches
        against an unrelated connection's sampled values.
        """
        _require_connection_id(connection_id)
        if not value_hint or not table or not column:
            return []
        _log_kb_read("get_similar_values", _kb_values_col(company_code, connection_id))
        try:
            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([value_hint], task_type="RETRIEVAL_QUERY")[0]
                collection = _kb_values_col(company_code, connection_id)
                if not client.collection_exists(collection):
                    return []
                must_conditions = [
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="table", match=MatchValue(value=table)),
                    FieldCondition(key="column", match=MatchValue(value=column)),
                ]
                qdrant_filter = Filter(must=must_conditions)
                return client.query_points(
                    collection_name=collection,
                    query=dense_vec,
                    limit=top_k,
                    query_filter=qdrant_filter,
                    with_payload=True,
                ).points

            points = await asyncio.to_thread(_search_sync)
            results: list[KBValueResult] = []
            for p in points:
                payload = p.payload or {}
                if payload.get("value"):
                    results.append(KBValueResult(
                        table=payload.get("table", table),
                        column=payload.get("column", column),
                        value=payload["value"],
                        score=p.score,
                    ))
            return results
        except Exception as e:
            logger.warning("[KBAdapter.get_similar_values] Failed for %s.%s: %s", table, column, e)
            return []

    async def get_similar_values_batch(
        self, items: list[dict], company_code: str,
        connection_id: Any, top_k: int = 5,
    ) -> list[list[KBValueResult]]:
        """Batched form of get_similar_values — one item per {table, column, value_hint}.

        Embeds every value_hint in a single Gemini call (grounding_node may need to
        resolve several filter literals per query; embedding them one-by-one means one
        network round trip per literal). Qdrant lookups stay per-item since each has a
        different table/column filter, but those are local/fast — the round-trip to the
        embedding provider is what dominates latency at scale.

        Returns a list parallel to `items`; each entry is that item's match list (possibly
        empty). Never raises — returns empty match lists for every item on failure.
        """
        _require_connection_id(connection_id)
        if not items:
            return []
        _log_kb_read("get_similar_values_batch", _kb_values_col(company_code, connection_id))
        value_hints = [it["value_hint"] for it in items]
        try:
            def _search_sync() -> list[list]:
                client = get_qdrant_client()
                vectors = self._embed(value_hints, task_type="RETRIEVAL_QUERY")
                collection = _kb_values_col(company_code, connection_id)
                if not client.collection_exists(collection):
                    return [[] for _ in items]
                all_points = []
                for item, vec in zip(items, vectors):
                    must_conditions = [
                        FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                        connection_id_match_filter(connection_id),
                        FieldCondition(key="table", match=MatchValue(value=item["table"])),
                        FieldCondition(key="column", match=MatchValue(value=item["column"])),
                    ]
                    points = client.query_points(
                        collection_name=collection,
                        query=vec,
                        limit=top_k,
                        query_filter=Filter(must=must_conditions),
                        with_payload=True,
                    ).points
                    all_points.append(points)
                return all_points

            batched_points = await asyncio.to_thread(_search_sync)
            results: list[list[KBValueResult]] = []
            for item, points in zip(items, batched_points):
                item_results: list[KBValueResult] = []
                for p in points:
                    payload = p.payload or {}
                    if payload.get("value"):
                        item_results.append(KBValueResult(
                            table=payload.get("table", item["table"]),
                            column=payload.get("column", item["column"]),
                            value=payload["value"],
                            score=p.score,
                        ))
                results.append(item_results)
            return results
        except Exception as e:
            logger.warning("[KBAdapter.get_similar_values_batch] Failed: %s", e)
            return [[] for _ in items]

    # -----------------------------------------------------------------------
    # get_metrics — hybrid search
    # -----------------------------------------------------------------------

    async def get_metrics(
        self, query: str, company_code: str, connection_id: Any, tables: list[str], top_k: int = 15,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBMetricResult]:
        _require_connection_id(connection_id)
        if not tables:
            return []
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="metric")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                    FieldCondition(key="tables", match=MatchAny(any=tables)),
                ]
            )

            # Use transformed query for metric record type if available
            search_query = (transformed_queries or {}).get("metric", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_metrics",
                    )
                except Exception as e:
                    logger.warning(f"[KBAdapter.get_metrics] Hybrid search failed, falling back to dense-only: {e}")
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=top_k,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(f"[get_metrics] tables={tables} raw_points={len(points)}")
            # Build (confidence, result) pairs in semantic relevance order.
            # Confidence lives on the Qdrant payload, not on KBMetricResult, so capture it here.
            entries: list[tuple[float, KBMetricResult]] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {})
                confidence = float(payload.get("confidence", 0.7))
                table = (
                    sd.get("table")
                    or sd.get("target_table")
                    or payload.get("table")
                    or payload.get("target_table")
                    or ""
                )
                column = (
                    sd.get("column")
                    or sd.get("target_column")
                    or payload.get("column")
                    or payload.get("target_column")
                    or ""
                )
                entries.append((confidence, KBMetricResult(
                    metric_name=sd.get("metric_name", payload.get("metric_name", "")),
                    aggregation=sd.get("aggregation", payload.get("aggregation", "")),
                    column=column,
                    table=table,
                    # agent5 stores the business description under "description", not "business_impact"
                    business_impact=sd.get("description", sd.get("business_impact", payload.get("description", ""))),
                    # filter/join rules for this metric (e.g. "Filter: is_quoted='yes'. Must join oim_jobs.")
                    business_context=sd.get("business_context", payload.get("business_context", "")),
                    # formula is stored as None when the LLM did not produce one — coerce to ""
                    formula=sd.get("formula") or payload.get("formula") or "",
                    null_handling=sd.get("null_handling", "COALESCE"),
                    bound=bool(sd.get("bound", payload.get("bound", bool(table and column)))),
                )))
            # Dedup: for each (table, metric_name) keep the highest-confidence version,
            # then restore semantic relevance order from the original hybrid-search ranking.
            best: dict[tuple, tuple[int, float]] = {}  # key → (original_index, confidence)
            for i, (conf, r) in enumerate(entries):
                if not r["metric_name"]:
                    continue
                key = (r["table"], r["metric_name"])
                if key not in best or conf > best[key][1]:
                    best[key] = (i, conf)
            winner_indices = {idx for idx, _ in best.values()}
            deduped = [r for i, (_, r) in enumerate(entries) if i in winner_indices]
            logger.debug(f"[get_metrics] extracted={len(deduped)} valid metrics (deduped from {len(entries)})")
            return deduped
        except Exception as e:
            logger.warning(f"[KBAdapter.get_metrics] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_constraints — hybrid search (type=constraint only)
    # -----------------------------------------------------------------------

    async def get_constraints(
        self, query: str, tables: list[str], company_code: str, connection_id: Any, top_k: int = 20,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBConstraintResult]:
        """Hybrid search for constraints relevant to the query, scoped to grounded tables.

        Only retrieves type=constraint records. Business rules are retrieved separately
        via get_business_rules to avoid cross-domain noise (e.g. order rules in proposals context).
        """
        _require_connection_id(connection_id)
        if not tables:
            return []
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="constraint")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                    FieldCondition(key="tables", match=MatchAny(any=tables)),
                ]
            )

            # Use transformed query for constraint record type if available
            search_query = (transformed_queries or {}).get("constraint", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_constraints",
                    )
                except Exception as e:
                    logger.warning(f"[KBAdapter.get_constraints] Hybrid search failed, falling back to dense-only: {e}")
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id), query=dense_vec, using="dense",
                        limit=top_k, query_filter=qdrant_filter, with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(f"[get_constraints] query={search_query!r:.60} tables={tables} raw_points={len(points)}")
            results: list[KBConstraintResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {})
                # agent4 stores the SQL condition in sql_fragment and allowed values in values[].
                # structureddata.bound is a boolean flag (is this constraint bound to a schema column?)
                # — NOT the condition text. Prefer sql_fragment, then joined values, then description.
                _values = sd.get("values") or []
                bound_str = (
                    sd.get("sql_fragment")
                    or (f"({', '.join(repr(v) for v in _values)})" if _values else "")
                    or sd.get("description", payload.get("bound", ""))
                )
                _description = sd.get("description", payload.get("description", ""))
                results.append(KBConstraintResult(
                    table=sd.get("table", payload.get("table", "")),
                    column=sd.get("column", payload.get("column", "")),
                    column_id=sd.get("column_id", payload.get("column_id", "")),
                    operator=sd.get("operator", payload.get("operator", "=")),
                    bound=bound_str,
                    values=[str(v) for v in (_values or [])],
                    description=_description,
                    business_context=_description,
                    primary_entity=sd.get("primary_entity", payload.get("primary_entity", "")),
                    requires_join_table=sd.get("requires_join_table") or payload.get("requires_join_table") or "",
                    requires_join_condition=sd.get("requires_join_condition") or payload.get("requires_join_condition") or "",
                    record_type=payload.get("type", "constraint"),
                    confidence=float(payload.get("confidence", 0.5)),
                ))
            valid = [r for r in results if r["bound"]]
            # Deduplicate: multiple pipeline runs produce identical records with different UUIDs.
            seen: set[tuple] = set()
            deduped: list[KBConstraintResult] = []
            for r in valid:
                key = (r["table"], r["column"], r.get("operator", ""), r["bound"][:80])
                if key not in seen:
                    seen.add(key)
                    deduped.append(r)
            logger.debug(f"[get_constraints] extracted={len(deduped)} valid constraints (deduped from {len(valid)})")
            return deduped
        except Exception as e:
            logger.warning(f"[KBAdapter.get_constraints] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_derived_logic — hybrid search
    # -----------------------------------------------------------------------

    async def get_derived_logic(
        self, query: str, tables: list[str], company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBDerivedLogicResult]:
        """Hybrid search for derived logic relevant to the query, scoped to grounded tables.

        Primary filter: records whose `tables` array contains a grounded table.
        Secondary (fallback) scroll: records whose `affected_columns` contains an element
        prefixed with a grounded table name (e.g. "campaign_codes.status" when
        "campaign_codes" is grounded but has no agent1 record yet).
        """
        _require_connection_id(connection_id)
        if not tables:
            return []
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="derived_logic")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                    FieldCondition(key="tables", match=MatchAny(any=tables)),
                ]
            )

            # Use transformed query for derived_logic record type if available
            search_query = (transformed_queries or {}).get("derived_logic", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_derived_logic",
                    )
                except Exception as e:
                    logger.warning(f"[KBAdapter.get_derived_logic] Hybrid search failed, falling back to dense-only: {e}")
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id), query=dense_vec, using="dense",
                        limit=top_k, query_filter=qdrant_filter, with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(f"[get_derived_logic] query={search_query!r:.60} tables={tables} raw_points={len(points)}")
            results: list[KBDerivedLogicResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {})
                affected = sd.get("affected_columns", payload.get("affected_columns", []))
                if isinstance(affected, str):
                    affected = [c.strip() for c in affected.split(",") if c.strip()]
                # agent6 stores the SQL expression under "sql_case_when"; "bound" is a fallback
                # for any records that used a different schema.
                bound_val = sd.get("sql_case_when", sd.get("bound", payload.get("bound", "")))
                # agent6 never writes structureddata["table"] — derive from affected_columns or
                # payload["tables"] (populated by metadata at store time).
                table_val = (
                    sd.get("table")
                    or (affected[0].split(".")[0] if affected and "." in affected[0] else "")
                    or (payload.get("tables") or [""])[0]
                    or payload.get("table", "")
                )
                results.append(KBDerivedLogicResult(
                    logic_id=sd.get("logic_id", payload.get("logic_id", "")),
                    description=sd.get("description", payload.get("description", "")),
                    business_rationale=sd.get("business_rationale") or payload.get("business_rationale") or "",
                    output_column=sd.get("output_column") or payload.get("output_column") or "",
                    bound=bound_val,
                    affected_columns=affected,
                    table=table_val,
                    # agent6 flags logic with unresolvable column refs at ingestion time
                    has_unresolved=bool(sd.get("has_unresolved", payload.get("has_unresolved", False))),
                    unresolved_references=list(sd.get("unresolved_references", payload.get("unresolved_references", [])) or []),
                ))
            # output_column is optional in agent6 (null for rule-style logic) — only require bound
            valid = [r for r in results if r["bound"]]
            seen: set[tuple] = set()
            deduped: list[KBDerivedLogicResult] = []
            for r in valid:
                key = (r["table"], r["output_column"], r["bound"][:80])
                if key not in seen:
                    seen.add(key)
                    deduped.append(r)
            logger.debug(f"[get_derived_logic] extracted={len(deduped)} valid derived logic records (deduped from {len(valid)})")
            return deduped
        except Exception as e:
            logger.warning(f"[KBAdapter.get_derived_logic] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_business_rules — hybrid search (semantic, top-K relevant rules only)
    # -----------------------------------------------------------------------

    async def get_business_rules(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBBusinessRuleResult]:
        """Retrieve the top-K business rules most semantically relevant to the query.

        Uses hybrid search (dense Gemini + BM25 + RRF) instead of scroll so that
        rules like "exclude test accounts from proposals" rank above unrelated rules
        (e.g. "invoice line items must be derived from sales orders") for a proposals
        query. No post-filtering needed — the embedding model handles relevance.
        """
        _require_connection_id(connection_id)
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="business_rule")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                ]
            )

            # Use transformed query for business_rule record type if available
            search_query = (transformed_queries or {}).get("business_rule", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_business_rules",
                    )
                except Exception as e:
                    logger.warning(f"[KBAdapter.get_business_rules] Hybrid search failed, falling back to dense-only: {e}")
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=top_k,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_business_rules] query={search_query!r:.60} company={company_code} raw_points={len(points)}"
            )
            results: list[KBBusinessRuleResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {}) or {}
                results.append(KBBusinessRuleResult(
                    # stored as "rule_id" by agent7
                    rule_id=sd.get("rule_id", payload.get("rule_id", "business_rule")),
                    # stored as "rule_type" by agent7
                    rule_type=sd.get("rule_type", payload.get("rule_type", "other")),
                    # stored as "description" by agent7 (verbatim — must not be paraphrased)
                    description=sd.get("description", payload.get("description", "")),
                    # stored as "sql_hint" by agent7 (None when LLM found no SQL hint)
                    sql_hint=sd.get("sql_hint") or payload.get("sql_hint") or "",
                    # stored as "affected_tables" by agent7 (schema-validated)
                    affected_tables=sd.get("affected_tables", payload.get("affected_tables", [])) or [],
                    # stored as "affected_columns" by agent7 (schema-validated "table.column")
                    affected_columns=sd.get("affected_columns", payload.get("affected_columns", [])) or [],
                    # tables/columns referenced in the rule that failed schema validation
                    unknown_tables=list(sd.get("unknown_tables", payload.get("unknown_tables", [])) or []),
                    unknown_columns=list(sd.get("unknown_columns", payload.get("unknown_columns", [])) or []),
                    # stored as "has_schema_binding" by agent7
                    has_schema_binding=bool(sd.get("has_schema_binding", payload.get("has_schema_binding", False))),
                    confidence=float(payload.get("confidence", 0.5)),
                ))
            valid = [r for r in results if r["description"]]
            logger.debug(f"[get_business_rules] extracted={len(valid)} valid business rules")
            return valid
        except Exception as e:
            logger.warning(f"[KBAdapter.get_business_rules] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_mandatory_filters — deterministic retrieval of always-apply filters
    # -----------------------------------------------------------------------

    async def get_mandatory_filters(
        self, tables: list[str], company_code: str, connection_id: Any, *, allow_global: bool = False
    ) -> list[KBMandatoryFilterResult]:
        """Retrieve ALL mandatory business filters for the given entity tables.

        Uses a single-pass scroll with direct payload filtering on the 'is_mandatory' field,
        strictly enforcing that only items with 'is_mandatory' explicitly set to True are fetched.
        """
        _require_connection_id(connection_id)
        _log_kb_read("get_mandatory_filters (scroll)", _kb_col(company_code, connection_id))
        # Helper to write log entry
        def _write_log(total_count: int, table_counts: dict | None, suffix: str = "", fetched_filters: list = None):
            try:
                import os
                import inspect
                from datetime import datetime

                caller_file = "unknown"
                caller_func = "unknown"
                caller_line = 0
                for frame_info in inspect.stack():
                    filename = frame_info.filename
                    if "kb_adapter.py" not in filename and "asyncio" not in filename and "importlib" not in filename:
                        caller_file = filename.split('/')[-1]
                        caller_func = frame_info.function
                        caller_line = frame_info.lineno
                        break

                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_lines = []
                log_lines.append(f"Timestamp: {timestamp}")
                log_lines.append(f"Fetched From: {caller_file}:{caller_func} (line {caller_line})")
                log_lines.append(f"Total Mandatory Filters: {total_count}{suffix}")
                log_lines.append(f"Grounded Tables Input: {tables}")
                if tables:
                    log_lines.append("Count Per Table:")
                    for t, count in (table_counts or {}).items():
                        log_lines.append(f"  - {t}: {count}")
                else:
                    log_lines.append("Count Per Table: N/A (Global/Empty Tables List)")

                if fetched_filters:
                    log_lines.append("\nFetched Filters Details (grouped by table):")
                    grouped = {}
                    for f in fetched_filters:
                        tbl = (f.get("primary_table") or f.get("filter_table") or "unknown").lower()
                        if tbl not in grouped:
                            grouped[tbl] = []
                        grouped[tbl].append(f)

                    for tbl, filters in sorted(grouped.items()):
                        log_lines.append(f"* Table: {tbl} ({len(filters)} filters)")
                        for idx, f in enumerate(filters, 1):
                            is_mand = f.get("_is_mandatory_flag", False)
                            tags = f.get("_tags", [])
                            fetch_methods = []
                            if is_mand:
                                fetch_methods.append("is_mandatory=True")
                            if "mandatory_filter" in tags:
                                fetch_methods.append("tags=['mandatory_filter']")
                            if not fetch_methods:
                                fetch_methods.append("unknown")
                            
                            method_str = " OR ".join(fetch_methods)
                            log_lines.append(
                                f"  {idx}. SQL: `{f.get('sql_fragment')}`\n"
                                f"     Desc: {f.get('description')}\n"
                                f"     Method: Qdrant scroll matching ({method_str})"
                            )

                log_lines.append("-" * 40 + "\n")

                current_file_dir = os.path.dirname(os.path.abspath(__file__))
                backend_dir = os.path.dirname(current_file_dir)
                log_file_path = os.path.join(backend_dir, "mandatory_filters_logs.txt")
                with open(log_file_path, "a") as lf:
                    lf.write("\n".join(log_lines))
            except Exception as le:
                logger.warning(f"[get_mandatory_filters] logging failed: {le}")

        if not tables and not allow_global:
            _write_log(0, None, " (Early Return - empty tables & no global allowed)")
            return []
        try:
            results: list[KBMandatoryFilterResult] = []
            seen_fragments: set[str] = set()

            def _parse_mandatory_record(payload: dict) -> KBMandatoryFilterResult | None:
                sd = payload.get("structureddata", {})
                sql_frag = sd.get("sql_fragment") or ""
                if not sql_frag:
                    return None
                description = sd.get("description", "")
                primary_entity = sd.get("primary_entity", "") or sd.get("table", "")
                filter_table = sd.get("table", "")
                requires_join_table = sd.get("requires_join_table") or ""
                requires_join_condition = sd.get("requires_join_condition") or ""
                requires_join = bool(requires_join_table)
                return KBMandatoryFilterResult(
                    sql_fragment=sql_frag,
                    description=description,
                    primary_table=primary_entity,
                    filter_table=filter_table,
                    requires_join=requires_join,
                    join_table=requires_join_table,
                    join_condition=requires_join_condition,
                )

            # Query Qdrant for constraint records where is_mandatory=True or legacy tag exists
            conditions = [
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                connection_id_match_filter(connection_id),
                FieldCondition(key="type", match=MatchValue(value="constraint")),
                FieldCondition(key="status", match=MatchValue(value="accepted")),
            ]
            
            # Match only is_mandatory=True (Strict Flag-based Enforcement)
            conditions.append(
                FieldCondition(key="is_mandatory", match=MatchValue(value=True))
            )

            if tables:  # Only scope by table when tables are known
                conditions.append(
                    FieldCondition(key="tables", match=MatchAny(any=tables))
                )
            
            scroll_filter = Filter(must=conditions)

            def _scroll_points() -> list:
                client = get_qdrant_client()
                points, _ = client.scroll(
                    collection_name=_kb_col(company_code, connection_id),
                    scroll_filter=scroll_filter,
                    limit=100,
                    with_payload=True,
                )
                return points

            points = await asyncio.to_thread(_scroll_points)
            logger.debug(
                f"[get_mandatory_filters] scroll points={len(points)} "
                f"tables={tables} company={company_code}"
            )
            for p in points:
                rec = _parse_mandatory_record(p.payload or {})
                if rec and rec["sql_fragment"] not in seen_fragments:
                    rec["_is_mandatory_flag"] = bool(p.payload.get("is_mandatory"))
                    rec["_tags"] = p.payload.get("tags") or []
                    seen_fragments.add(rec["sql_fragment"])
                    results.append(rec)

            logger.debug(
                f"[get_mandatory_filters] extracted={len(results)} mandatory filters "
                f"for tables={tables}"
            )

            table_counts = {}
            for t in tables:
                table_counts[t] = 0

            for rec in results:
                primary = (rec.get("primary_table") or "").lower()
                filter_t = (rec.get("filter_table") or "").lower()
                join_t = (rec.get("join_table") or "").lower()
                for t in tables:
                    t_lower = t.lower()
                    if t_lower in (primary, filter_t, join_t):
                        table_counts[t] += 1

            _write_log(len(results), table_counts, fetched_filters=results)

            return results

        except Exception as e:
            logger.warning(f"[KBAdapter.get_mandatory_filters] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_role_mappings — hybrid search (agent8 role_mapping records)
    # -----------------------------------------------------------------------

    async def get_role_mappings(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBRoleMappingResult]:
        """Retrieve role-to-column mappings relevant to the query.

        Agent8 maps business roles (manager, owner, approver, etc.) to the schema
        columns that identify those roles. Useful when the user's question references
        a business actor ("show me proposals by owner", "who is the manager?").
        Only schema-validated (bound=True) records are surfaced.
        """
        _require_connection_id(connection_id)
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="role_mapping")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                ]
            )

            # Use transformed query for role_mapping record type if available
            search_query = (transformed_queries or {}).get("role_mapping", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_role_mappings",
                    )
                except Exception as e:
                    logger.warning(
                        f"[KBAdapter.get_role_mappings] Hybrid search failed, "
                        f"falling back to dense-only: {e}"
                    )
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=top_k,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_role_mappings] query={search_query!r:.60} company={company_code} "
                f"raw_points={len(points)}"
            )
            results: list[KBRoleMappingResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {})
                # agent8 stores all keys as snake_case with underscores
                results.append(KBRoleMappingResult(
                    role_name=sd.get("role_name", payload.get("role_name", "")),
                    description=sd.get("description", payload.get("description", "")),
                    table=sd.get("table", payload.get("table", "")),
                    column=sd.get("column", payload.get("column", "")),
                    column_id=sd.get("column_id") or payload.get("column_id") or "",
                    match_type=sd.get("match_type", payload.get("match_type", "semantic")),
                    bound=bool(sd.get("bound", payload.get("bound", False))),
                    confidence=float(payload.get("confidence", 0.5)),
                ))
            # Only surface schema-validated mappings to avoid misleading SQL generation
            valid = [r for r in results if r["role_name"] and r["bound"]]
            seen: set[str] = set()
            deduped: list[KBRoleMappingResult] = []
            for r in valid:
                key = r["column_id"] or f"{r['table']}.{r['column']}"
                if key not in seen:
                    seen.add(key)
                    deduped.append(r)
            logger.debug(f"[get_role_mappings] extracted={len(deduped)} bound role mappings")
            return deduped
        except Exception as e:
            logger.warning(f"[KBAdapter.get_role_mappings] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_flows — hybrid search (agent9 flow records)
    # -----------------------------------------------------------------------

    async def get_flows(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 5,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBUserFlowResult]:
        """Retrieve process flow records most semantically relevant to the query.

        Agent9 maps business process flows (e.g. proposal lifecycle, order fulfillment)
        to schema tables and status columns. Useful when the user's question references
        process stages, status values, or entity lifecycle ("show me open proposals",
        "count orders by stage"). Only schema-validated flows (has_schema_binding=True)
        are surfaced so the SQL generator receives actionable column references.
        """
        _require_connection_id(connection_id)
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="flow")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                ]
            )

            # Use transformed query for flow record type if available
            search_query = (transformed_queries or {}).get("flow", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_flows",
                    )
                except Exception as e:
                    logger.warning(
                        f"[KBAdapter.get_flows] Hybrid search failed, "
                        f"falling back to dense-only: {e}"
                    )
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=top_k,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_flows] query={search_query!r:.60} company={company_code} "
                f"raw_points={len(points)}"
            )
            results: list[KBUserFlowResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {}) or {}
                stages = sd.get("stages", [])
                if not isinstance(stages, list):
                    stages = []
                results.append(KBUserFlowResult(
                    flow_name=sd.get("flow_name", payload.get("flow_name", "")),
                    description=sd.get("description", payload.get("description", "")),
                    stages=stages,
                    stage_count=int(sd.get("stage_count", payload.get("stage_count", len(stages)))),
                    terminal_states=sd.get("terminal_states", payload.get("terminal_states", [])) or [],
                    # primary_table is None when unbound — coerce to ""
                    primary_table=sd.get("primary_table") or payload.get("primary_table") or "",
                    primary_table_bound=bool(sd.get("primary_table_bound", payload.get("primary_table_bound", False))),
                    # status_column is None when unbound — coerce to ""
                    status_column=sd.get("status_column") or payload.get("status_column") or "",
                    bound_stage_count=int(sd.get("bound_stage_count", payload.get("bound_stage_count", 0))),
                    has_schema_binding=bool(sd.get("has_schema_binding", payload.get("has_schema_binding", False))),
                    confidence=float(payload.get("confidence", 0.5)),
                ))
            # Only surface schema-validated flows — unbound flows have no actionable column refs
            valid = [r for r in results if r["flow_name"] and r["has_schema_binding"]]
            seen: set[str] = set()
            deduped: list[KBUserFlowResult] = []
            for r in valid:
                key = r["flow_name"]
                if key not in seen:
                    seen.add(key)
                    deduped.append(r)
            logger.debug(f"[get_flows] extracted={len(deduped)} bound flow records")
            return deduped
        except Exception as e:
            logger.warning(f"[KBAdapter.get_flows] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_kpis — hybrid search (agent10 kpi records)
    # -----------------------------------------------------------------------

    async def get_kpis(
        self, query: str, company_code: str, connection_id: Any, top_k: int = 10,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[KBKpiResult]:
        """Retrieve KPI formula records most semantically relevant to the query.

        Agent10 composes higher-order KPI formulas from agent5 metrics and agent6
        derived logic. KPIs get real Gemini embeddings (not scroll-only) so hybrid
        search surfaces them by semantic relevance to the user query.
        Only surfaces records with a formula — formulaless KPIs give the SQL
        generator nothing actionable to work with.
        """
        _require_connection_id(connection_id)
        try:
            qdrant_filter = Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    connection_id_match_filter(connection_id),
                    FieldCondition(key="type", match=MatchValue(value="kpi")),
                    FieldCondition(key="status", match=MatchValue(value="accepted")),
                    FieldCondition(key="confidence", range=Range(gte=0.5)),
                ]
            )

            # Use transformed query for kpi record type if available
            search_query = (transformed_queries or {}).get("kpi", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                try:
                    sparse_idx, sparse_val = _get_sparse_vector(search_query)
                    return _hybrid_search(
                        client, _kb_col(company_code, connection_id), dense_vec,
                        sparse_idx, sparse_val, qdrant_filter, top_k,
                        operation="get_kpis",
                    )
                except Exception as e:
                    logger.warning(
                        f"[KBAdapter.get_kpis] Hybrid search failed, "
                        f"falling back to dense-only: {e}"
                    )
                    return client.query_points(
                        collection_name=_kb_col(company_code, connection_id),
                        query=dense_vec,
                        using="dense",
                        limit=top_k,
                        query_filter=qdrant_filter,
                        with_payload=True,
                    ).points

            points = await asyncio.to_thread(_search_sync)
            logger.debug(
                f"[get_kpis] query={search_query!r:.60} company={company_code} "
                f"raw_points={len(points)}"
            )
            results: list[KBKpiResult] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata", {}) or {}
                # agent10 stores all fields directly in structureddata under snake_case keys
                results.append(KBKpiResult(
                    kpi_name=sd.get("kpi_name", payload.get("kpi_name", "")),
                    description=sd.get("description", payload.get("description", "")),
                    # formula may be None when LLM produced no expression — coerce to ""
                    formula=sd.get("formula") or payload.get("formula") or "",
                    table_context=sd.get("table_context", payload.get("table_context", "unknown")),
                    dependencies=list(sd.get("dependencies", payload.get("dependencies", [])) or []),
                    unresolved_dependencies=list(sd.get("unresolved_dependencies", payload.get("unresolved_dependencies", [])) or []),
                    unresolved_columns=list(sd.get("unresolved_columns", payload.get("unresolved_columns", [])) or []),
                    has_unresolved=bool(sd.get("has_unresolved", payload.get("has_unresolved", False))),
                    confidence=float(payload.get("confidence", 0.5)),
                ))
            # Only surface KPIs with an actual formula — formulaless ones are placeholders
            valid = [r for r in results if r["kpi_name"] and r["formula"]]
            seen: set[str] = set()
            deduped: list[KBKpiResult] = []
            for r in valid:
                if r["kpi_name"] not in seen:
                    seen.add(r["kpi_name"])
                    deduped.append(r)
            logger.debug(f"[get_kpis] extracted={len(deduped)} valid KPI records")
            return deduped
        except Exception as e:
            logger.warning(f"[KBAdapter.get_kpis] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_feedback_rules — admin-approved feedback corrections (doc_type='feedback_rule')
    # Lives in the same per-company knowledge_base_{company_code} collection as
    # context_rules; tagged at upsert time by routers/admin_knowledge.py.
    # -----------------------------------------------------------------------

    async def get_feedback_rules(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
        top_k: int = 5,
        *, transformed_queries: dict[str, str] | None = None
    ) -> list[dict]:
        _require_connection_id(connection_id)
        try:
            if not query or not company_code:
                return []

            must_conditions = [
                FieldCondition(key="doc_type", match=MatchValue(value="feedback_rule")),
                FieldCondition(key="is_active", match=MatchValue(value=True)),
                connection_id_match_filter(connection_id),
            ]
            qdrant_filter = Filter(must=must_conditions)

            # Use transformed query for feedback_rule if available (treat as business_rule type)
            search_query = (transformed_queries or {}).get("business_rule", query) if transformed_queries else query

            def _search_sync() -> list:
                client = get_qdrant_client()
                collection = _kb_col(company_code, connection_id)
                _log_kb_read("get_feedback_rules", collection)
                if not client.collection_exists(collection):
                    return []
                dense_vec = self._embed([search_query], task_type="RETRIEVAL_QUERY")[0]
                resp = client.query_points(
                    collection_name=collection,
                    query=dense_vec,
                    using="dense",
                    query_filter=qdrant_filter,
                    limit=top_k,
                    with_payload=True,
                )
                return resp.points

            points = await asyncio.to_thread(_search_sync)
            results: list[dict] = []
            for p in points:
                payload = p.payload or {}
                sd = payload.get("structureddata") or {}
                rule_text = (
                    payload.get("rule_text")
                    or sd.get("rule_text")
                    or ""
                )
                user_question = (
                    payload.get("user_question")
                    or payload.get("source_question")
                    or sd.get("source_question")
                    or ""
                )
                approved_sql = (
                    payload.get("approved_sql")
                    or payload.get("sql_query")
                    or sd.get("sql_query")
                    or ""
                )
                if not (rule_text or approved_sql):
                    continue
                results.append({
                    "rule_text": rule_text,
                    "user_question": user_question,
                    "approved_sql": approved_sql,
                    "rationale": payload.get("rationale") or "",
                    "feedback_id": payload.get("feedback_id"),
                    "score": float(getattr(p, "score", 0.0) or 0.0),
                })
            return results
        except Exception as e:
            logger.warning(f"[KBAdapter.get_feedback_rules] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_feedback_instructions — feedback_instruction_{cc} collection
    # -----------------------------------------------------------------------

    async def get_feedback_instructions(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
        top_k: int = 5,
    ) -> list[KBFeedbackInstructionResult]:
        """Retrieve admin-approved instruction rules from feedback_instruction_{company_code}.

        Dense-only search (no hybrid) — score threshold 0.60 (same gate as feedback_node).
        """
        _require_connection_id(connection_id)
        _log_kb_read("get_feedback_instructions", _fi_col(company_code, connection_id))
        try:
            from services.vector_db import search_feedback_instructions
            results = await search_feedback_instructions(
                query=query,
                company_code=company_code,
                connection_id=connection_id,
                top_k=top_k,
                score_threshold=0.60,
            )
            return [KBFeedbackInstructionResult(**r) for r in results]
        except Exception as e:
            logger.warning(f"[KBAdapter.get_feedback_instructions] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_feedback_sql_examples — feedback_sql_example_{cc} collection
    # -----------------------------------------------------------------------

    async def get_feedback_sql_examples(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
        top_k: int = 5,
    ) -> list[KBFeedbackSQLExampleResult]:
        """Retrieve admin-approved SQL examples from feedback_sql_example_{company_code}.

        Dense-only search — score threshold 0.60 (same gate as feedback_node).
        """
        _require_connection_id(connection_id)
        _log_kb_read("get_feedback_sql_examples", _fse_col(company_code, connection_id))
        try:
            from services.vector_db import search_feedback_sql_examples
            results = await search_feedback_sql_examples(
                query=query,
                company_code=company_code,
                connection_id=connection_id,
                top_k=top_k,
                score_threshold=0.60,
            )
            return [KBFeedbackSQLExampleResult(**r) for r in results]
        except Exception as e:
            logger.warning(f"[KBAdapter.get_feedback_sql_examples] Failed: {e}")
            return []

    # -----------------------------------------------------------------------
    # get_all_feedback_context — parallel gather of both feedback collections
    # -----------------------------------------------------------------------

    async def get_all_feedback_context(
        self,
        query: str,
        company_code: str,
        connection_id: Any,
    ) -> dict:
        """Parallel retrieval from both feedback collections.

        Returns {"instructions": list[KBFeedbackInstructionResult], "sql_examples": list[KBFeedbackSQLExampleResult]}.
        Either list is [] on failure — never blocks query execution.
        """
        _require_connection_id(connection_id)
        instructions, sql_examples = await asyncio.gather(
            self.get_feedback_instructions(query, company_code, connection_id),
            self.get_feedback_sql_examples(query, company_code, connection_id),
            return_exceptions=True,
        )
        return {
            "instructions": instructions if isinstance(instructions, list) else [],
            "sql_examples": sql_examples if isinstance(sql_examples, list) else [],
        }
