"""
Grounding Pipeline Test — Jeff's 20 Maven Session Queries

Tests the full grounding pipeline as it runs in the graph:
  phase1_breakdown_node → feedback_node → grounding_node

Validates each step's output for all 20 Jeff queries:
  - phase1: structured_intent + key_entities
  - feedback: hints (table_hints, column_hints, filter_hints)
  - grounding: grounded_tables, join_conditions, column_context,
               transformed_queries, no stale/conflict

Requirements:
  - Qdrant running + KB ingested for MAVEN-13MA
  - MySQL running (for get_cached_graph via KBPipelineArtifact)
  - GEMINI_API_KEY or OPENAI_API_KEY configured in superadmin DB or env
  - connection_id 94 accessible via get_langchain_db

Run from /app inside the container:
  pytest nlsql/tests/test_kb_grounding_jeff_queries.py -v -s

Or standalone:
  python nlsql/tests/test_kb_grounding_jeff_queries.py

Results saved to:
  nlsql/tests/results/jeff_grounding_results.md
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

# Ensure api/backend is on sys.path regardless of CWD
_BACKEND = Path(__file__).resolve().parents[2]  # .../api/backend
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import pytest

from nlsql.tests.integration_gates import jeff_kb_integration_enabled

_log = logging.getLogger("nlsql.tests.grounding")

# ---------------------------------------------------------------------------
# Seed runtime settings cache from env vars for local runs.
# Normally populated from DB at API startup — empty when running tests directly.
# ---------------------------------------------------------------------------
def _seed_runtime_settings_from_env():
    import os
    try:
        from services.runtime_settings import _runtime_settings_cache
        for _key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            _val = os.environ.get(_key)
            if _val:
                _runtime_settings_cache[_key] = _val
    except Exception:
        pass

_seed_runtime_settings_from_env()

# ---------------------------------------------------------------------------
# Patch adispatch_custom_event — nodes call it for SSE streaming but it
# requires a LangGraph run context that doesn't exist when calling nodes
# directly in tests. Patch to no-op before any node imports.
# ---------------------------------------------------------------------------
import langchain_core.callbacks.manager as _cbm
async def _noop_dispatch(*args, **kwargs): pass
_cbm.adispatch_custom_event = _noop_dispatch

# ---------------------------------------------------------------------------
# Patch langgraph.types.interrupt — phase1 calls request_clarification which
# calls interrupt() for ambiguous queries. Outside a graph this raises
# NodeInterrupt. Return empty string (simulates user answering nothing).
# Must patch on the module object so subsequent `from langgraph.types import
# interrupt` picks up the patched version (lazy imports inside test functions).
# ---------------------------------------------------------------------------
import langgraph.types as _lgt
def _noop_interrupt(payload): return ""
_lgt.interrupt = _noop_interrupt

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
COMPANY_CODE  = os.environ.get("GOVERNED_KB_COMPANY_CODE") or os.environ.get("KB_TEST_COMPANY_CODE") or "MAVEN_VIGN"
CONNECTION_ID = os.environ.get("GOVERNED_KB_CONNECTION_ID") or os.environ.get("LIVE_CONNECTION_ID") or "94"
USER_ID       = "114"
QDRANT_URL    = os.environ.get("QDRANT_URL", "http://10.0.2.172:6333")
RESULTS_DIR   = Path(__file__).parent / "results"

pytestmark = pytest.mark.skipif(
    not jeff_kb_integration_enabled(QDRANT_URL),
    reason="Live Jeff KB tests need Qdrant (set RUN_JEFF_KB_INTEGRATION_TESTS=1 or reachable QDRANT_URL)",
)
RESULTS_FILE  = RESULTS_DIR / "jeff_grounding_results.md"

# ---------------------------------------------------------------------------
# Jeff's 20 complex Maven demo queries
# ---------------------------------------------------------------------------
JEFF_QUERIES = [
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
# Pipeline runner
# ---------------------------------------------------------------------------

async def _run_grounding_pipeline(query: str, company: str, connection_id: str) -> dict:
    """Run phase1 → feedback → grounding in sequence. Returns combined result dict."""
    from nlsql.supervisor.phase1_breakdown import phase1_breakdown_node
    from nlsql.supervisor.feedback_node import feedback_node
    from nlsql.supervisor.grounding_node import grounding_node

    # Patch clarification.interrupt AFTER clarification.py is imported.
    # phase1 calls request_clarification → interrupt() for ambiguous queries.
    # interrupt() raises NodeInterrupt outside a graph — patch it to return "".
    # request_clarification resolves `interrupt` from clarification.__dict__ at
    # call time, so patching the module attribute works even though phase1
    # imported request_clarification by name.
    import nlsql.supervisor.clarification as _clar
    _clar.interrupt = lambda payload: ""

    # ── Build initial state ──────────────────────────────────────────────────
    state: dict = {
        "query":            query,
        "company_code":     company,
        "connection_id":    connection_id,
        "user_id":          USER_ID,
        "chat_history":     [],
        "session_digest":   None,
        "gap_fill_instructions": "",
    }

    # ── Step A: phase1_breakdown ─────────────────────────────────────────────
    t_p1 = time.monotonic()
    phase1_error = None
    try:
        p1_out = await phase1_breakdown_node(state)
        state.update(p1_out)
    except Exception as e:
        phase1_error = str(e)[:120]

    elapsed_p1 = round(time.monotonic() - t_p1, 2)
    intent       = state.get("structured_intent") or {}
    key_entities = intent.get("key_entities") or []

    # ── Step B: feedback_node ────────────────────────────────────────────────
    t_fb = time.monotonic()
    feedback_error = None
    try:
        fb_out = await feedback_node(state)
        state.update(fb_out)
    except Exception as e:
        feedback_error = str(e)[:120]

    elapsed_fb      = round(time.monotonic() - t_fb, 2)
    hints           = state.get("hints") or {}
    feedback_decision = state.get("feedback_decision", "no_match")
    table_hints     = hints.get("table_hints") or []
    column_hints    = hints.get("column_hints") or []
    filter_hints    = hints.get("filter_hints") or []
    early_sql       = bool(state.get("early_sql"))

    # ── Step C: grounding_node ───────────────────────────────────────────────
    t_gr = time.monotonic()
    grounding_error = None
    try:
        gr_out = await grounding_node(state)
        state.update(gr_out)
    except Exception as e:
        grounding_error = str(e)[:120]

    elapsed_gr = round(time.monotonic() - t_gr, 2)

    grounded_tables     = state.get("grounded_tables") or []
    available_tables    = state.get("available_tables") or []
    join_conditions     = state.get("join_conditions") or []
    column_context      = state.get("column_context") or {}
    transformed_queries = state.get("transformed_queries") or {}
    grounding_conflict  = state.get("grounding_conflict")
    stale_hint          = state.get("stale_hint")

    # Column context summary: {table: col_count}
    col_summary = {t: len(cols) for t, cols in column_context.items()}
    transform_worked = bool(
        transformed_queries
        and transformed_queries.get("table", "") != query
    )

    return {
        # Phase 1
        "key_entities":      key_entities,
        "metric":            intent.get("metric", ""),
        "complexity":        intent.get("complexity", ""),
        "phase1_elapsed":    elapsed_p1,
        "phase1_error":      phase1_error,

        # Feedback
        "feedback_decision": feedback_decision,
        "table_hints":       table_hints,
        "column_hints":      column_hints,
        "filter_hints":      filter_hints,
        "early_sql":         early_sql,
        "feedback_elapsed":  elapsed_fb,
        "feedback_error":    feedback_error,

        # Grounding
        "grounded_tables":       grounded_tables,
        "available_count":       len(available_tables),
        "join_conditions":       join_conditions,
        "join_count":            len(join_conditions),
        "column_context_summary": col_summary,
        "transform_worked":      transform_worked,
        "table_phrase":          (transformed_queries.get("table") or "")[:80],
        "column_phrase":         (transformed_queries.get("column") or "")[:80],
        "grounding_conflict":    grounding_conflict,
        "stale_hint":            stale_hint,
        "grounding_elapsed":     elapsed_gr,
        "grounding_error":       grounding_error,
    }


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _score(result: dict) -> tuple[int, list[str]]:
    """Score grounding quality 0–5. Return (score, flags)."""
    score = 0
    flags = []

    if result["grounded_tables"]:
        score += 2
    else:
        flags.append("NO_TABLES")

    if result["join_count"] >= 1:
        score += 1
    else:
        # Only flag missing joins when query likely needs multiple tables
        if len(result.get("key_entities") or []) > 1 or result.get("complexity") == "complex":
            flags.append("NO_JOINS")

    col_counts = result.get("column_context_summary") or {}
    if any(n > 0 for n in col_counts.values()):
        score += 1
    else:
        flags.append("NO_COLUMN_CONTEXT")

    if result["transform_worked"]:
        score += 1
    else:
        flags.append("TRANSFORM_FALLBACK")

    if result.get("stale_hint"):
        flags.append("STALE_RAISED")
    if result.get("grounding_conflict"):
        flags.append("CONFLICT_RAISED")
    if result.get("grounding_error"):
        flags.append("ERROR")
    if result.get("feedback_error"):
        flags.append("FEEDBACK_ERROR")
    if result.get("phase1_error"):
        flags.append("PHASE1_ERROR")

    return score, flags


def _status(score: int, flags: list[str]) -> str:
    if "NO_TABLES" in flags or "ERROR" in flags:
        return "FAIL"
    if score >= 4:
        return "GOOD"
    return "PARTIAL"


# ---------------------------------------------------------------------------
# Markdown report writer
# ---------------------------------------------------------------------------

def _save_results_md(rows: list[dict]) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    good    = sum(1 for r in rows if r["status"] == "GOOD")
    partial = sum(1 for r in rows if r["status"] == "PARTIAL")
    fail    = sum(1 for r in rows if r["status"] == "FAIL")
    total_elapsed = sum(r["result"].get("grounding_elapsed", 0) for r in rows)

    lines = [
        "# Jeff 20 Queries — Grounding Pipeline Test Results",
        "",
        f"**Company:** {COMPANY_CODE} | **Connection:** {CONNECTION_ID} | **Qdrant:** {QDRANT_URL}",
        "",
        "## Summary",
        "",
        "| ✅ GOOD | ⚠️ PARTIAL | ❌ FAIL | Total | Grounding time |",
        "|---|---|---|---|---|",
        f"| {good} | {partial} | {fail} | {len(rows)} | {round(total_elapsed,1)}s total |",
        "",
        "## Scoring Rubric",
        "",
        "| Points | Criterion |",
        "|---|---|",
        "| +2 | `grounded_tables` non-empty |",
        "| +1 | `join_conditions` non-empty |",
        "| +1 | `column_context` has ≥1 column per table |",
        "| +1 | `transform_query_for_retrieval` produced type-specific phrases |",
        "| GOOD | score ≥ 4 and no NO_TABLES |",
        "| PARTIAL | score 2–3 |",
        "| FAIL | NO_TABLES or ERROR |",
        "",
        "## Pipeline: phase1 → feedback → grounding",
        "",
        "Each query runs the real node chain — hints come from live `feedback_node` output,",
        "not hardcoded. This mirrors exactly how the supervisor graph executes.",
        "",
        "---",
        "",
        "## Per-Query Results",
        "",
    ]

    for r in rows:
        res = r["result"]
        sym = {"GOOD": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[r["status"]]
        lines.append(f"### Q{r['qnum']:03d} {sym} — {r['query']}")
        lines.append("")
        lines.append("| Field | Value |")
        lines.append("|---|---|")
        lines.append(f"| Category | `{r['category']}` |")
        lines.append(f"| Score | {r['score']}/5 |")
        lines.append(f"| Flags | {', '.join(r['flags']) or 'none'} |")
        lines.append("")
        lines.append("**Phase 1 — Breakdown**")
        lines.append("")
        lines.append("| Field | Value |")
        lines.append("|---|---|")
        lines.append(f"| Key entities | `{res['key_entities']}` |")
        lines.append(f"| Metric | `{res['metric'][:60]}` |")
        lines.append(f"| Complexity | `{res['complexity']}` |")
        lines.append(f"| Elapsed | {res['phase1_elapsed']}s |")
        if res.get("phase1_error"):
            lines.append(f"| ❌ Error | `{res['phase1_error']}` |")
        lines.append("")
        lines.append("**Feedback Node**")
        lines.append("")
        lines.append("| Field | Value |")
        lines.append("|---|---|")
        lines.append(f"| Decision | `{res['feedback_decision']}` |")
        lines.append(f"| Table hints | `{res['table_hints']}` |")
        lines.append(f"| Column hints | `{res['column_hints'][:4]}` |")
        lines.append(f"| Filter hints | `{res['filter_hints'][:3]}` |")
        lines.append(f"| Early SQL (skip grounding) | {res['early_sql']} |")
        lines.append(f"| Elapsed | {res['feedback_elapsed']}s |")
        if res.get("feedback_error"):
            lines.append(f"| ❌ Error | `{res['feedback_error']}` |")
        lines.append("")
        lines.append("**Grounding Node (5-step)**")
        lines.append("")
        lines.append("| Field | Value |")
        lines.append("|---|---|")
        lines.append(f"| Step 1 hints seeded | {len(res['table_hints'])} table(s): `{res['table_hints']}` |")
        lines.append(f"| Step 2 grounded tables | `{res['grounded_tables'][:5]}` |")
        lines.append(f"| Available tables (DB) | {res['available_count']} |")
        lines.append(f"| Step 3 join conditions | {res['join_count']} |")
        if res['join_conditions']:
            sample = res['join_conditions'][:2]
            lines.append(f"| Join sample | `{sample}` |")
        lines.append(f"| Step 4 column context | `{res['column_context_summary']}` |")
        lines.append(f"| Step 5 stale raised | {bool(res.get('stale_hint'))} |")
        lines.append(f"| Step 5 conflict raised | {bool(res.get('grounding_conflict'))} |")
        if res.get("stale_hint"):
            lines.append(f"| Stale detail | `{res['stale_hint']}` |")
        if res.get("grounding_conflict"):
            lines.append(f"| Conflict detail | `{res['grounding_conflict']}` |")
        lines.append(f"| Transform worked | {res['transform_worked']} |")
        if res['transform_worked']:
            lines.append(f"| Table phrase | `{res['table_phrase']}` |")
            lines.append(f"| Column phrase | `{res['column_phrase']}` |")
        lines.append(f"| Elapsed | {res['grounding_elapsed']}s |")
        if res.get("grounding_error"):
            lines.append(f"| ❌ Error | `{res['grounding_error']}` |")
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
async def test_grounding_pipeline(qnum: int, category: str, query: str):
    """phase1 → feedback → grounding must resolve ≥1 real table for each Jeff query."""
    t0 = time.monotonic()
    try:
        result = await _run_grounding_pipeline(query, COMPANY_CODE, CONNECTION_ID)
    except Exception as e:
        result = {
            "key_entities": [], "metric": "", "complexity": "",
            "phase1_elapsed": 0, "phase1_error": str(e)[:120],
            "feedback_decision": "no_match", "table_hints": [], "column_hints": [],
            "filter_hints": [], "early_sql": False, "feedback_elapsed": 0, "feedback_error": None,
            "grounded_tables": [], "available_count": 0, "join_conditions": [],
            "join_count": 0, "column_context_summary": {}, "transform_worked": False,
            "table_phrase": "", "column_phrase": "", "grounding_conflict": None,
            "stale_hint": None, "grounding_elapsed": 0, "grounding_error": str(e)[:120],
        }

    elapsed = round(time.monotonic() - t0, 1)
    score, flags = _score(result)
    status = _status(score, flags)
    sym = {"GOOD": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[status]

    _all_rows.append({
        "qnum": qnum, "category": category, "query": query,
        "result": result, "score": score, "flags": flags,
        "status": status, "elapsed": elapsed,
    })

    print(f"\nQ{qnum:03d} {sym} [{elapsed}s] score={score}/5 flags={flags or 'none'}")
    print(f"       Phase1  entities={result['key_entities']} complexity={result['complexity']}")
    print(f"       Feedback decision={result['feedback_decision']}  "
          f"table_hints={result['table_hints']}  column_hints={result['column_hints'][:3]}")
    print(f"       Grounding tables={result['grounded_tables'][:4]}  "
          f"joins={result['join_count']}  cols={result['column_context_summary']}")
    print(f"       transform={'✅' if result['transform_worked'] else '⚠️ fallback'}")
    if result.get("stale_hint"):
        print(f"       ⚠️  STALE: {result['stale_hint']}")
    if result.get("grounding_conflict"):
        print(f"       ⚠️  CONFLICT: {result['grounding_conflict']}")
    if result.get("grounding_error"):
        print(f"       ❌  ERROR: {result['grounding_error']}")

    assert result["grounded_tables"], (
        f"Q{qnum:03d}: grounding resolved no tables for '{query}' "
        f"(feedback_decision={result['feedback_decision']}, "
        f"table_hints={result['table_hints']}, "
        f"available_count={result['available_count']})"
    )


# ---------------------------------------------------------------------------
# Standalone script entry point
# ---------------------------------------------------------------------------

async def _run_standalone():
    rows = []
    print("=" * 75)
    print("GROUNDING PIPELINE TEST — Jeff 20 Maven Queries")
    print(f"Company: {COMPANY_CODE} | Connection: {CONNECTION_ID} | Qdrant: {QDRANT_URL}")
    print("Chain: phase1_breakdown → feedback_node → grounding_node")
    print("=" * 75)
    good = fail = 0
    for qnum, category, query in JEFF_QUERIES:
        t0 = time.monotonic()
        try:
            result  = await _run_grounding_pipeline(query, COMPANY_CODE, CONNECTION_ID)
            elapsed = round(time.monotonic() - t0, 1)
            score, flags = _score(result)
            status = _status(score, flags)
            sym = {"GOOD": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[status]
            if status == "GOOD": good += 1
            else: fail += 1
            rows.append({
                "qnum": qnum, "category": category, "query": query,
                "result": result, "score": score, "flags": flags,
                "status": status, "elapsed": elapsed,
            })
            print(f"Q{qnum:03d} {sym} [{elapsed}s] score={score}/5 | {query[:60]}")
            print(f"      entities={result['key_entities']}  "
                  f"feedback={result['feedback_decision']}  "
                  f"table_hints={result['table_hints']}")
            print(f"      grounded={result['grounded_tables'][:3]}  "
                  f"joins={result['join_count']}  "
                  f"cols={result['column_context_summary']}")
            print(f"      transform={'✅' if result['transform_worked'] else '⚠️ fallback'}  "
                  f"flags={flags or 'none'}")
            if result.get("stale_hint"):
                print(f"      ⚠️  STALE: {result['stale_hint']}")
            if result.get("grounding_conflict"):
                print(f"      ⚠️  CONFLICT: {result['grounding_conflict']}")
        except Exception as e:
            fail += 1
            elapsed = round(time.monotonic() - t0, 1)
            rows.append({
                "qnum": qnum, "category": category, "query": query,
                "result": {"grounded_tables": [], "available_count": 0, "join_count": 0,
                           "column_context_summary": {}, "transform_worked": False,
                           "table_phrase": "", "column_phrase": "", "grounding_conflict": None,
                           "stale_hint": None, "grounding_elapsed": elapsed, "grounding_error": str(e),
                           "key_entities": [], "metric": "", "complexity": "",
                           "phase1_elapsed": 0, "phase1_error": None, "feedback_decision": "no_match",
                           "table_hints": [], "column_hints": [], "filter_hints": [],
                           "early_sql": False, "feedback_elapsed": 0, "feedback_error": None,
                           "join_conditions": []},
                "score": 0, "flags": ["ERROR"],
                "status": "FAIL", "elapsed": elapsed,
            })
            print(f"Q{qnum:03d} ❌ ERROR [{elapsed}s]: {e}")
        print()

    print("=" * 75)
    print(f"FINAL: ✅ {good}/20  ❌ {fail}/20")
    print("=" * 75)
    _save_results_md(rows)


if __name__ == "__main__":
    asyncio.run(_run_standalone())
