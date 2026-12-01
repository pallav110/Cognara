# PROACTIVE AI QA & Developer Explorer Guide

**Purpose**: Live data flow tracing — see exactly what happens when you connect a DB and ask questions, with tech stack labeled at every step.

**Last updated**: 2026-10-14
**Usage**: Follow the end-to-end flow below. At each arrow (→), you'll find the exact file, function, and technology responsible.

---

## 🏁 Getting Started: Trace Your Own Question

### 1. Set up a connection first

```text
Step 1: Add a database connection
  ↓
POST /connections/  (multipart/form-data)
  Fields: name, type (postgresql/mysql/mongodb/etc.), connection_config (host, port, dbname, user, password, ssl_mode)
  ↓
Routers: routers/connections.py
  ↓
Tech: FastAPI + SQLAlchemy + Redis cache
  ↓
Result: connection_id (e.g., "conn_abc123") + company_code scoping
```

**Try it yourself**:
```bash
curl -X POST http://localhost:8002/connections/ \
  -F "name=my_db" \
  -F "type=postgresql" \
  -F "connection_config='{\"host\":\"localhost\",\"port=5432,\"dbname\":\"sales\",\"user\":\"postgres\",\"password\":\"pass\"}'"
```

---

### 2. Send a chat question

```text
Step 2: Ask a question about your connected DB
  ↓
POST /chat/stream  (multipart/form-data)
  Fields:
    - question: "Show me sales by region for 2024"
    - connection_id: "conn_abc123"  ← from Step 1
    - session_id: (optional, auto-created if omitted)
    - files: (optional uploads for document branch)
  ↓
Router: proactive_engine/api.py → chat_stream()
  ↓
Tech: FastAPI CORS + multipart parsing + Redis session cache
  ↓
Result: SSE stream begins immediately
```

**Try it yourself**:
```bash
curl -X POST http://localhost:8002/chat/stream \
  -H "Content-Type: multipart/form-data" \
  -F "question=Show%20me%20sales%20by%20region%20for%202024" \
  -F "connection_id=conn_abc123"
```

**What you'll see**: Server-sent events streaming in real-time:
- `session_event` ← session bind confirmed
- `thinking_event` ← "Analyzing question..." 
- `token_event` ← typewriter-effect tokens: "Analyzing" → "Retrieving" → "Building SQL..."
- `answer_block` ← final answer with SQL and citations
- `complete_event` ← "✅ Query complete"

---

### 3. Watch the data flow — step by step

#### ▶ Step 3: Session bind + source expansion

```text
POST /chat/stream → bind_or_create_session(db, user, connection_id, group_id)
  ↓
list_sources(db, user, session) ← KEY: sources resolved from session bind
  ↓
KnowledgeSource list returned:
  ├─ KIND_DATABASE: your connection (conn_abc123)
  ├─ KIND_DOCUMENT: (none unless files uploaded)
  └─ KIND_GROUP: (none unless connection group)
  ↓
Group expansion from connection_groups service:
  ├─ member connections (if group)
  ├─ tables per connection (schema cards)
  └─ relatedness scores (relevance of each table/column to question)
  ↓
Tech: SQLAlchemy queries + Redis cache + connection_groups microservice
  ↓
Key files: proactive_engine/api.py, proactive_engine/sources.py, proactive_engine/router.py
```

**What to look for**: Does your connection appear in the KnowledgeSource list? Are there group members shown?

---

#### ▶ Step 4: Routing decision

```text
plan_route(question, sources, ...) → DecisionProvider
  ↓
_usable(sources) → filter to usable sources only
  ↓
_mentioned(question, usable) → match question keywords to sources
  ↓
_heuristic_scores → score each source against question
  ↓
threshold filtering → decide which route:
  ├─ ROUTE_DIRECT: greeting, no usable sources
  ├─ ROUTE_SINGLE: one source selected (most common)
  ├─ ROUTE_MULTI: multiple sources, question may decompose
  └─ ROUTE_CLARIFY: ask user to choose source
  ↓
Heuristic scoring considers:
  - Source readiness (is KB ready? is document indexed?)
  - Question ambiguity
  - KB readiness (governed KB vs MetaKB)
  - Group member status
  ↓
Tech: DecisionProvider heuristics + JEV scoring
  ↓
Key files: proactive_engine/router.py, proactive_engine/engine.py
```

**What to look for**: Which route was taken? ROUTE_SINGLE is most common for single DB questions.

---

#### ▶ Step 5: Single-source execution (ROUTE_SINGLE)

**Database branch (KIND_DATABASE)**:

```text
run_database_branch() → stream_query()
  ↓
LangGraph graph compiled + checkpointer started
  ↓
▶ phase1_breakdown → mini_explainer → supervisor
  │
  ├─ ▶ grounding_node (Qdrant RRF hybrid retrieval)
  │    ↓
  │    • Gemini dense embedding of question
  │    • BM25 sparse retrieval
  │    • RRF fusion:
  │         _RRF_W_TABLE_PHRASE (weight 1.5)
  │         + _RRF_W_COLUMN_PHRASE (weight 1.2)
  │         + _RRF_W_COLUMN_HINT (weight 3.0)
  │    • Commitment solver: solve_commitments()
  │       — picks table set, resolves joins
  │    • KB readiness gate: gate_nlsql_allowed()
  │       — KB ready? → use KB vectors, else fallback
  │    • company_code scoping filter
  │       — ensures tenant isolation
  │
  ├─ ▶ planner (metrics, rules, joins)
  │    ↓
  │    • KB governed graph joins
  │    • MetaKB fallback path (if KB not ready)
  │    • Feedback memory exact-match check
  │
  ├─ ▶ sql_modifier → assemble context → generate SQL
  │
  ├─ ▶ validator → executer → reflector → synthesiser
  │    ↓
  │    • SQL validation + sanitization
  │    • Execution against LIVE DB (PostgreSQL/MySQL)
  │    • Result reflection (row count, execution time)
  │    • Narrative synthesis (natural language explanation)
  │
  └─ ▶ optional simple_nlsql_fallback subgraph
       ↓
       • Catalog-direct SQL (when KB not ready)
       • Spice federation queries
       ↓
Events streamed back via SSE:
  ├─ session_event
  ├─ thinking_event
  ├─ token_event (typewriter)
  ├─ answer_block (with citations ✅)
  └─ complete_event
  ↓
Persist: persist_user_turn() + persist_assistant_turn()
  ↓
LangGraph checkpoint snapshot saved
  ↓
Tech: LangGraph + Qdrant hybrid search + Gemini embeddings + BM25 + RRF
  ↓
Key files: nlsql/graph.py, nlsql/supervisor/grounding_node.py,
  nlsql/supervisor/planner.py, proactive_engine/engine.py,
  proactive_engine/executors.py
```

**What to look for**: 
- Does the SSE show `thinking → researching → building context → writing SQL → checking results`?
- Does `answer_block` include citations (table/column names from KB)?
- Does tenant filtering appear (company_code in Qdrant filters, WHERE clause in SQL)?

---

**Document branch (KIND_DOCUMENT)**:

```text
run_document_branch() → checks source.readiness
  ├─ If INDEXING: returns "still processing" text (no exception leak)
  └─ If READY:
       ↓
_build_document_answer_payload() [routers/connections.py]
  ↓
Ingest service path:
  ├─ chunking.py → enrichment.py → index.py
  └─ Qdrant retrieval (BM25 + Gemini dense)
  ↓
Answer generation with citations
  ↓
SSE stream: document answer events + citations from Qdrant keyword search
  ↓
persist_user_turn() + persist_assistant_turn()
  ↓
Tech: document_intelligence/ pipeline + Qdrant keyword search
  ↓
Key files: document_intelligence/ (40+ files), proactive_engine/api.py
```

**Key difference**: Document branch does NOT use governed KB for enrichment — uses independent document ingestion pipeline.

---

#### ▶ Step 6: Multi-source composition (ROUTE_MULTI)

```text
plan_subtasks(question, plan.targets, decompose, history_hint)
  ↓
run_branch() for each task in parallel
  ├─ Database branch → nlsql.router.stream_query()
  ├─ Document branch → document_intelligence answer path
  └─ Group branch → fan-out per member connection
  ↓
compose_stream() — composition logic (executors.py)
  ├─ Merge analytical blocks from answered branches
  ├─ Add citations from each source
  ├─ Add "Not found in: <source>" notes for empty branches
  └─ Produce combined text response
  ↓
Persist + stream SSE
  ↓
Tech: executors.py + parallel branch execution
  ↓
Key files: proactive_engine/engine.py → _run_multi(),
  proactive_engine/executors.py
```

**What to look for**: If you asked about multiple tables/connections, do you see results from each source with "Not found in:" notes for sources with no evidence?

---

### 4. Check KB integration

```text
Was governed KB used or fallback path taken?
  ↓
Look in SSE events for KB readiness indicators:
  ├─ KB vectors used → grounding node used governed KB
  │    ↓
  │    • Qdrant hybrid search (dense + BM25 → RRF fusion)
  │    • KB tables/columns appear in citations
  │    ↓
  └─ KB not ready → fallback to MetaKB/catalog-direct
       ↓
       • Schema explorer (live warehouse catalog)
       • Evidence SQL generated from catalog
       • Same execute/explain path after evidence SQL produced
  ↓
Tech: gate_nlsql_allowed() in readiness_service
  ↓
Key files: proactive_engine/router.py, knowledge_base/governance/
```

**Question to ask**: "Did my question use the governed KB or fall back to schema explorer?"

---

### 5. Verify tenant isolation

```text
Look for company_code in the flow:
  ↓
Qdrant filters: should include {"company_code": "<your_code>"}
  ↓
SQL generated: should have WHERE company_code = '<your_code>'
  ↓
SSE events: check if company_code is referenced
  ↓
Risk areas (watch for):
  ├─ Hardcoded "MAVEN" in health checks or fallbacks
  ├─ connection_id → RBAC assumption without company_code
  └─ kb_creator._verify_tenant_access() vs grounding node inconsistency
  ↓
Tech: FastAPI middleware + SQLAlchemy filters + company_code propagation
  ↓
Key files: (middleware/ to be created), tenant_middleware.py, grounding_node.py
```

**Question to ask**: "Is my data isolated to my company, or could another tenant's data leak through?"

---

### 6. Observe feedback loops (optional)

```text
After getting an answer, try:
  - Thumbs up/down feedback (emoji in chat UI)
  - "Add to feedback rules" in settings
  ↓
Feedback systems activated:
  ├─ NL→SQL feedback → batch_executor, batch_validator, sql_ranker
  │    ↓ improves future SQL generation
  ├─ KB feedback → HITL queues, review service
  │    ↓ updates governed KB
  └─ Chat feedback → classify → pending admin review
       ↓ terminology/knowledge rules
  ↓
Tech: Redis queues + SQLAlchemy + HITL workflows
  ↓
Key files: knowledge_base/governance/, nlsql/feedback/, proactive_engine/feedback/
```

**Note**: Feedback systems are currently isolated — no cross-talk between NL→SQL feedback and KB feedback.

---

## 🔍 Debugging Checklist

When tracing a question, check these checkpoints:

| Checkpoint | What to Verify | Risk if Failed |
|------------|----------------|----------------|
| **Connection** | `connection_id` valid, credentials correct | No data accessible |
| **Session bind** | `list_sources()` returns your connection | Wrong route taken |
| **Routing** | Correct route (ROUTE_SINGLE/ROUTE_MULTI) for your question | Wrong execution path |
| **KB readiness** | `gate_nlsql_allowed()` decision logged | KB bypassed or unnecessary fallback |
| **Grounding** | Qdrant RRF fusion results appear in citations | Poor answer quality |
| **SQL generation** | SQL has `company_code` filter, correct tables | Wrong data or security leak |
| **Execution** | SQL runs against live DB, returns results | Query failure |
| **SSE streaming** | All 5 event types appear: session, thinking, token, answer_block, complete | Frontend display broken |
| **Tenant isolation** | `company_code` in Qdrant filters + SQL WHERE | Cross-tenant data leakage |
| **Persist** | Turn persisted to DB after completion | Lost conversation history |

---

## 🛠️ How to Explore Live

### Option A: Browser/UI
1. Open the dashboard at `http://localhost:30036` (or `VITE_BACKEND_URL`)
2. Add a connection via Settings → Connections
3. Start a new chat question
4. Watch the SSE stream in the chat interface
5. Use the "View SQL" or "Insights" toggles if available

### Option B: curl / CLI
```bash
# 1. Add connection
curl -X POST http://localhost:8002/connections/ \
  -F "name=test_db" -F "type=postgresql" -F "connection_config='{\"host\":\"localhost\",\"port\":5432,\"dbname\":\"test\",\"user\":\"postgres\",\"password\":\"\"}'"

# 2. Ask question
curl -N -X POST http://localhost:8002/chat/stream \
  -F "question=Show%20me%20tables" -F "connection_id=conn_xyz"

# 3. Watch events stream (keep terminal open)
# Press Ctrl+C to stop
```

### Option C: Code inspection
1. Open `/home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/backend/proactive_engine/api.py`
2. Read `chat_stream()` function — it's the entry point
3. Follow the flow through `router.py` → `engine.py` → `nlsql/graph.py`
4. Check `grounding_node.py` for KB integration logic
5. Look at `executors.py` for multi-source composition

---

## 📊 Quick-Start Code Snippets

### Trace a question with logging

```python
import requests
import json

# Send question and capture full SSE stream
resp = requests.post(
    "http://localhost:8002/chat/stream",
    data={
        "question": "Show me sales by region",
        "connection_id": "conn_abc123",
    },
    stream=True,
)

print("=== SSE STREAM ===")
for line in resp.iter_lines():
    if line:
        decoded = line.decode('utf-8')
        if decoded.startswith('data: '):
            event = json.loads(decoded[6:])
            print(f"{event.get('event_type', '?')}: {json.dumps(event, indent=2)[:200]}")
```

### Check KB readiness before asking

```python
# Check if governed KB is ready for your company_code
import requests

resp = requests.get("http://localhost:8002/health/ready")
data = resp.json()
print(f"Ready: {data.get('ready')}")
print(f"Checks: {data.get('checks')}")
```

---

## 🐛 Known Issues & Quirks (from audit)

| Issue | Where | Impact |
|-------|-------|--------|
| Three competing NL→SQL implementations | routers/, nlsql/ | No shared state, duplicated effort |
| KB fallback paths bypass governed KB | grounding_node.py | Suboptimal grounding when KB ready |
| No clarification sync between engine + branch sessions | engine_memory.py + nlsql/memory.py | Stale state on resume |
| Mixed tenant isolation patterns | throughout codebase | Cross-tenant leakage risk |
| Inconsistent SSE formats | api.py + nlsql/router.py | Frontend complexity |
| Document KB enrichment gap | document_intelligence/ | No KB semantics in doc answers |
| Hardcoded "MAVEN" in health checks | various health endpoints | Tenant isolation bypass |

---

*This guide is based on the 2026-10-14 architectural audit. All code paths verified against the actual codebase.*