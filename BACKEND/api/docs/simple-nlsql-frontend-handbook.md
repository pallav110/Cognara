# Simple NL-SQL — Frontend Integration Handbook

How to integrate the chat UI with `POST /simple-nl-sql/stream`.

This endpoint uses the **same SSE event vocabulary as the NL-SQL chat path** (`POST /new-nl-sql/stream`) for progress, reasoning, and the terminal answer — plus a small set of schema-explorer progress events. Reuse the existing Ask Data stream handler wherever possible.

> **Note:** `POST /connections/query/stream` is the **legacy** LangChain agent (`ai_engine.py`). The current NL-SQL rewrite — and the baseline for this doc — is `POST /new-nl-sql/stream` (`nlsql/router.py`).

**Companion docs**

| Doc | Use for |
|---|---|
| [answer-presentation-frontend-handbook.md](answer-presentation-frontend-handbook.md) | Caption vs table vs chart layout, cell formatting, follow-ups in `content` |
| [grounding-table-ambiguity-frontend-handbook.md](grounding-table-ambiguity-frontend-handbook.md) | `/new-nl-sql/stream` interrupt / clarification / resume patterns |
| [nlsql-sse-agentstep-alignment.md](nlsql-sse-agentstep-alignment.md) | Why `final_answer` is shaped as `AgentStep`, dual-key aliases |

---

## 1. Scope

| In scope | Out of scope (for now) |
|---|---|
| Live SSE stream for a single user question | Building a new chat page |
| Progress stepper (`thinking` / `node_complete`) | Separate chip UI for `follow_ups` (array is always empty; follow-ups live in `content`) |
| Deep reasoning panel (`reasoning_start` / `reasoning_token`) | `available_filters` population (always `[]`) |
| Caption + chart/table from `final_answer` | Replay / history message shape changes |
| Session binding via `session_id` | |

**Status:** Beta. Backend is behind env flags. SQL quality is still being hardened; the **stream contract** is stable and aligned with `/new-nl-sql/stream`.

---

## 2. Endpoint

| | |
|---|---|
| **Method** | `POST` |
| **Path** | `/simple-nl-sql/stream` |
| **Auth** | Same as production chat (Bearer / session cookie — whatever the app already sends) |
| **Response** | `text/event-stream` |

### Enablement (backend / DevOps)

The route returns **404** unless:

```bash
SIMPLE_NLSQL_ENABLED=true
```

Optional connection gate:

```bash
SIMPLE_NLSQL_CONNECTION_ALLOWLIST=242,123   # empty = all connections allowed
```

Reasoning stream (on by default):

```bash
SIMPLE_NLSQL_STREAM_REASONING=true   # set false to disable reasoning_token events
```

### Request body

```json
{
  "query": "top 5 products by units sold",
  "connection_id": "242",
  "session_id": "5282",
  "resume_answer": null,
  "sql_only": false,
  "run_sql": null
}
```

| Field | Required | Notes |
|---|---|---|
| `query` | Yes | Non-empty string. User question for a fresh turn. |
| `connection_id` | Yes for data queries | Stringified DB connection id. |
| `session_id` | No | Existing `chat_sessions.id`. Omit on first message; bind from first terminal event. |
| `resume_answer` | No | Answer to a prior interrupt. Send the user's choice (string) or `"skip"`. |
| `sql_only` | No | When `true`, pipeline may stop after SQL validation without executing. |
| `run_sql` | No | Advanced: inject SQL and run validator/executer path. |

### Request headers

Send the same user-time headers production chat uses:

| Header | Purpose |
|---|---|
| `X-User-Timezone` | User timezone (default `UTC`) |
| `X-User-Localtime` | User local timestamp string |
| `X-User-Offset-Minutes` | Optional; used elsewhere in the platform |

### Stream transport

- Each event is one SSE line: `data: {json}\n\n`
- Heartbeats: `: keep-alive\n\n` (comments; ignore)
- Stream open: `: stream-open\n\n` (comment; ignore)
- Response headers include `X-Accel-Buffering: no`, `Cache-Control: no-cache`, `Connection: keep-alive` — do not buffer client-side.

---

## 3. Event lifecycle (typical data query)

Order is **not strict** across categories, but within a single turn the pattern below is typical:

```text
: stream-open

thinking          →  phase1 / mini_explainer / sql_from_evidence / …
node_complete     →  matching step done

reasoning_start   →  opens a reasoning block (per node + step)
reasoning_token   →  append-only reasoning text (may be many)

schema_*          →  optional explorer progress (safe metadata only)

token             →  caption text (usually one blob near the end)

final_answer      →  terminal AgentStep — bind chart/table/caption here
complete          →  stream terminator — stop loading spinner here
```

**Greeting / social / skip** paths are shorter: `token` → `final_answer` → `complete`.

**Interrupt** path ends with `interrupt_request` (no `final_answer` / `complete`).

**Graph error** may emit `{type:"error"}` and end without `final_answer`.

---

## 4. UI surfaces (what to build)

Three independent surfaces during a turn:

### A. Progress stepper (existing production pattern)

Driven by `thinking` and `node_complete`.

- Show a vertical or accordion list of pipeline phases.
- `thinking.status` = `"running"`; `node_complete.status` = `"done"`.
- Use `title`, `phase`, `icon` for the **step header** (stable label per node).
- `summary` on `node_complete` matches `title` (do not replace the header with body text).
- Expandable body: `reasoning_token` stream and/or `detail` / `message` on `node_complete`.

### B. Reasoning panel (new for simple-nl-sql)

Driven by `reasoning_start` + `reasoning_token`.

- On `reasoning_start`: open (or focus) a reasoning block keyed by `(node, step)`.
- On `reasoning_token`: append `content` to that block (streaming text).
- Multiple blocks may appear in one turn (e.g. `explorer` → `sql_from_evidence` → `reflection`).
- Content is **model reasoning summary text**, not user-facing final copy. Style as secondary / collapsible / monospace optional.
- Reasoning may mention table or column names from schema exploration.

### C. Answer bubble (existing production pattern)

Driven by `token` (optional preview) and **`final_answer`** (authoritative).

See [answer-presentation-frontend-handbook.md](answer-presentation-frontend-handbook.md) for caption + grid + chart rules.

---

## 5. Event reference

All events are JSON objects with a `type` field.

### 5.1 `thinking`

Pipeline step started.

```json
{
  "type": "thinking",
  "node": "sql_from_evidence",
  "message": "Writing SQL from evidence",
  "title": "Writing SQL",
  "phase": "sql_generation",
  "icon": "code",
  "status": "running"
}
```

| Field | Notes |
|---|---|
| `node` | Stable step id (strip `_start` suffix if present in backend names) |
| `phase` | `investigation` \| `sql_generation` \| `synthesis` |
| `icon` | Suggested icon name for the stepper |
| `title` | Human label for the step (header) |
| `message` | Same as `title` while running; long copy lives in `reasoning_token` |

**Node → title mapping (common steps)**

| `node` | `title` | `phase` |
|---|---|---|
| `phase1` | Understanding your question | analysis |
| `mini_explainer` | Reviewing context | investigation |
| `feedback` | Searching tables | investigation |
| `sql_from_evidence` | Writing SQL | sql_generation |
| `validator` | Checking SQL | sql_generation |
| `executer` | Running query | sql_generation |
| `reflection` | Reviewing the result | sql_generation |
| `synthesiser`, `explainer` | Composing the answer | synthesis |

### 5.2 `node_complete`

Pipeline step finished.

```json
{
  "type": "node_complete",
  "node": "sql_from_evidence",
  "summary": "Writing SQL",
  "title": "Writing SQL",
  "detail": "SQL drafted",
  "phase": "sql_generation",
  "status": "done",
  "icon": "check"
}
```

Extra fields from the backend may be merged onto this object (e.g. `retry`, `outcome`, `rows`). Unknown keys can be ignored or shown in a debug tray.

`reflection_decision` completes as `node: "reflection"` with fields like `action`, `reason`, `strategy`.

### 5.3 `reasoning_start`

Opens a new reasoning stream block.

```json
{
  "type": "reasoning_start",
  "node": "explorer",
  "step": "trace"
}
```

| Field | Notes |
|---|---|
| `node` | Which pipeline node produced the reasoning |
| `step` | Sub-phase bucket (see table below) |

**`step` values**

| `step` | Typical `node` values |
|---|---|
| `investigation` | `phase1`, `mini_explainer` |
| `discover` | `explorer` (early schema search phase) |
| `trace` | `explorer` (deep reasoning after reads) |
| `sql_generation` | `sql_from_evidence`, `reflection`, `validator`, `executer` |
| `synthesis` | `explainer`, `synthesiser`, `meta_agent` |

A new `reasoning_start` for the same `(node, step)` after a model call boundary means: continue appending to that block or start a fresh sub-block — either is acceptable; backend resets on each LLM call end.

### 5.4 `reasoning_token`

Append-only reasoning text.

```json
{
  "type": "reasoning_token",
  "node": "explorer",
  "step": "trace",
  "content": "Invoices table has amount and rep FK; ranking by SUM(amount) grouped by rep."
}
```

- `content` is a **delta** (chunk). Concatenate in order per `(node, step)`.
- Not markdown-safe guaranteed; render as plain text.
- Disabled entirely when `SIMPLE_NLSQL_STREAM_REASONING=false`.

### 5.5 Schema explorer events (optional UI)

Safe progress metadata. **No raw DDL, sample values, or hidden table names beyond what the user is already allowed to query.**

| `type` | When | Useful fields |
|---|---|---|
| `schema_snapshot_loading` | Snapshot cache hit/miss | `cache`, `snapshot_id`, `table_count` |
| `schema_snapshot_exporting` | Live export started | `table_count`, `cache` |
| `schema_snapshot_progress` | Export progress | `done`, `total` |
| `schema_explorer_started` | Explorer loop begins | `message`, `snapshot_id` |
| `schema_search_progress` | After search/read pass | `search_calls`, `read_calls`, `model_calls` |
| `schema_relationship_check` | Join validation | `reads`, `relationships`, `rejected_paths` |
| `schema_explorer_completed` | Explorer finished | `outcome`, `duration_ms`, `stats` |
| `schema_explorer_blocked` | Cannot proceed | `reason`, `message` |

If unhandled, these events are harmless to ignore — the stepper still advances via `thinking` / `node_complete`.

### 5.6 `token`

Streaming caption text (preview). Often a **single event** with the full caption near the end.

```json
{
  "type": "token",
  "content": "Here are the **top 5 products** by units sold.\n\nShould I help you with any of these?\n- …"
}
```

- Prefer **`final_answer`** as the source of truth for the saved bubble.
- `content` may include markdown and `**bold**` highlights — see answer presentation handbook.

### 5.7 `final_answer` (terminal bubble)

**Primary event for rendering the answer.** Production `AgentStep` shape.

```json
{
  "type": "final_answer",
  "step": 1,
  "message": "Complete",
  "is_final": true,
  "step_type": "final_answer",
  "phase": "synthesis",
  "status": "done",
  "response_type": "chart",
  "content": "Here are the top 5 products by units sold.",
  "session_id": 5282,
  "message_id": 9041,
  "payload": {
    "content": "Here are the top 5 products by units sold.",
    "response": "Here are the top 5 products by units sold.",
    "response_type": "chart",
    "sql_query": "SELECT …",
    "data": [
      { "product_name": "Widget A", "units_sold": 4820 },
      { "product_name": "Widget B", "units_sold": 3910 }
    ],
    "query_result": [ "…same rows as data…" ],
    "title": "Top 5 Products by Units Sold",
    "chart_title": "Top 5 Products by Units Sold",
    "plot_type": "bar",
    "x_axis": "product_name",
    "y_axis": "units_sold",
    "x_axis_label": "Product Name",
    "y_axis_label": "Units Sold",
    "column_labels": {
      "product_name": "Product Name",
      "units_sold": "Units Sold"
    },
    "columns": ["product_name", "units_sold"],
    "rows_count": 5,
    "available_filters": [],
    "follow_ups": [],
    "session_id": 5282,
    "chart_summary": "Widget A leads.",
    "claim_verification": {},
    "explorer_outcome": "ready_for_sql"
  },
  "pipeline_summary": {
    "tables_used": ["products", "invoice_items"],
    "syntax_valid": true
  }
}
```

**Binding rules**

| Need | Read |
|---|---|
| Layout switch | `payload.response_type` (also top-level `response_type`) |
| Caption | `payload.content` or top-level `content` |
| Table/chart rows | `payload.data` **or** `payload.query_result` (same array) |
| Chart title | `payload.title` **or** `payload.chart_title` |
| Chart type / axes | `plot_type`, `x_axis`, `y_axis`, `x_axis_label`, `y_axis_label` |
| Column headers | `column_labels[key]` with fallback to raw keys |
| SQL accordion | `payload.sql_query` |
| Session persistence | `session_id` on event **and** `payload.session_id` |
| Message persistence | `message_id` |

**`response_type` values:** `answer` | `table` | `chart` | `error`

**Learning turns** (rare): top-level `is_learning: true` plus `payload.is_learning`, `learning_type`, `extracted_rule`.

### 5.8 `complete`

Stream terminator. Stop loading state when this arrives.

```json
{
  "type": "complete",
  "session_id": 5282,
  "message_id": 9041,
  "pipeline_summary": {
    "tables_used": ["products", "invoice_items"],
    "syntax_valid": true
  }
}
```

Always expect `final_answer` **before** `complete` on success paths.

### 5.9 `interrupt_request`

Graph paused for user input. **No `final_answer` / `complete`.**

```json
{
  "type": "interrupt_request",
  "question": "Which breakdown do you want — by region or by product?",
  "interrupt_type": "clarification",
  "source": "mini_explainer",
  "session_id": 5282,
  "original_query": "show me sales",
  "payload": {
    "type": "clarification",
    "question": "…",
    "session_id": 5282,
    "original_query": "show me sales"
  }
}
```

**Resume:** new `POST` with same `session_id`, same or empty `query`, and `resume_answer` set to the user's choice.

### 5.10 `clarification_request`

May appear mid-stream before a formal interrupt. Treat like a soft clarification prompt; fields include `question`, `source`, `session_id`, optional `options`.

### 5.11 `error`

```json
{
  "type": "error",
  "message": "Human-readable failure"
}
```

Show friendly error UI. Stream may end without `final_answer`.

### 5.12 Skip / social shortcuts

| User input | `payload.response_type` | Rows |
|---|---|---|
| `"skip"` or `resume_answer: "skip"` | `answer` | `[]` |
| Social greeting | `answer` | `[]` |

Terminal shape is still `final_answer` + `complete`.

---

## 6. Session & history

| Concern | Behavior |
|---|---|
| New chat | Omit `session_id`; store returned `session_id` from first `final_answer` or `complete` |
| Follow-up question | Send prior `session_id`; backend loads `chat_history` from MySQL |
| Checkpoint thread | Backend uses `thread_id = simple-nlsql:{session_id}` (opaque to FE) |
| Fresh question reset | Backend clears stale SQL/results in checkpoint; FE should not reuse prior turn's chart state |

---

## 7. Differences from `/new-nl-sql/stream`

| Topic | `/new-nl-sql/stream` (current NL-SQL) | `/simple-nl-sql/stream` (experimental) |
|---|---|---|
| Path | `/new-nl-sql/stream` | `/simple-nl-sql/stream` |
| Table grounding | KB + RRF grounding | Schema explorer (grep/read) |
| Reasoning stream | Partial (some agent-core nodes) | `reasoning_start` + `reasoning_token` on explorer, SQL, reflection |
| Explorer events | No | `schema_*` optional events |
| Terminal envelope | `AgentStep` | **Same** (`AgentStep` via shared adapter) |
| Checkpoint thread | `sess_{session_id}` | `simple-nlsql:{session_id}` |
| Feature flag | On when NL-SQL is wired in FE | `SIMPLE_NLSQL_ENABLED` (+ optional connection allowlist) |

**Integration strategy:** Swap the stream URL between `/new-nl-sql/stream` and `/simple-nl-sql/stream` behind a feature flag. Keep one SSE reducer; branch only if you add explorer-specific progress UI.

---

## 8. Edge cases

| Case | Expected UI |
|---|---|
| `content` empty but rows present | Show table/chart anyway; use fallback caption if needed |
| `query_result` empty, not error | Caption explains why; no empty grid |
| `response_type: "chart"` but `plot_type` missing | Fall back to table-only |
| Duplicate `reasoning_token` chunks | Append all; backend may resend summary segments |
| Client disconnect | Backend cancels; no guarantee of terminal event |
| 404 on endpoint | Simple NL-SQL not enabled or connection not on allowlist |
| Maven DB restriction | Special restricted SSE event from shared guard (same as other agents) |

---

## 9. Suggested integration checklist

**Stream plumbing**

- [ ] `POST /simple-nl-sql/stream` with auth + time headers
- [ ] Parse `data: …` lines; ignore `:` comment heartbeats
- [ ] Bind `session_id` from first terminal event
- [ ] Stop spinner on `type === "complete"`

**Progress**

- [ ] Render `thinking` / `node_complete` in existing stepper component

**Reasoning**

- [ ] On `reasoning_start`, open block keyed by `(node, step)`
- [ ] On `reasoning_token`, append `content`
- [ ] Collapse or de-emphasize reasoning when `final_answer` arrives

**Answer**

- [ ] On `final_answer`, render caption from `payload.content`
- [ ] Rows from `payload.data` or `payload.query_result`
- [ ] Chart from `plot_type` + axes + rows
- [ ] SQL in existing accordion from `payload.sql_query`
- [ ] Follow [answer-presentation-frontend-handbook.md](answer-presentation-frontend-handbook.md) for formatting

**Interrupts**

- [ ] Handle `interrupt_request`; resume with `resume_answer` + `session_id`

**Optional**

- [ ] Schema explorer `schema_*` progress sub-step under investigation phase
- [ ] Feature flag to switch between `/new-nl-sql/stream` and `/simple-nl-sql/stream`

---

## 10. Example timeline (one successful chart query)

```text
thinking        phase1          "Analysing your query..."
reasoning_start phase1          investigation
reasoning_token phase1          "User wants a ranking of products by units sold…"
node_complete   phase1

schema_explorer_started
schema_search_progress          { search_calls: 2, read_calls: 3, … }
schema_explorer_completed       { outcome: "ready_for_sql" }

thinking        sql_from_evidence
reasoning_start sql_from_evidence sql_generation
reasoning_token sql_from_evidence "Anchor on invoice_items.qty_ordered…"
node_complete   sql_from_evidence

thinking        validator
node_complete   validator

thinking        executer
node_complete   executer          { rows: 5 }

thinking        reflection
reasoning_start reflection        sql_generation
reasoning_token reflection        "Five rows with non-zero measures; proceed."
node_complete   reflection

thinking        explainer
token                         "Here are the **top 5 products**…"
node_complete   explainer

final_answer                  { response_type: "chart", payload: { data: [...] } }
complete                      { session_id: 5282 }
```

---

## 11. Backend references

| Area | Location |
|---|---|
| NL-SQL router (baseline) | `backend/nlsql/router.py` → `POST /new-nl-sql/stream` |
| Simple NL-SQL router | `backend/simple_nlsql/router.py` → `POST /simple-nl-sql/stream` |
| SSE mapping (simple) | `backend/simple_nlsql/streaming.py` |
| SSE mapping (new-nl-sql) | `backend/nlsql/streaming.py` |
| Terminal adapter | `backend/nlsql/sse_contract.py` |
| Reasoning helpers | `backend/nlsql/agent_core/reasoning.py` |
| Answer layout rules | `docs/answer-presentation-frontend-handbook.md` |

---

*Last updated: 2026-08-28 — baseline comparison is `/new-nl-sql/stream` (not legacy `/connections/query/stream`).*
