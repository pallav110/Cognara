# NL-SQL SSE → production AgentStep alignment

| | |
|---|---|
| **Status** | Implementation-ready. Do not start coding until this is confirmed. |
| **Date** | 2026-08-28 |
| **Trigger** | Production chat UI (`/connections/query/stream` / `AgentStep`) cannot render charts/tables from `POST /new-nl-sql/stream` (and the same envelope on `POST /simple-nl-sql/stream`). |
| **Evidence** | `backend/nlsql/streaming.py` terminal yield; `backend/schemas.py` `AgentStep`; `backend/routers/ai_engine.py` / `backend/services/query_memory_cache.py` terminal yield; `backend/nlsql/router.py` skip/social streams. |
| **Scope** | SSE envelope + payload aliases + skip/social terminal shape. Optional: simple-nl-sql checkpoint reset. Do **not** change `ai_engine.py`, `get_llm()`, graph nodes, or SQL generation. |

The conversation-history write-up is **correct**. The frontend break is **not** history — it is the terminal SSE envelope. This doc is the build plan.

---

## 0. Verdict

**The diagnosis is valid. Implement it.**

History (MySQL `chat_messages` + LangGraph checkpoint under `sess_{id}`) works as described. `load_chat_history()`, `prior_sql`, `pending_open_question`, and the fresh-query reset in `nlsql/router.py` are real. Resume-without-interrupt is already downgraded to a fresh query.

What the current frontend cannot consume is the **terminal event shape**. Production chat was built on `schemas.AgentStep(...).model_dump_json()` from `/connections/query/stream`. `/new-nl-sql/stream` emits a custom `{type, step_id, payload.query_result, payload.chart_title}` dict. Charts/tables never bind because the FE looks for `payload.data` / `payload.title` on an `AgentStep` object, not `query_result` / `chart_title` on a typed envelope.

Three corrections to the original write-up (do not skip these in the patch):

| Claim in the write-up | What the code actually does | Implication |
|---|---|---|
| Emit `AgentStep(...).model_dump_json()` instead of the custom dict | `AgentStep` (`schemas.py:2742`) has **no** `type`, `message_id`, or `session_id` fields. Pydantic will drop extras. Production chart path puts `session_id` **inside `payload`**. | Dump `AgentStep`, then merge `type` / `message_id` / `session_id` onto the JSON. Put `session_id` in payload as well. |
| Top-level `response_type` + `content` always present in production | Chart success in `ai_engine.py` (~4173) puts them **only in payload**. Conversational fast-path and `query_memory_cache.py` (~483) also set top-level fields. | Emit **both**. Safe union of the two production variants. |
| Keep `type: "final_answer"` optional | `nlsql/tests/test_streaming_learning.py` finds the terminal event with `e.get("type") == "final_answer"`. `docs/answer-presentation-frontend-handbook.md` documents the same. | **Keep `type`.** Dual-key the payload (`data` **and** `query_result`, `title` **and** `chart_title`). |

Do **not** call `generate_filters_for_chart()` in this work. That is an extra LLM round-trip. Empty `available_filters: []` is what the write-up asked for.

Do **not** edit `ai_engine.py` in this pass. Shared adapter first; production can adopt it later.

---

## 1. What is true today (verified)

### 1.1 Two history layers

```text
Frontend session_id (optional integer chat_sessions.id)
        ↓
ensure_session()          → create or reuse chat_sessions row
        ↓
load_chat_history()       → chat_messages → graph-friendly list
        ↓
Fresh query only: persist_user_turn()
        ↓
Graph runs with chat_history in state
        ↓
End of stream: persist_assistant_turn() + turn_artifact in thought_process
```

Request body (both `/new-nl-sql/stream` and `/simple-nl-sql/stream`):

```json
{
  "query": "...",
  "connection_id": "242",
  "session_id": "5278",
  "resume_answer": null
}
```

- Missing/invalid `session_id` → backend creates a session and must return the new id on every terminal path.
- Checkpoint key for `/new-nl-sql/stream`: `thread_id = sess_{db_session_id}`.
- Checkpoint key for `/simple-nl-sql/stream`: `thread_id = simple-nlsql:{db_session_id}`.
- No pending interrupt → `resume_answer` is downgraded to a fresh query (`nlsql/router.py` ~293–314; same pattern in `simple_nlsql/router.py` ~225–236).

`load_chat_history()` (`nlsql/agent_core/memory.py:609`) rebuilds:

| Role | Shape |
|---|---|
| User | `{role: "user", content: "<query>"}` |
| Assistant | `{role: "assistant", content: "[SQL]: ...\n[Tables]: ...\n\n<answer>", _sql?: "...", pending_open_question?: {...}}` |

On a **fresh** `/new-nl-sql/stream` turn, the router reloads DB history and **explicitly zeros** graph fields (`generated_sql`, `query_result`, `intent_classification`, `chart_spec`, `final_response`, …) so the new question does not inherit the previous answer. It also derives `prior_sql` from the last assistant `_sql` and carries `pending_open_question` if the last assistant turn had one.

LangGraph checkpoint state (explorer snapshot, grounded tables, half-finished interrupts) lives under the thread id, **not** in `chat_history`. That is why a new question can be classified correctly while checkpoint still holds old SQL/results — **if the router does not reset those keys**. `/new-nl-sql/stream` already resets. `/simple-nl-sql/stream` currently does **not**.

### 1.2 Terminal SSE mismatch (the FE break)

Production (`query_memory_cache.py:483`, same `AgentStep` construction as `ai_engine.py`):

```json
{
  "step": 2,
  "message": "Complete",
  "is_final": true,
  "step_type": "final_answer",
  "phase": "synthesis",
  "status": "done",
  "response_type": "chart",
  "content": "I've generated a bar chart...",
  "payload": {
    "response_type": "chart",
    "content": "...",
    "data": [{ "...": "..." }],
    "title": "Revenue by region",
    "plot_type": "bar",
    "x_axis": "region",
    "y_axis": "revenue",
    "x_axis_label": "Region",
    "y_axis_label": "Revenue",
    "sql_query": "SELECT ...",
    "column_labels": { "region": "Region", "revenue": "Revenue" },
    "available_filters": [],
    "session_id": 5278
  },
  "pipeline_summary": { "tables_used": [], "syntax_valid": true }
}
```

`/new-nl-sql/stream` and `/simple-nl-sql/stream` today (`nlsql/streaming.py:460`, `simple_nlsql/streaming.py:380`):

```json
{
  "type": "final_answer",
  "step_id": "<uuid>",
  "step_type": "final_answer",
  "is_final": true,
  "message_id": 123,
  "session_id": 5278,
  "payload": {
    "content": "...",
    "response": "...",
    "response_type": "table",
    "sql_query": "...",
    "query_result": [{ "...": "..." }],
    "chart_title": "...",
    "plot_type": "bar",
    "x_axis": "...",
    "y_axis": "...",
    "columns": ["..."],
    "follow_ups": []
  }
}
```

Skip intercept (`nlsql/router.py:367`) is a third shape: flat `{type, content, response_type: "skip", is_final}` with **no payload** and **no session_id**. Social intercept has a partial payload but still no `AgentStep` wrapper and no `session_id`.

Complete event:

| Production (`emit_pipeline_complete_event`) | `/new-nl-sql/stream` today |
|---|---|
| `{type: "complete", pipeline_summary: {...}}` | `{type: "complete", message_id, session_id}` |

`query_memory_cache.py:497` emits `{type: "complete"}` with neither. The FE terminator is `type === "complete"`. Include **both** `pipeline_summary` and session fields so either handler works.

Progress events:

| Production `emit_thinking_event` | `/new-nl-sql/stream` today |
|---|---|
| `type, node, message, title, phase, icon, status` | `type, node, message` |

Token / `reasoning_token` events are already close enough. Leave them.

---

## 2. Target contract

One terminal JSON object per successful (or skip/social) completion. Built by a single helper so both NL-SQL endpoints cannot drift.

### 2.1 Terminal `final_answer`

After `AgentStep.model_dump()` merge:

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
  "content": "<caption markdown>",
  "pipeline_summary": {
    "tables_used": [],
    "syntax_valid": true
  },
  "message_id": 123,
  "session_id": 5278,
  "is_learning": false,
  "payload": {
    "response_type": "chart",
    "content": "<caption markdown>",
    "response": "<caption markdown>",
    "sql_query": "SELECT ...",
    "data": [{ "region": "West", "revenue": 120400.5 }],
    "query_result": [{ "region": "West", "revenue": 120400.5 }],
    "title": "Revenue by region",
    "chart_title": "Revenue by region",
    "chart_summary": "...",
    "plot_type": "bar",
    "x_axis": "region",
    "y_axis": "revenue",
    "x_axis_label": "Region",
    "y_axis_label": "Revenue",
    "column_labels": { "region": "Region", "revenue": "Revenue" },
    "columns": ["region", "revenue"],
    "available_filters": [],
    "rows_count": 2,
    "follow_ups": [],
    "claim_verification": {},
    "session_id": 5278
  }
}
```

Rules:

1. `response_type` is whatever `nlsql.presentation.resolve_response_type` already returns (`answer` / `table` / `chart`). Skip/social use `"answer"`, not `"skip"` — production FE has no `skip` layout.
2. `data` and `query_result` are the **same list**. `title` and `chart_title` are the **same string** (or both `null`).
3. Axis labels come from existing `nlsql.presentation.humanize_column` (already used by `column_labels_for`). Do not add a second humanizer.
4. `available_filters` is always `[]` in this pass. No LLM call.
5. `session_id` is on the event **and** in `payload`. First-message bind depends on it.
6. Keep nlsql-only extras that already exist: `response`, `columns`, `chart_summary`, `rows_count`, `claim_verification`, `follow_ups`, `is_learning` / `learning_type` / `extracted_rule`, `langsmith_run_id`. simple-nl-sql also keeps `explorer_outcome`.
7. `step_id` is unused by production FE. Drop it (or leave it; do not require it).

### 2.2 `complete`

```json
{
  "type": "complete",
  "pipeline_summary": {
    "tables_used": [],
    "syntax_valid": true
  },
  "message_id": 123,
  "session_id": 5278
}
```

Reuse `services.agent_streaming_utils.emit_pipeline_complete_event` only if the extra session fields can be passed through. If that helper cannot take extras without changing its signature for `ai_engine.py`, **do not change the helper**. Emit the dict locally (or add an optional-kwargs wrapper in the new adapter module).

### 2.3 Skip / social / error

Same `AgentStep` terminal as §2.1.

| Path | `payload.response_type` | `payload.data` / `query_result` | `session_id` |
|---|---|---|---|
| Skip | `answer` | `[]` | required |
| Social | `answer` | `[]` | required |
| Graph error | `error` | `[]` | required |

Skip copy stays `"Sure, go ahead! What would you like to ask?"`. Social copy stays `SOCIAL_REPLY_TEXT`. Still persist the assistant turn and drop the checkpoint, as today.

Error events today are `{type: "error", message}`. Also emit the AgentStep terminal so the chat bubble has something to render; keep `{type: "error"}` only if an existing test asserts it. Prefer one terminal AgentStep with `response_type: "error"` — that is what `ai_engine.py` conversational/error paths do.

Interrupt (`interrupt_request`) is **out of scope**. Production FE may not handle it; nlsql already puts `session_id` on that event. Do not reshape it in this pass.

### 2.4 Progress events

Reuse `emit_thinking_event` / `emit_node_complete_event` from `services/agent_streaming_utils.py`. Those helpers already emit `title`, `phase`, `icon`, `status`.

Map nlsql custom-event names → `(title, phase, icon)`. Grounded in the production phase vocabulary (`investigation` / `sql_generation` / `synthesis`) and existing `emit_thinking_event` call sites in `ai_engine.py`.

| Node (name with `_start` / `_complete` stripped) | title | phase | icon (start) |
|---|---|---|---|
| `phase1` | Understanding your question | analysis | brain |
| `classifier` | Classifying intent | investigation | brain |
| `mini_explainer` | Reviewing context | investigation | sparkles |
| `feedback` | Searching tables | investigation | search |
| `grounding` | Identifying tables | investigation | search |
| `planner` | Planning the query | investigation | list |
| `phase2`, `phase3`, `phase4` | Gathering context | investigation | book-open |
| `sql_modifier`, `phase5`, `sql_from_evidence` | Writing SQL | sql_generation | code |
| `validator` | Checking SQL | sql_generation | check |
| `executer` | Running query | sql_generation | play |
| `reflection` | Reviewing the result | sql_generation | refresh-cw |
| `synthesiser`, `explainer`, `meta_agent` | Composing the answer | synthesis | sparkles |

Complete events use the same title/phase with `icon="check"` (helper default).

`message` stays whatever the node already puts on the custom event. If missing, use the title.

simple-nl-sql explorer events (`schema_explorer_started`, `schema_search_progress`, …) stay as custom `type: <name>` payloads. Production FE ignores unknown types; do not force them into `thinking`.

Token / `reasoning_token` / `clarification_request`: unchanged.

---

## 3. Implementation

### 3.1 New module (do this first)

Add `backend/nlsql/sse_contract.py`. Both streamers already import from `nlsql.*`; putting the adapter here avoids duplicating the merge logic and avoids touching `ai_engine.py`.

Public functions:

```text
build_terminal_agent_step(
    *,
    content: str,
    response_type: str,          # answer | table | chart | error
    payload: dict,               # already assembled step_payload
    session_id: int,
    message_id: int | None = None,
    pipeline_summary: dict | None = None,
    is_learning: bool = False,
    langsmith_run_id: str | None = None,
    step: int = 1,
) -> dict
```

Behaviour:

1. Copy `payload`. Set aliases:
   - `data = payload.get("data") or payload.get("query_result") or []`
   - `query_result = same list`
   - `title = payload.get("title") or payload.get("chart_title")`
   - `chart_title = same string`
   - `x_axis_label` / `y_axis_label` from `humanize_column(x_axis)` / `humanize_column(y_axis)` if axes present and labels missing
   - `available_filters = payload.get("available_filters") or []`
   - `session_id` on payload
2. Build `AgentStep(step=..., message="Complete", is_final=True, step_type="final_answer", phase="synthesis", status="done", response_type=..., content=..., payload=..., pipeline_summary=...)`.
3. `d = json.loads(step.model_dump_json())` then set `d["type"] = "final_answer"`, `d["message_id"]`, `d["session_id"]`, `d["is_learning"]` if needed, `d["langsmith_run_id"]` if present.
4. Return `d`. Caller wraps with existing `_sse()`.

```text
build_complete_event(
    *,
    session_id: int,
    message_id: int | None = None,
    pipeline_summary: dict | None = None,
    langsmith_run_id: str | None = None,
) -> dict
```

```text
thinking_event(node: str, message: str) -> str
node_complete_event(node: str, payload: dict) -> str
```

Thin wrappers around `emit_thinking_event` / `emit_node_complete_event` plus the node map in §2.4. Unknown nodes: `title=message or node`, `phase="investigation"`, `icon="loader"`.

`pipeline_summary` for nlsql/simple-nl-sql in this pass:

```python
{
    "tables_used": list(final_state.get("grounded_tables") or []),
    "syntax_valid": bool(final_state.get("validation_passed")),
}
```

Do not invent `columns_found` / `runtime_ms` if the graph does not already have them.

### 3.2 Wire into `/new-nl-sql/stream` — Priority 1–3

**File:** `backend/nlsql/streaming.py`

After the existing `step_payload` assembly (~359–383):

1. Add aliases onto `step_payload` **or** let `build_terminal_agent_step` do it (prefer the helper so skip/social share it).
2. Replace the `yield _sse({type: "final_answer", ...})` block (~460–477) with:

```python
yield _sse(build_terminal_agent_step(
    content=final_response or "",
    response_type=response_type,
    payload=step_payload,
    session_id=db_session_id,
    message_id=message_id,
    pipeline_summary=pipeline_summary,
    is_learning=is_learning,
    langsmith_run_id=langsmith_run_id,
))
yield _sse(build_complete_event(
    session_id=db_session_id,
    message_id=message_id,
    pipeline_summary=pipeline_summary,
    langsmith_run_id=langsmith_run_id,
))
```

Do not change persist, claim verification, follow-up weaving, or empty-metric filtering. Those are already correct.

**File:** `backend/nlsql/router.py`

Replace `_skip_stream` and `_social_stream` (~363–403) with the same helper. Persist first (already done), then:

```python
yield _sse(build_terminal_agent_step(
    content=skip_response,          # or SOCIAL_REPLY_TEXT
    response_type="answer",
    payload={
        "content": skip_response,
        "response": skip_response,
        "response_type": "answer",
        "sql_query": "",
        "query_result": [],
        "claim_verification": {},
    },
    session_id=db_session_id,
    message_id=<persist return value>,  # persist_assistant_turn already returns it — capture it
))
yield _sse(build_complete_event(session_id=db_session_id, message_id=...))
```

Today skip/social **discard** the persist return value. Capture it so `message_id` is on the terminal event.

Token yield before the terminal event can stay (typewriter). Production conversational fast-path does not always token-stream; keeping the token is fine.

### 3.3 Progress events — Priority 4

**File:** `backend/nlsql/streaming.py` custom-event branch (~128–150)

- `_START_EVENTS` → `yield thinking_event(node, payload.get("message", ...))`
- `_COMPLETE_EVENTS` → `yield node_complete_event(node, payload)`

Do not strip `message` from complete payloads in a way that drops `summary`. Pass the payload through; the wrapper adds `title` / `phase` / `icon` / `status`.

### 3.4 Mirror on `/simple-nl-sql/stream`

**Files:** `backend/simple_nlsql/streaming.py`, `backend/simple_nlsql/router.py`

Same helper, same skip/social change, same thinking/complete mapping for `_START_EVENTS` / `_COMPLETE_EVENTS`. Keep explorer custom events as-is.

This is the same diff as nlsql with a smaller node set. Do it in the same PR so the FE can point at either endpoint.

### 3.5 Conversation history — Priority 6 (simple-nl-sql only)

`/new-nl-sql/stream` already resets checkpoint fields on a fresh query. **Do not copy that 80-key reset list into simple-nl-sql.** Reset only keys that exist on `SimpleNLSQLState` and that cause the stale-SQL bug.

On the `else` (fresh query) branch in `simple_nlsql/router.py` (~313), the `initial_state` dict currently omits `generated_sql`, `query_result`, `final_response`, `chart_spec`, explorer fields, grain-trial fields. LangGraph **merges** input with the checkpoint, so omitted keys keep the previous turn's values.

Add explicit resets for the fields that leak across turns:

```text
intent_classification, follow_up_type, structured_intent,
grounded_tables, column_context, join_conditions, join_proofs,
assembled_context, schema_commitments,
generated_sql, sql_explanation, sql_retry_count,
validation_passed, validation_errors,
query_result, execution_error, raw_execution_error, rows_count,
reflection_count, reflection_feedback, reflection_decision, reflection_strategy,
candidate_grains, active_grain_index, tried_grains, best_result_snapshot,
response_type, chart_spec, final_response, response_mode, claim_verification,
schema_explorer_result, explorer_outcome, sql_pack,
schema_explorer_blocked, schema_explorer_blocked_message,
explorer_rerun, explorer_required_reads, grain_reexplore,
mini_explainer_pending_clarification, mini_explainer_pending_intent_clarification
```

Keep from the request / DB: `query`, connection, user, `chat_history`, `effective_tables`, dialect, `sql_only` / `run_sql`, `skip_join_guardrail`.

Optional (same as nlsql): derive `prior_sql` from last assistant `_sql` if simple-nl-sql later grows a modifier path. Not required for Phase A grain switching.

Do **not** unify `thread_id` prefixes. `sess_{id}` and `simple-nlsql:{id}` must stay distinct. Mixing endpoints on one `chat_sessions.id` shares MySQL history and **must not** share checkpoints.

### 3.6 What not to do

- Do not change `ai_engine.py` or `query_memory_cache.py`.
- Do not add `type` / `message_id` / `session_id` fields to `schemas.AgentStep`. That is a production schema change for every consumer.
- Do not call `generate_filters_for_chart` (LLM, extra latency, not required).
- Do not remove `query_result` or `chart_title`. Handbook + existing tests still use them.
- Do not change `load_chat_history`, persist, or interrupt resume logic in this PR.
- Do not invent progress-phase names. Use the map in §2.4.
- Do not reset simple-nl-sql by deleting the thread on every fresh query. That would kill in-flight interrupt resume. Reset keys in `initial_state` instead, as nlsql already does.

---

## 4. Tests

Add `backend/nlsql/tests/test_sse_contract.py` (pure unit, no graph). Cover:

1. Chart payload: `data == query_result`, `title == chart_title`, `x_axis_label` / `y_axis_label` present, `available_filters == []`, top-level `is_final`, `step_type == "final_answer"`, `type == "final_answer"`, `payload.session_id` and top-level `session_id`.
2. Answer / skip: `response_type == "answer"`, empty `data` and `query_result`.
3. `build_complete_event` has `type == "complete"`, `pipeline_summary`, `session_id`.
4. Thinking wrapper includes `title`, `phase`, `icon`, `status`.

Update `backend/nlsql/tests/test_streaming_learning.py`:

- Keep finding the terminal event by `type == "final_answer"` **or** `step_type == "final_answer"`.
- Assert `payload.content` still present.
- Assert aliases: if rows exist, `payload.data == payload.query_result`.

Add a router-level skip/social test (or extend `test_skip_clears_checkpoint.py`) that the skip SSE JSON has `payload` + `session_id` + `is_final`.

For simple-nl-sql checkpoint reset: a unit test that a mocked `graph.get_state().values` with leftover `generated_sql` / `query_result` is overwritten by the fresh `initial_state` keys (assert those keys are present and empty in the dict the router would pass as `graph_input`). Prefer testing a extracted `_fresh_initial_state(...)` helper over spinning the HTTP stack.

Run from `backend/`:

```bash
python -m pytest nlsql/tests/test_sse_contract.py nlsql/tests/test_streaming_learning.py nlsql/tests/test_skip_clears_checkpoint.py simple_nlsql/tests/test_graph_isolation.py -q --tb=short
```

---

## 5. Suggested PR order

| Step | Change | Unblocks |
|---|---|---|
| 1 | `nlsql/sse_contract.py` + unit tests | Everything else |
| 2 | `nlsql/streaming.py` terminal + complete | Charts/tables/answers in production FE |
| 3 | `nlsql/router.py` skip/social (+ error if cheap) | First-message session bind; skip bubble |
| 4 | Thinking / node_complete wrappers | Progress accordion |
| 5 | Mirror 2–4 in `simple_nlsql/streaming.py` + `simple_nlsql/router.py` | Same FE against either endpoint |
| 6 | simple-nl-sql fresh-query key reset | Stale SQL/results across turns |

Step 1–2 is the smallest diff with the biggest FE impact. Do not ship step 5 without step 2 — the FE would still break on `/new-nl-sql/stream`.

---

## 6. Frontend notes (no FE work in this PR)

After this lands, the production handler can treat `/new-nl-sql/stream` like `/connections/query/stream`:

- Terminal: `is_final && step_type === "final_answer"` (also tolerate `type === "final_answer"`).
- Rows: `payload.data || payload.query_result`.
- Chart title: `payload.title || payload.chart_title`.
- Stream end: `type === "complete"`. Bind `session_id` from terminal **or** complete.

`docs/answer-presentation-frontend-handbook.md` already says to read `payload.data` **or** `payload.query_result`. After aliases ship, update that handbook’s example JSON to show both keys. Do that in a follow-up doc edit, not as a blocker for the code PR.
