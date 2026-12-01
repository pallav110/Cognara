# PROACTIVE AI Live Data Flow Explorer

**Last analyzed**: 2026-10-14
**Status**: Complete audit of all data flows, routing, and module connections

---

## 🎯 Initial Setup: Connect a Database

```text
┌─────────────────────────────────────────────────────────────────┐
│  1. User adds connection via Dashboard UI                        │
│      ↓                                                         │
│  2. POST /connections/ → routers/connections.py                 │
│      ← validates credentials → stores connection details        │
│      ← company_code scoping                                    │
│      ← returns connection_id                                   │
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: FastAPI + SQLAlchemy + Redis
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/routers/connections.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/middleware/tenant_middleware.py`
```

---

## 💬 Step 1: Send a Chat Question

```text
┌─────────────────────────────────────────────────────────────────┐
│  3. User types question in chat → POST /chat/stream              │
│      multipart/form-data:                                      │
│      - question: "Show me sales by region"                     │
│      - connection_id: "conn_abc123"                           │
│      - session_id: "sess_def456"                             │
│      - files: (optional uploads)                             │
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: FastAPI CORS + multipart parsing
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/api.py`
```

---

## 🔍 Step 2: Session Bind & Source Expansion

```text
┌─────────────────────────────────────────────────────────────────┐
│  4. bind_or_create_session(db, user, connection_id, group_id)    │
│      ↓                                                         │
│  5. list_sources(db, user, session) ← KEY: sources resolved     │
│     from session bind                                          │
│     ↓                                                          │
│     KnowledgeSource list:                                      │
│     ├─ Database connections (KIND_DATABASE)                    │
│     ├─ Document connections (KIND_DOCUMENT)                    │
│     ├─ Connection groups (KIND_GROUP)                         │
│     └─ Group members with schema cards                         │
│                                                                │
│     Group expansion from connection_groups service:             │
│     ├─ member connections                                      │
│     ├─ tables per connection                                   │
│     ├─ relatedness scores                                      │
│     └─ spice annotations                                       │
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: SQLAlchemy queries + Redis cache + connection_groups service
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/api.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/sources.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/router.py`
```

---

## 🛤️ Step 3: Routing Decision

```text
┌─────────────────────────────────────────────────────────────────┐
│  6. plan_route(question, sources, ...) → DecisionProvider        │
│     ↓                                                           │
│     _usable(sources) → usable sources filter                   │
│     _mentioned(question, usable) → question-source matching    │
│     → _heuristic_scores → threshold filtering                  │
│                                                                │
│     **Routes Produced**:                                       │
│     ├─ ROUTE_DIRECT (greeting, no usable sources)              │
│     ├─ ROUTE_SINGLE (one source selected)                     │
│     ├─ ROUTE_MULTI (multiple sources, may decompose)          │
│     └─ ROUTE_CLARIFY (ask user to choose source)              │
│                                                                │
│     **Heuristic scoring considers**:                          │
│     - Source readiness                                         │
│     - Question ambiguity                                       │
│     - KB readiness (governed KB vs MetaKB)                     │
│     - Group member status                                      │
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: DecisionProvider heuristics + JEV scoring
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/router.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/engine.py`
```

---

## 🗄️ Step 4: Single-Source Execution Path

### A. Database Branch (KIND_DATABASE / KIND_GROUP)

```text
┌─────────────────────────────────────────────────────────────────┐
│  7. run_database_branch() → stream_query()                      │
│     ↓                                                           │
│  8. LangGraph graph compiled + checkpointer started             │
│     ↓                                                           │
│     ▶️ phase1_breakdown → mini_explainer → supervisor           │
│     ├─ ▶️ grounding_node (Qdrant RRF hybrid retrieval)         │
│     │    • Gemini dense embedding → Qdrant vector search      │
│     │    • BM25 sparse retrieval                              │
│     │    • RRF fusion: _RRF_W_TABLE_PHRASE (1.5)              │
│     │         + _RRF_W_COLUMN_PHRASE (1.2) + _RRF_W_COLUMN_HINT (3.0) │
│     │    • Commitment solver: solve_commitments()             │
│     │    • KB readiness gate: gate_nlsql_allowed()            │
│     │    • company_code scoping filter                       │
│     ├─ ▶️ planner (metrics, rules, joins)                     │
│     │    • KB governed graph joins                            │
│     │    • MetaKB fallback path                              │
│     │    • Feedback memory exact-match check                 │
│     ├─ ▶️ sql_modifier → assemble context → generate SQL       │
│     ├─ ▶️ validator → executer → reflector → synthesiser      │
│     └─ ▶️ optional simple_nlsql_fallback subgraph             │
│           • Catalog-direct SQL (when KB not ready)            │
│           • Spice federation                                  │
│     ↓                                                           │
│  9. Events streamed back via SSE                                  │
│     ├─ session_event                                           │
│     ├─ thinking_event                                          │
│     ├─ token_event (typewriter effect)                       │
│     ├─ answer_block (with citations)                         │
│     └─ complete_event                                          │
│                                                                │
│ 10. Results persisted via persist_user_turn() + persist_assistant_turn()│
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: LangGraph + Qdrant hybrid search + Gemini embeddings + BM25
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/nlsql/graph.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/nlsql/supervisor/grounding_node.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/engine.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/executors.py`
```

### B. Document Branch (KIND_DOCUMENT)

```text
┌─────────────────────────────────────────────────────────────────┐
│  7. run_document_branch() → checks source.readiness             │
│     ├─ If INDEXING: returns "still processing" pending text    │
│     └─ If READY:                                           │
│       8. _build_document_answer_payload()                        │
│       9. Ingest service path:                                 │
│          ├─ chunking.py → enrichment.py → index.py              │
│          └─ Qdrant retrieval (BM25 + Gemini dense)              │
│      10. answer generation with citations                      │
│      11. SSE stream:                                          │
│      12. persist_user_turn() + persist_assistant_turn()        │
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: document_intelligence/ pipeline + Qdrant keyword search
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/document_intelligence/`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/api.py`
```

---

## 🔀 Step 5: Multi-Source Composition

```text
┌─────────────────────────────────────────────────────────────────┐
│  13. plan_subtasks(question, plan.targets, decompose)            │
│  14. run_branch() for each task in parallel                      │
│     ├─ Database branch → nlsql.router.stream_query()            │
│     ├─ Document branch → document_intelligence answer path      │
│     └─ Group branch → fan-out per member                       │
│                                                                │
│  15. compose_stream() — Composition Logic:                       │
│     ├─ Merge analytical blocks from answered branches          │
│     ├─ Add citations from each source                          │
│     ├─ Add "Not found in: <source>" for empty branches         │
│     └─ Produce combined text response                          │
└─────────────────────────────────────────────────────────────────┘

**Tech Stack**: executors.py + parallel branch execution
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/engine.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/executors.py`
```

---

## 📚 Step 6: Knowledge Base Integration

```text
POST /kb/runs → kb_build Celery workers
  → Agent 0: capability detector → Agent 1: table parsing → Agent 2: column analysis
  → Agent 3: relationship identification
  → Parallel: Agents 4-9 (constraints, metrics, derived logic, business rules...)
  → Agent 10: KPIs → Agent 12: validation/persistence
  → Publish → vector outbox → Qdrant (hybrid dense + BM25 → RRF fusion)

**KB → NL→SQL Grounding Node**:
1. KBAdapter().get_tables(query, company_code, connection_id) → Qdrant
2. transform_query_for_retrieval(query) → table_phrase, column_phrase transforms
3. RRF fusion with weights
4. solve_commitments() with requirement slots
5. Build compatibility projections from governed graph joins

**Critical Gap**: Fallback paths bypass KB entirely
- catalog-direct SQL
- Spice federation  
- simple_nlsql_fallback

**gate_nlsql_allowed()** in readiness_service controls KB vs fallback path.

**Tech Stack**: Celery + Qdrant + RRF fusion + Gemini embeddings
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/knowledge_base/orchestrator/`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/nlsql/supervisor/grounding_node.py`
```

---

## 🏷️ Step 7: Tenant Isolation (Critical Security Layer)

```text
✅ Correct pattern: user.company_code from auth middleware
❌ Hardcoded "MAVEN" in some health checks
❌ connection_id → RBAC assumption without company_code

**Risk**: Cross-tenant data leakage in fallback paths

**Tech Stack**: FastAPI middleware + SQLAlchemy filters
**To Do**: Centralized tenant context middleware
```

---

## 📡 Step 8: Streaming SSE Format

```text
Different SSE schemas by endpoint:
- /new-nl-sql/stream → nlsql.sse_contract (session, thinking, token, answer_block, complete)
- /chat/stream → proactive_engine.sse (different field names/structure)
- /dashboards/{id}/assist/stream → reuses NL→SQL format

**Impact**: Frontend must handle multiple SSE schemas

**Tech Stack**: Server-Sent Events + FastAPI streaming
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/api.py`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/nlsql/router.py`
```

---

## 🔄 Step 9: Feedback Systems (Fragmented)

```text
NL→SQL Feedback → improves SQL generation
KB Feedback → updates governed KB
Proactive Engine Feedback → general purpose
Chat feedback → corrections → admin review

**Disconnections**:
- NL→SQL feedback doesn't update governed KB
- KB feedback doesn't influence NL→SQL grounding thresholds
- No unified feedback scoring system
- Proactive engine memory separate from branch session memories

**Tech Stack**: Redis queues + SQLAlchemy + HITL workflows
**Key Files**: 
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/knowledge_base/governance/`
- `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/nlsql/feedback/`
```

---

## 📊 Step 10: Health Checks (Fragmented)

```text
Scattered endpoints:
- /health/live
- /health/ready (checks Redis, Qdrant, DB — KB health NOT exposed)
- /health/redis
- /health/cache-stats
- /health/db-documents

**Missing**: Unified health aggregation
**Tech Stack**: FastAPI + health check dependencies
```

---

## 🧭 Complete End-to-End Flow Summary

```text
User Question
    ↓
POST /chat/stream (multipart)
    ↓
bind_or_create_session + list_sources
    ↓
plan_route → routing decision (ROUTE_SINGLE / ROUTE_MULTI / ROUTE_CLARIFY)
    ↓
┌────────────────┐                    ┌─────────────────┐
│ Single source  │                    │ Multi-source    │
│ (KIND_DATABASE)│                    │ (ROUTE_MULTI)   │
│    ↓             │                    │      ↓          │
│ stream_query() │                    │ plan_subtasks() │
│ LangGraph graph│                    │   run_branch()  │
│ (phase1→grounding→planner→SQL)│      │   per source   │
│    ↓             │                    │      ↓          │
│ SSE events     │                    │ compose_stream()│
│ persist turn   │                    │   merge blocks  │
└────────────────┘                    └─────────────────┘
    ↓                                          ↓
Document branch (KIND_DOCUMENT)         Persist + stream SSE
    ↓                                          ↓
_build_document_answer_payload()     ↓
Qdrant keyword retrieval             Answer with citations
    ↓                                          ↓
SSE events                             persist turn
```

**Full Tech Stack Mapping**:

| Component | Tech Stack | Key Files |
|-----------|------------|-----------|
| API Layer | FastAPI + CORS + multipart | main.py, api.py |
| Routing | DecisionProvider + heuristics | router.py, engine.py |
| NL→SQL | LangGraph supervisor + nodes | nlsql/graph.py, supervisor/ |
| Grounding | Qdrant hybrid (Gemini + BM25) + RRF | grounding_node.py, qdrant_kb_store.py |
| SQL Execution | SQLAlchemy + live DB | executer.py, validator.py |
| KB Build | Celery workers | knowledge_base/orchestrator/ |
| Document RAG | document_intelligence pipeline | document_intelligence/ |
| Streaming | SSE with typed events | sse_contract.py |
| Feedback | Redis queues + HITL | feedback_sql/, governance/ |
| State | Redis + LangGraph checkpoints + memory.py | proactive_engine/memory.py, nlsql/agent_core/memory |
| Tenant | Company_code middleware | tenant_middleware.py |
| DBs | PostgreSQL + MySQL + SQLite (DuckDB for files) | connections.py |
| Caching | Redis (cache decorator) | cache.py |
| Orchestration | Celery + RabbitMQ | celery_worker.py |

---

## 🚀 Quick Start: Trace Your Own Question

**To trace a question through the system**:

1. Find your connection: Check `connections` table → get `connection_id`
2. Send a question: `POST /chat/stream` with `connection_id` and `question`
3. Watch the flow: Check SSE events — will see `session → thinking → token → answer_block`
4. Check which path was taken:
   - Database → LangGraph graph (check `nlsql/graph.py` execution)
   - Document → `document_intelligence/answer path`
   - Group → fan-out per member connection
5. Observe KB usage:
   - If governed KB ready → grounding node uses KB vectors
   - If KB not ready → fallback to MetaKB/catalog-direct
6. See tenant filtering:
   - `company_code` should appear in Qdrant filters and SQL WHERE clauses

---

## 🔧 Key Integration Points (Where Modules Connect/Disconnect)

| Integration Point | Status | Risk Level | Notes |
|-------------------|--------|------------|-------|
| Session bind → list_sources | Connected | Low | Working correctly |
| Routing → execution | ⚠️ Three competing implementations | High | No shared state |
| KB → grounding node | ⚠️ Complex fallback logic | High | Unclear KB readiness contract |
| Document → KB | ❌ Intentional separation | Medium | No enrichment path |
| Engine memory ↔ Branch sessions | ❌ No sync mechanism | Medium | Independent rebuild |
| Tenant context | ⚠️ Mixed patterns | **Critical** | Leakage risk in fallbacks |
| SSE format | ❌ Inconsistent | Medium | Frontend handles multiple schemas |
| Feedback systems | ❌ Isolated | Medium | No cross-talk |
| Health checks | ❌ Fragmented | Medium | KB health not exposed |
| RIE integration | ❌ Zero connection points | High | Cannot leverage governance |

---

*Generated from architectural audit 2026-10-14*
