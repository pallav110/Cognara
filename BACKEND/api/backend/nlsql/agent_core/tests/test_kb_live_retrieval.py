"""
KB Live Retrieval Diagnostic
============================
Two-level audit of the real Qdrant kb_layer1_knowledge_base collection.

  Level 1 — Raw Qdrant scroll: counts every record by type for the given company,
             bypasses the adapter entirely. Shows exactly what the KB pipeline stored.

  Level 2 — KBAdapter live retrieval: calls every adapter method with realistic
             inputs and reports what comes back. Confirms retrieval logic is working.

Usage:
    cd backend && python nlsql/agent_core/tests/test_kb_live_retrieval.py
    cd backend && python nlsql/agent_core/tests/test_kb_live_retrieval.py \\
        --company MAVEN \\
        --query "show total pipeline value by sales rep" \\
        --tables proposals,oim_jobs
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

# ---------------------------------------------------------------------------
# Bootstrap: add backend/ to sys.path so imports resolve without a pytest env
# ---------------------------------------------------------------------------
_BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

# Load .env if present (picks up DB/Qdrant/Gemini settings)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_BACKEND, ".env"))
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_CONNECTION_ID = (
    os.environ.get("GOVERNED_KB_CONNECTION_ID")
    or os.environ.get("LIVE_CONNECTION_ID")
    or ""
)
KB_TYPES = [
    "table",
    "column",
    "join",
    "metric",
    "constraint",
    "business_rule",
    "derived_logic",
    "query_pattern",
]

# Adapter method → (positional args factory, keyword args)
# Each factory receives (company_code, connection_id, query, tables) at runtime.
ADAPTER_METHODS = [
    ("get_tables",         lambda c, conn, q, t: ([q, c, conn], {})),
    ("get_columns",        lambda c, conn, q, t: ([t, c, conn], {})),
    ("get_joins",          lambda c, conn, q, t: ([t, c, conn], {})),
    ("get_metrics",        lambda c, conn, q, t: ([q, c, conn, t], {})),
    ("get_constraints",    lambda c, conn, q, t: ([q, t, c, conn], {})),
    ("get_business_rules", lambda c, conn, q, t: ([q, c, conn], {})),
    ("get_derived_logic",  lambda c, conn, q, t: ([q, t, c, conn], {})),
]

# Summarise a raw Qdrant payload into a short readable snippet
def _payload_snippet(payload: dict) -> str:
    sd = payload.get("structureddata", {})
    # Key fields to extract per type
    pick = {}
    for k in ("table", "tablename", "table_name", "column", "left_table", "right_table",
              "metric_name", "pattern_name", "rule_id", "output_column",
              "business_purpose", "join_sql", "sql_hint", "description"):
        if k in payload:
            pick[k] = str(payload[k])[:60]
        elif k in sd:
            pick[k] = str(sd[k])[:60]
        if len(pick) >= 3:
            break
    return json.dumps(pick, ensure_ascii=False)


def _result_snippet(result: dict | list) -> str:
    """One-line summary of the first adapter result."""
    if isinstance(result, list):
        if not result:
            return ""
        result = result[0]
    pick = {}
    for k in ("table", "column", "left_table", "right_table", "metric_name",
              "pattern_name", "bound", "output_column", "business_purpose"):
        if k in result:
            pick[k] = str(result[k])[:60]
        if len(pick) >= 3:
            break
    return json.dumps(pick, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Level 1 — Raw Qdrant scroll by type
# ---------------------------------------------------------------------------

async def audit_raw_qdrant(company_code: str, connection_id: str) -> dict[str, list]:
    from qdrant_client.models import FieldCondition, Filter, MatchValue
    from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name
    from services.vector_db import get_qdrant_client

    if not connection_id:
        raise ValueError(
            "connection_id required — set GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID"
        )
    collection_name = get_kb_collection_name(company_code, connection_id)

    def _scroll_type(record_type: str) -> list:
        client = get_qdrant_client()
        qdrant_filter = Filter(
            must=[
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                FieldCondition(key="type", match=MatchValue(value=record_type)),
            ]
        )
        # Scroll all pages (up to 10k records per type)
        all_points = []
        offset = None
        while True:
            points, next_offset = client.scroll(
                collection_name=collection_name,
                scroll_filter=qdrant_filter,
                limit=250,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            all_points.extend(points)
            if next_offset is None:
                break
            offset = next_offset
        return all_points

    results: dict[str, list] = {}
    for kb_type in KB_TYPES:
        try:
            results[kb_type] = await asyncio.to_thread(_scroll_type, kb_type)
        except Exception as e:
            results[kb_type] = []
            print(f"  [ERROR] scroll({kb_type}): {e}")
    return results


# ---------------------------------------------------------------------------
# Level 2 — KBAdapter live retrieval
# ---------------------------------------------------------------------------

async def run_adapter_retrieval(
    company_code: str, connection_id: str, query: str, tables: list[str]
) -> dict[str, list | Exception]:
    from nlsql.agent_core.kb_adapter import KBAdapter

    adapter = KBAdapter()
    results: dict[str, list | Exception] = {}

    for method_name, args_factory in ADAPTER_METHODS:
        args, kwargs = args_factory(company_code, connection_id, query, tables)
        try:
            result = await getattr(adapter, method_name)(*args, **kwargs)
            results[method_name] = result
        except Exception as e:
            results[method_name] = e

    return results


# ---------------------------------------------------------------------------
# Report printer
# ---------------------------------------------------------------------------

TICK = "\u2713"
CROSS = "\u2717"
W = 18   # column name width


def print_report(
    company_code: str,
    query: str,
    tables: list[str],
    raw: dict[str, list],
    adapter: dict[str, list | Exception],
) -> None:
    # ---- Level 1 -----------------------------------------------------------
    print(f"\n{'='*70}")
    print(f"  LEVEL 1: RAW QDRANT SCAN  (company={company_code})")
    print(f"{'='*70}")
    raw_nonempty = 0
    for kb_type in KB_TYPES:
        points = raw.get(kb_type, [])
        count = len(points)
        status = TICK if count > 0 else CROSS
        if count > 0:
            raw_nonempty += 1
            sample = _payload_snippet(points[0].payload or {})
            print(f"  {kb_type:<{W}}: {count:>5} records  {status}  sample: {sample}")
        else:
            print(f"  {kb_type:<{W}}: {count:>5} records  {status}  EMPTY")

    # ---- Level 2 -----------------------------------------------------------
    print(f"\n{'='*70}")
    print(f"  LEVEL 2: ADAPTER RETRIEVAL  (query={query!r:.50})")
    print(f"           tables={tables}")
    print(f"{'='*70}")
    adapter_nonempty = 0
    for method_name, _ in ADAPTER_METHODS:
        result = adapter.get(method_name)
        if isinstance(result, Exception):
            print(f"  {method_name:<{W}}: ERROR  {CROSS}  {result}")
            continue
        count = len(result) if result else 0
        status = TICK if count > 0 else CROSS
        if count > 0:
            adapter_nonempty += 1
            snippet = _result_snippet(result)
            print(f"  {method_name:<{W}}: {count:>5} returned  {status}  {snippet}")
        else:
            print(f"  {method_name:<{W}}: {count:>5} returned  {status}  EMPTY")

    # ---- Summary -----------------------------------------------------------
    print(f"\n{'='*70}")
    print(f"  SUMMARY")
    print(f"{'='*70}")
    print(f"  Raw Qdrant   : {raw_nonempty}/{len(KB_TYPES)} types have records")
    print(f"  Adapter      : {adapter_nonempty}/{len(ADAPTER_METHODS)} methods returned data")
    if raw_nonempty < len(KB_TYPES):
        empty_types = [t for t in KB_TYPES if not raw.get(t)]
        print(f"  Empty types  : {', '.join(empty_types)}")
        print(f"  → These types were either not generated by the KB pipeline")
        print(f"    or stored under a different type name.")
    print()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main(company_code: str, connection_id: str, query: str, tables: list[str]) -> None:
    print(f"\nKB Live Retrieval Diagnostic")
    print(f"  company    : {company_code}")
    print(f"  connection : {connection_id}")
    print(f"  query      : {query!r}")
    print(f"  tables     : {tables}")
    print(f"\nNote: hybrid-search methods (get_tables, get_business_rules)")
    print(f"  require Gemini embeddings. When run standalone, the API key is read from")
    print(f"  the database runtime settings (not env), so these methods will show EMPTY")
    print(f"  here unless the full server context is available. Level 1 scroll results")
    print(f"  are always reliable.\n")
    print(f"Running Level 1 (raw Qdrant scroll)...")
    raw = await audit_raw_qdrant(company_code, connection_id)

    print(f"Running Level 2 (adapter retrieval)...")
    adapter_results = await run_adapter_retrieval(company_code, connection_id, query, tables)

    print_report(company_code, query, tables, raw, adapter_results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="KB live retrieval diagnostic")
    parser.add_argument(
        "--company",
        default=os.environ.get("GOVERNED_KB_COMPANY_CODE")
        or os.environ.get("KB_TEST_COMPANY_CODE")
        or "MAVEN_VIGN",
        help="Company code (default: GOVERNED_KB_COMPANY_CODE or MAVEN_VIGN)",
    )
    parser.add_argument(
        "--connection-id",
        default=DEFAULT_CONNECTION_ID,
        help="App DB connection id (default: GOVERNED_KB_CONNECTION_ID or LIVE_CONNECTION_ID)",
    )
    parser.add_argument(
        "--query",
        default="how many opportunities were created this month",
        help="Sample NL query for adapter retrieval test",
    )
    parser.add_argument(
        "--tables",
        default="proposals",
        help="Comma-separated grounded table names for adapter retrieval test",
    )
    args = parser.parse_args()
    tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    asyncio.run(main(args.company, args.connection_id, args.query, tables))
