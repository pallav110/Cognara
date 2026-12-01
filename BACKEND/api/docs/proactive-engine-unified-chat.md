# Proactive Engine — Unified Chat (`POST /chat/stream`)

One chat flow over **databases**, **connection groups (Spice federation)** and
**documents**. The engine decides which knowledge to use, runs sources in
parallel when a question needs several, and streams one answer made of typed
blocks: **text**, **citation**, **analytical**.

Existing endpoints (`/new-nl-sql/stream`, `/connections/{id}/answer/stream`)
keep working unchanged; they are what the engine calls underneath.

The dashboard composer now calls `POST /chat/stream` (multipart). End-to-end
cases, test results, the frontend/backend journey in plain English, and what
we reused vs wrote while merging live in
[PROACTIVE_ENGINE_COMPLETE_FLOW.md](./PROACTIVE_ENGINE_COMPLETE_FLOW.md).

---

## 1. Backend flow

```text
POST /chat/stream (multipart)
 ├─ bind          → connection_id XOR group_id (same as /new-nl-sql/stream and /chat-sessions)
 ├─ files?        → S3 → doc_intel_ingest on the bound document connector (non-blocking)
 └─ message       → TurnRunner
      0. expand      bound connection → one source
                     bound group      → data members become a Spice/NL-SQL source;
                                        document members become RAG sources
      1. fast path   greeting · no sources · single source · source named in question
                     pending clarification (engine or branch) → resume that branch
      2. memory      recall earlier clarification answers (term overlap, no LLM)
      3. route       DecisionProvider (Jev by default) scores every source + needs_decomposition
                     + ambiguous in ONE call; borderline → lite-LLM tie-break; failure → heuristic
      4. plan        only for 2+ sources AND decomposition → per-source sub-questions (1 LLM call)
      5. execute     single source: live pass-through of the existing engine's stream
                     multi source: branches in parallel (own DB session each, timeout per turn)
                        database  → nlsql.router.stream_query (catalog-direct / KB / graph)
                        group     → same, Spice federation; Spice unhealthy → keyed multi-hop
                        documents → document_intelligence answer path (citations, abstention)
      6. compose     one evidence-bound LLM merge only when 2+ branches answered
      7. persist     user + assistant turn on the bound session; branch turns on hidden
                     per-source branch sessions (history + LangGraph checkpoints)
```

Clarifications are budgeted: the engine asks **at most one** question per turn
and only when the router finds the question genuinely ambiguous, no source
scores above threshold and no remembered answer exists. Otherwise it tries the
best source (or all sources). Every answered clarification is saved to
`engine_memory` and reused on later turns. When every source abstains the
answer is `answer_kind = "not_available"`.

Documents are chat-ready as soon as the deterministic ingest (parse → chunk →
BM25 index) finishes. `background.doc_intel_enrich` (queue `document_summary`)
then adds a summary, topics, entities and glossary used for routing. While a
file is still indexing, questions routed to it get a "still processing" note and
other sources keep answering.

---

## 2. Endpoints

### `POST /chat/stream` — `multipart/form-data`

| Field | Type | Notes |
|---|---|---|
| `message` | string | The user message. May be empty when only uploading files. |
| `session_id` | int | Existing chat session. Omit on the first turn — the response creates one. |
| `session_name` | string | Optional name for a new session. |
| `connection_id` | int | Bind to this connection (database **or** document). XOR `group_id`. |
| `group_id` | int | Bind to this group. Document members become RAG sources; data members stay Spice/NL-SQL. |
| `files` | file[] | `.pdf` `.docx` `.xlsx`, ≤100 MB each. Land on the bound document connector (required). |
| `document_connection_id` | int | When the group has several document connectors, pick which one receives the files. |
| `source_keys` | `"db:12,doc:44"` | Optional: force these sources for this turn (skips routing). |

Same bind as `/new-nl-sql/stream` and `POST /chat-sessions`: exactly one of `connection_id` or
`group_id` on the first turn; later turns can send `session_id` alone. Knowledge is compiled
on connections and groups — the engine does not attach extra sources to a session.

### Session / source inspect

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/chat/sessions` | `{session_name?, connection_id?, group_id?}` | `{id, session_name, connection_id, group_id, sources[]}` |
| GET | `/chat/sessions/{id}/sources` | — | `{session_id, connection_id, group_id, sources[]}` |

`sources[]` item: `{id, key, kind: connection|group|document, name, engine, connection_id, group_id,
readiness: ready|indexing|unavailable, pending_clarification, profile}`. Poll GET sources to show
document indexing progress (`profile.documents[].status`, `enrichment`).

`GET /chat-sessions` hides branch sessions (`parent_session_id`). Group-bound
histories list messages by session (not `connection_id`).

### Frontend handoff

Point the existing chat composer at `POST /chat/stream` instead of `/new-nl-sql/stream`.
Keep sending `connection_id` XOR `group_id` and `session_id` the same way. Mixed
document+DB answers appear as typed `answer_block` events (`text` / `citation` /
`analytical`) plus the current `final_answer` shape. Do not add a per-chat source
picker — grouping connectors is how knowledge is expanded.

---

## 3. SSE events (`data: {json}\n\n`, comments `: keep-alive` every 10 s)

| `type` | When | Payload |
|---|---|---|
| `session` | first frame | `session_id`, `trace_id` |
| `upload_queued` | files were sent | `document_connection_id`, `files[] {filename, job_id, status}` |
| `thinking` / `node_complete` | progress (same shape as `/new-nl-sql/stream`) | `node, title, message, phase, icon, status` |
| `route_decision` | after routing (`ENGINE_EXPOSE_ROUTE_DEBUG=1`) | `route, driver, reason, targets[], decompose, scores{}`, `trace_id` |
| `token` | answer text chunks | `content`, `block_id` (`b_text`) |
| *(pass-through)* | single database source | every existing NL-SQL event (`reasoning_*`, `grounding_complete`, …), `session_id` rewritten to the unified session |
| `answer_block` | before `final_answer`, one per block | see blocks below |
| `interrupt_request` | clarification needed | `interrupt_type` (`engine_clarification` or the NL-SQL type), `question`, `options[]`, `source`, `session_id`, `original_query`, `payload` |
| `final_answer` | terminal | AgentStep shape (`content`, `response_type`, `payload` with `query_result`/`sql_query`/chart fields for the first analytical block), **plus** `answer_kind`, `blocks[]`, `sources[]`, `trace_id`, `message_id`, `session_id` |
| `complete` | stream end (absent after `interrupt_request`) | `session_id`, `message_id`, `trace_id` |
| `error` | failure | `message`, `trace_id` |

`answer_kind`: `text` · `citation` · `analytical` · `mixed` · `clarification` · `not_available`.

### Blocks

```jsonc
{ "block_id": "b_text", "block_type": "text", "content": "Refunds were 4.2% of sales [S1], above the 3% cap in the policy [S2.1]." }

{ "block_id": "b_analytical_0", "block_type": "analytical", "label": "S1",
  "source": {"key": "db:12", "name": "Sales DB", "kind": "connection", "engine": "mysql"},
  "question": "refund rate this quarter",
  "sql": "SELECT ...", "rows": [...], "columns": [...], "column_labels": {...}, "rows_count": 3,
  "chart": {"plot_type": "bar", "x_axis": "month", "y_axis": "refund_rate", "title": "...", "summary": "..."},
  "response_type": "chart" }

{ "block_id": "b_citation_1", "block_type": "citation", "label": "S2",
  "source": {"key": "doc:44", "name": "Refund policy.pdf", "kind": "document", "engine": "document"},
  "citations": [{"citation": "Refund policy.pdf p.3", "page_start": 3, "page_end": 3, "heading": "Limits",
                 "quote": "...", "chunk_id": "...", "score": 7.1, "table_cell_citations": []}] }
```

Inline markers `[S1]`, `[S2.1]` in text map to block `label` (and citation index).

### Clarification round-trip

1. Stream ends with `interrupt_request` (no `complete`).
2. Send the user's reply as the next `POST /chat/stream` with the same `session_id` — no
   `resume_answer` flag needed; the engine knows which source is waiting.
3. For `engine_clarification`, replying with a source name (or `all`) picks the sources.

---

## 4. Configuration (env)

Decision provider — switching Jev → Laya is config only:

| Var | Default | Meaning |
|---|---|---|
| `DECISION_PROVIDER` | `typesafe` | `typesafe`/`jev`, `laya`, `llm`, `off`, or `pkg.module:Class` |
| `DECISION_API_KEY` | — | falls back to `AI_GATEWAY_API_KEY`, `TYPESAFE_API_KEY` |
| `DECISION_API_URL` / `DECISION_MODEL` | provider preset | override endpoint / model id |
| `DECISION_ROUTE_THRESHOLD` | `0.5` | select a source at/above this probability |
| `DECISION_BORDERLINE_MARGIN` | `0.12` | ± band that triggers the LLM tie-break |
| `DECISION_LLM_FALLBACK` | `1` | LLM tie-break / fallback on provider failure |

`DOC_INTEL_DECISION_*` gates in document Q&A read the same `DECISION_API_*` and
`DECISION_MODEL`. A custom provider subclasses
`proactive_engine.decision.base.DecisionProvider` (`available()`, `evaluate(state, questions)`
returning one probability per question) and is selected with `DECISION_PROVIDER=pkg.module:Class`.

Engine: `PROACTIVE_ENGINE_ENABLED`, `ENGINE_OPENAI_API_KEYS` (comma-separated, round-robin),
`ENGINE_LITE_MODEL`, `ENGINE_BRANCH_TIMEOUT_S`, `ENGINE_MAX_PARALLEL_BRANCHES`,
`ENGINE_MAX_SUBQUESTIONS`, `ENGINE_MAX_CLARIFICATIONS_PER_TURN`, `ENGINE_MEMORY_MATCH_THRESHOLD`,
`ENGINE_EXPOSE_ROUTE_DEBUG`, `ENGINE_UPLOAD_MAX_FILES`, `DOC_INTEL_ENRICHMENT_ENABLED`,
`DOC_INTEL_ENRICHMENT_MAX_CHUNKS`, `SPICE_HEALTH_TTL_S`. Full template: `backend/.env.example`.

---

## 5. Server logs

Every stage logs one line on logger `proactive.engine`, correlated by `trace` (also returned as
the `X-Trace-Id` header and in every terminal event):

```bash
docker compose logs -f api | grep 'proactive.engine'
docker compose logs -f api | grep 'trace=<trace_id>'
```

Stages: `request`, `turn_start`, `sources_attached`, `uploads_queued`, `memory_recall`,
`decision_call`, `decision_fallback`, `route`, `plan_decompose`, `plan`, `branch_session_created`,
`federation_mode`, `branch_done`, `compose`, `memory_saved`, `turn_done`, `turn_error`.
Document decisions keep their existing `doc_intel event=decision_*` lines; ingest/enrichment log
`doc_intel event=enrich_*`.

---

## 6. Deploy checklist

1. Apply `migrations/sql/20260924_066_proactive_engine.sql` **before** starting the new build
   (the ORM reads the new `chat_sessions` columns). It is additive and sets `lock_wait_timeout=5`.
2. Add engine/decision vars to the server env file (see `backend/.env.example`).
3. `docker compose -f docker-compose.dev.yml up -d --build spice` then pull/recreate app services.
   The API rewrites the spicepod at startup and after group or grouped-connection changes.
