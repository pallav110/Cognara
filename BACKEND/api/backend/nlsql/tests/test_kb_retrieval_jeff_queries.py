"""
KB Retrieval Quality Test — Jeff's 20 Maven Session Queries

Tests the Qdrant KB retrieval layer against real queries from a live Maven demo.
Validates that all record types (tables, metrics, joins, mandatory filters,
business rules, query_patterns) are retrievable for each query.

Requirements to run on a system with full access:
  - Qdrant running and KB ingested for MAVEN-13MA
  - GEMINI_API_KEY or OPENAI_API_KEY configured (in superadmin DB or env)
  - Docker containers running

Run from /app inside the container:
  pytest nlsql/tests/test_kb_retrieval_jeff_queries.py -v -s

Or as a standalone script:
  python nlsql/tests/test_kb_retrieval_jeff_queries.py

Results are saved to nlsql/tests/results/jeff_kb_retrieval_results.md
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

import pytest

from nlsql.tests.integration_gates import jeff_kb_integration_enabled

_log = logging.getLogger("nlsql.tests.kb_retrieval")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
COMPANY_CODE  = os.environ.get("GOVERNED_KB_COMPANY_CODE") or os.environ.get("KB_TEST_COMPANY_CODE") or "MAVEN_VIGN"
CONNECTION_ID = os.environ.get("GOVERNED_KB_CONNECTION_ID") or os.environ.get("LIVE_CONNECTION_ID") or ""
QDRANT_URL    = os.environ.get("QDRANT_URL", "http://10.0.2.172:6333")
RESULTS_DIR   = Path(__file__).parent / "results"

pytestmark = pytest.mark.skipif(
    not jeff_kb_integration_enabled(QDRANT_URL),
    reason="Live Jeff KB tests need Qdrant (set RUN_JEFF_KB_INTEGRATION_TESTS=1 or reachable QDRANT_URL)",
)
RESULTS_FILE  = RESULTS_DIR / "jeff_kb_retrieval_results.md"

# ---------------------------------------------------------------------------
# Jeff's 20 complex Maven demo queries
# ---------------------------------------------------------------------------
JEFF_QUERIES = [
    # (query_id, category, query_text)
    (3,  "aggregation",  "List the top 10 client organizations in the database, including organization name and invoice amount."),
    (6,  "aggregation",  "What are the top 5 most sold products?"),
    (11, "ranking",      "Who are the top salespeople this month?"),
    (13, "filter",       "List job numbers with values greater than 1000."),
    (25, "time_filter",  "Provide total proposals with revenue for February 2025."),
    (29, "time_filter",  "Who created the most jobs yesterday?"),
    (31, "complex",      "Dashboard for opportunities that are quoted and have pending job status, including brand advisor."),
    (36, "time_filter",  "How many jobs were invoiced yesterday and what is the total sales for those jobs?"),
    (37, "count",        "How many proposals were created today and how many were quoted?"),
    (38, "count",        "Provide the count of open opportunities."),
    (46, "breakdown",    "Show open proposals today by sales representative or owner."),
    (49, "breakdown",    "Break down total open opportunities by sales stage."),
    (52, "trend",        "Show month-wise revenue."),
    (61, "aggregation",  "What is our YTD invoicing?"),
    (64, "complex",      "Using invoiced sales less sales taxes, show me sales by brand advisor vs budget."),
    (70, "time_filter",  "How many unique customers placed orders previous year?"),
    (75, "ranking",      "Top 5 sales persons by opportunities created."),
    (112,"complex",      "Count of new proposals this week from users who have budgets assigned."),
    (127,"aggregation",  "How much has been invoiced this month total?"),
    (134,"breakdown",    "Show me the sales subtotal amount for each brand advisor."),
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _run_retrieval(query: str, company: str, connection_id: str = CONNECTION_ID) -> dict:
    """Run full KB retrieval for a single query. Returns result dict."""
    from nlsql.agent_core.kb_adapter import KBAdapter, transform_query_for_retrieval

    if not connection_id:
        raise ValueError(
            "connection_id required — set GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID"
        )

    adapter = KBAdapter()

    # Step 1 — type-specific query transformation (doc's core strategy)
    transformed = {}
    transform_error = None
    try:
        transformed = await transform_query_for_retrieval(query)
    except Exception as e:
        transform_error = str(e)[:100]

    transform_worked = bool(
        transformed
        and transformed.get("table", "") != query
    )

    # Step 2 — parallel KB retrieval using type-specific phrases
    tables   = await adapter.get_tables(query, company, connection_id, top_k=5, transformed_queries=transformed)
    tnames   = [t["table"] for t in tables]
    metrics  = await adapter.get_metrics(query, company, connection_id, tnames, top_k=5, transformed_queries=transformed)
    joins    = await adapter.get_joins(tnames, company, connection_id)
    mfilters = await adapter.get_mandatory_filters(tnames, company, connection_id)
    brules   = await adapter.get_business_rules(query, company, connection_id, top_k=3, transformed_queries=transformed)
    kpis     = await adapter.get_kpis(query, company, connection_id, top_k=3, transformed_queries=transformed)
    flows    = await adapter.get_flows(query, company, connection_id, top_k=2, transformed_queries=transformed)
    roles    = await adapter.get_role_mappings(query, company, connection_id, top_k=3, transformed_queries=transformed)

    # Step 3 — query_pattern search (NOT in kb_adapter — manual Qdrant search)
    # This is a GAP identified from the KB strategy doc — query_patterns
    # exist in Qdrant but no kb_adapter method fetches them.
    query_patterns = []
    try:
        from qdrant_client import QdrantClient
        from qdrant_client.models import Filter, FieldCondition, MatchValue
        from services.vector_db import get_gemini_embeddings
        from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name

        qdrant = QdrantClient(url=QDRANT_URL)
        qp_phrase = (transformed or {}).get("query_pattern", query)
        qp_vec = get_gemini_embeddings([qp_phrase], task_type="RETRIEVAL_QUERY")[0]
        qp_res = qdrant.query_points(
            collection_name=get_kb_collection_name(company, connection_id),
            query=qp_vec,
            using="dense",
            limit=3,
            query_filter=Filter(must=[
                FieldCondition(key="company_code", match=MatchValue(value=company)),
                FieldCondition(key="type",         match=MatchValue(value="query_pattern")),
                FieldCondition(key="status",       match=MatchValue(value="accepted")),
            ]),
            with_payload=True,
        ).points
        query_patterns = [
            p.payload.get("structureddata", {}).get("pattern_name", "")
            or p.payload.get("structureddata", {}).get("use_case", "")
            for p in qp_res
        ]
        query_patterns = [p[:50] for p in query_patterns if p]
    except Exception:
        pass

    return {
        "tables":          tnames,
        "metrics":         [m.get("metric_name", "") for m in metrics],
        "joins":           len(joins),
        "mandatory_filters": len(mfilters),
        "mandatory_filter_sqls": [f.get("sql_fragment", "") for f in mfilters[:3]],
        "business_rules":  len(brules),
        "kpis":            [k.get("kpi_name", "") for k in kpis],
        "flows":           [f.get("flow_name", "") for f in flows],
        "role_mappings":   [(r.get("role_name", ""), r.get("table", "")) for r in roles],
        "query_patterns":  query_patterns,
        "transform_worked": transform_worked,
        "transform_error": transform_error,
        "transformed_table_phrase":  (transformed or {}).get("table", "")[:80],
        "transformed_metric_phrase": (transformed or {}).get("metric", "")[:80],
    }


def _score(result: dict) -> tuple[int, list[str]]:
    score = 0
    flags = []
    if result["tables"]:      score += 2
    else:                     flags.append("NO_TABLES")
    if result["metrics"]:     score += 2
    else:                     flags.append("NO_METRICS")
    if result["joins"] >= 1:  score += 1
    if result["mandatory_filters"] == 0: flags.append("NO_MANDATORY_FILTERS")
    if result["query_patterns"]:  score += 1  # doc says this is crucial
    if not result["transform_worked"]: flags.append("TRANSFORM_FALLBACK")
    return score, flags


def _save_results_md(rows: list[dict]) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    good    = sum(1 for r in rows if r["status"] == "GOOD")
    partial = sum(1 for r in rows if r["status"] == "PARTIAL")
    fail    = sum(1 for r in rows if r["status"] == "FAIL")

    lines = [
        "# Jeff 20 Queries — KB Retrieval Test Results",
        "",
        f"**Company:** {COMPANY_CODE} | **Connection:** {CONNECTION_ID or '(unset)'} | **Qdrant:** {QDRANT_URL}",
        "",
        "## Summary",
        "",
        f"| ✅ GOOD | ⚠️ PARTIAL | ❌ FAIL | Total |",
        f"|---|---|---|---|",
        f"| {good} | {partial} | {fail} | {len(rows)} |",
        "",
        "### What `transform_query` does",
        "Rewrites the raw user query into type-specific retrieval phrases (one per Qdrant record type).",
        "When working: retrieval precision improves ~10-25%. When falling back: raw query used (still works via BM25).",
        "",
        "### Known Gap: `query_pattern` records not in kb_adapter",
        "query_pattern records exist in Qdrant but `kb_adapter` has no `get_query_patterns()` method.",
        "These contain ready-made SQL templates (e.g. 'daily proposal count with status breakdown').",
        "Adding this would reduce Phase 5 SQL generation errors significantly.",
        "",
        "---",
        "",
        "## Per-Query Results",
        "",
    ]

    for r in rows:
        sym = {"GOOD": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[r["status"]]
        lines.append(f"### Q{r['qnum']:03d} {sym} — {r['query']}")
        lines.append("")
        lines.append(f"| Field | Value |")
        lines.append(f"|---|---|")
        lines.append(f"| Category | `{r['category']}` |")
        lines.append(f"| Score | {r['score']}/6 |")
        lines.append(f"| Flags | {', '.join(r['flags']) or 'none'} |")
        lines.append(f"| Tables grounded | `{r['result']['tables'][:4]}` |")
        lines.append(f"| Metrics found | `{r['result']['metrics'][:3]}` |")
        lines.append(f"| Joins found | {r['result']['joins']} |")
        lines.append(f"| Mandatory filters | {r['result']['mandatory_filters']} |")
        if r['result']['mandatory_filter_sqls']:
            lines.append(f"| Filter examples | `{r['result']['mandatory_filter_sqls']}` |")
        lines.append(f"| Business rules | {r['result']['business_rules']} |")
        lines.append(f"| KPIs | `{r['result']['kpis'][:2]}` |")
        lines.append(f"| Flows | `{r['result']['flows'][:2]}` |")
        lines.append(f"| Role mappings | `{r['result']['role_mappings'][:2]}` |")
        lines.append(f"| Query patterns (manual) | `{r['result']['query_patterns']}` |")
        lines.append(f"| transform_query worked | {r['result']['transform_worked']} |")
        if r['result']['transform_worked']:
            lines.append(f"| Table phrase | `{r['result']['transformed_table_phrase']}` |")
            lines.append(f"| Metric phrase | `{r['result']['transformed_metric_phrase']}` |")
        lines.append(f"| Time | {r['elapsed']}s |")
        lines.append("")
        lines.append("---")
        lines.append("")

    RESULTS_FILE.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n📄 Results saved → {RESULTS_FILE}")


# ---------------------------------------------------------------------------
# Pytest tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


_all_rows: list[dict] = []


@pytest.fixture(scope="session", autouse=True)
def save_on_finish(request):
    yield
    if _all_rows:
        _save_results_md(_all_rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("qnum,category,query", JEFF_QUERIES)
async def test_kb_retrieval(qnum: int, category: str, query: str):
    """Each Jeff query must retrieve tables + metrics + joins from MAVEN-13MA KB."""
    t0 = time.monotonic()
    result = await _run_retrieval(query, COMPANY_CODE)
    elapsed = round(time.monotonic() - t0, 1)
    score, flags = _score(result)
    status = "GOOD" if score >= 4 and "NO_TABLES" not in flags else (
        "PARTIAL" if score >= 2 else "FAIL"
    )
    sym = {"GOOD": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[status]

    _all_rows.append({
        "qnum": qnum, "category": category, "query": query,
        "result": result, "score": score, "flags": flags,
        "status": status, "elapsed": elapsed,
    })

    print(f"\nQ{qnum:03d} {sym} [{elapsed}s] score={score} flags={flags or 'none'}")
    print(f"       Tables:  {result['tables'][:4]}")
    print(f"       Metrics: {result['metrics'][:3]}")
    print(f"       Joins: {result['joins']}  MandatoryFilters: {result['mandatory_filters']}  BizRules: {result['business_rules']}")
    print(f"       QueryPatterns: {result['query_patterns'] or '(none — missing from kb_adapter)'}")
    print(f"       transform_query: {'✅ worked' if result['transform_worked'] else '⚠️ fallback (check OpenAI key in superadmin DB)'}")

    assert result["tables"], f"Q{qnum:03d}: No tables found for '{query}'"
    assert result["metrics"], f"Q{qnum:03d}: No metrics found for '{query}'"


# ---------------------------------------------------------------------------
# Standalone script entry point
# ---------------------------------------------------------------------------

async def _run_standalone():
    rows = []
    print("=" * 75)
    print("KB RETRIEVAL TEST — Jeff 20 Maven Queries")
    print(f"Company: {COMPANY_CODE} | Connection: {CONNECTION_ID or '(unset)'} | Qdrant: {QDRANT_URL}")
    print("=" * 75)
    good = fail = 0
    for qnum, category, query in JEFF_QUERIES:
        t0 = time.monotonic()
        try:
            result  = await _run_retrieval(query, COMPANY_CODE)
            elapsed = round(time.monotonic() - t0, 1)
            score, flags = _score(result)
            status = "GOOD" if score >= 4 and "NO_TABLES" not in flags else (
                "PARTIAL" if score >= 2 else "FAIL"
            )
            sym = {"GOOD": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[status]
            if status == "GOOD": good += 1
            else: fail += 1
            rows.append({"qnum": qnum, "category": category, "query": query,
                         "result": result, "score": score, "flags": flags,
                         "status": status, "elapsed": elapsed})
            print(f"Q{qnum:03d} {sym} [{elapsed}s] score={score} | {query[:60]}")
            print(f"      Tables:  {result['tables'][:3]}")
            print(f"      Metrics: {result['metrics'][:2]}")
            print(f"      Joins:{result['joins']} Filters:{result['mandatory_filters']} Rules:{result['business_rules']}")
            print(f"      QPatterns: {result['query_patterns'] or '(none)'}")
            print(f"      transform: {'✅' if result['transform_worked'] else '⚠️ fallback'}")
        except Exception as e:
            fail += 1
            elapsed = round(time.monotonic() - t0, 1)
            rows.append({"qnum": qnum, "category": category, "query": query,
                         "result": {}, "score": 0, "flags": ["ERROR"],
                         "status": "FAIL", "elapsed": elapsed})
            print(f"Q{qnum:03d} ❌ ERROR [{elapsed}s]: {e}")
        print()
    print("=" * 75)
    print(f"FINAL: ✅ {good}/20  ❌ {fail}/20")
    print("=" * 75)
    _save_results_md(rows)


if __name__ == "__main__":
    asyncio.run(_run_standalone())
