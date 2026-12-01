# Document → Database Pipeline Parity

**How the document pipeline works, and how to build its database equivalent.**

This is a working guide for a developer joining the project. It assumes you have
the repo open and will follow file paths. Every claim here is verified against
the code as of 2026-10-21.

---

## How to use this guide

**If you have an afternoon:** read §1 (the document pipeline) and §3 (the
database pipeline) end to end. Then do §5.1 and §5.2 — decide the evidence
unit and capture it. That is the whole job.

**If you are building the UI:** read §1.8 (the citation objects), §2.1 (the
normaliser) and §5.3–5.4. The contract in §1.8 is what your component will
receive.

**If you are reviewing:** §6 is the trap list. Read it before you write code;
every entry is a bug that shipped and cost time.

**If you are about to demo this to someone else:** §9 is a step-by-step
walkthrough — what the reader sees at each step, and the code behind it.

**Suggested first task:** §7 step 1, in `executer_node`. It is the smallest
change that makes the rest possible, and you can verify it by asking the chat
a database question and seeing the rows in the evidence.

---

## 0. Why this doc exists

A reader uploads a PDF. Minutes later they can ask it questions, and every
answer carries **evidence**: which page, which passage, which words, and a
highlighted box drawn on the page image.

A reader connects a PostgreSQL database. They can ask it questions, and the
answer is a table of numbers with **no evidence at all** — no source rows, no
columns used, no way to check where the number came from.

The document pipeline is the reference implementation. This guide walks through
it stage by stage, then shows what a database implementation needs, what already
exists, and what does not.

**The one-sentence version of the gap:**

> A document answer can prove its claims. A database answer cannot.

---

## 1. The document pipeline, stage by stage

```
 upload ──▶ S3 ──▶ ingest job ──▶ Docling parse ──▶ blocks ──▶ chunks ──▶ BM25 index
                                                                          │
                                                                          ▼
   chat question ──▶ BM25 search ──▶ rerank ──▶ answerability gate ──▶ LLM answer
                                                                          │
                                                                          ▼
                                        citations + passages + geometry ──▶ chat bubble
```

### 1.1 Upload

**Endpoint:** `POST /document-sources/upload` — `backend/routers/connections.py:173`

| Concern | Where |
|---|---|
| Extension allow-list | `backend/document_intelligence/file_types.py:38` — `.pdf`, `.docx`, `.xlsx` |
| Size cap | `backend/routers/connections.py:156` — 100 MB hard-coded |
| Storage | `backend/services/s3_storage.py:241` |

The upload returns a `fileUrl`/`file_key`. It does **not** start the pipeline.

**Frontend:** `src/components/DocumentConnectionForm.jsx:191` calls
`uploadDocumentFile()` (`src/utils/documentIntelligenceApi.js:66`). The drop
zone is at `DocumentConnectionForm.jsx:435-479`; the allow-list comes from
`DOCUMENT_ALLOWED_EXTENSIONS` in `src/utils/documentConnection.js:7`.

### 1.2 Ingest job

`POST /connections` with `type="document"` creates the `Connection` row and
enqueues the ingest.

- Model: `DocIntelIngestJob` — `backend/models.py:2005`
- Fields that matter: `status`, `attempt`, `percent`, `step`, `error`,
  `pages_count`, `completed_pages`, `timing_json`
- Sidecar: `DocumentConnection` — `backend/models.py:1986` (1:1 mirror of job
  status, kept off the hot table)

**Attempt-scoped artifacts.** Everything for one ingest attempt lives under:

```
<DOC_INTEL_DATA_DIR>/<company_code>/<job_id>/a<attempt>/
```

`DOC_INTEL_DATA_DIR` is `/data/doc_intel` in the containers.

### 1.3 Parse

**Worker:** `spxbiai-api-doc-intel-worker-1` (8 GiB — Docling needs the memory;
the API container has 1 GiB and gets OOM-killed on a large textbook).

- Celery task: `background.doc_intel_ingest`
- Entry: `run_doc_intel_ingest_job` — `backend/document_intelligence/ingest.py:1131`
- Parse runs in an **isolated subprocess** — `backend/document_intelligence/isolated_parse.py`
  — with `DOC_INTEL_PARSE_TIMEOUT_S` (default 7200) and optional `RLIMIT_AS`/`RLIMIT_CPU`
- Heartbeat: `_parse_heartbeat` — `ingest.py:810` — refreshes `updated_at` every 5 s
  so a long parse is not mistaken for a stalled one

Docling returns a document tree. `backend/document_intelligence/parsers.py`
normalises it into **blocks** (`DocumentBlock`): text, page number, and — for
OCR'd documents — a bounding box.

> **Two traps in this stage, both already fixed. Do not reintroduce them.**
>
> 1. **Docling's body order is not page order.** Its `body` holds the reading
>    order it detected, but the top-level `groups` (key/value areas, list
>    groups) are walked *afterwards* and appended wholesale — so a block from
>    page 2 can land between blocks from pages 770 and 2. Fix:
>    `sort_blocks_into_page_order()` (`parsers.py:288`).
>
> 2. **OCR drops the hyphen and line break at a PDF line break.** "works
>    bestthe" is really "works best the". The PDF's own text layer is the
>    ground truth, so `backend/document_intelligence/text_repair.py` repairs
>    the blocks against it. See `repair_blocks_against_pdf()`
>    (`text_repair.py:102`).

### 1.4 Chunk

`backend/document_intelligence/chunking.py:529` — `chunk_document()`.

A **chunk** is the unit of retrieval. Its fields (`backend/document_intelligence/models.py:276`):

| Field | Meaning |
|---|---|
| `chunk_id` | stable id, also namespaced `job::chunk` for multi-document answers |
| `text` | the chunk body |
| `page_start`, `page_end` | the page span the chunk covers |
| `line_start`, `line_end` | line span within the page |
| `block_ids` | the blocks this chunk was built from |
| `heading_text` | the section heading the chunk sits under |
| `citation` | the human label, e.g. `book.pdf p.12 l.3` |
| `table_cell_citations` | pinned cells, for tables |

> `page_start`/`page_end` are the **min/max page of the chunk's blocks**, not
> the page the quoted passage sits on. A chunk that starts with a heading on
> page 532 and continues on 536 spans both. The stored passages (below) say
> exactly which pages carry the quoted text, and they win.

### 1.5 Geometry

`backend/document_intelligence/geometry.py` persists a `bbox` per block, and
`geometry.resolve_passages()` (`geometry.py:207`) groups blocks into **passages** — the per-page
groups the viewer paints.

This is what makes the highlight work. Without it the drawer would have to
re-find the text by fuzzy-matching the page, which is fragile and slow.

### 1.6 Index

`backend/document_intelligence/index.py` — `ChunkIndex`.

On disk, per job:

```
<DOC_INTEL_DATA_DIR>/<company>/<job>/a<N>/index/chunks.json   # the chunk pack
<DOC_INTEL_DATA_DIR>/<company>/<job>/a<N>/index/meta.json     # index metadata
<DOC_INTEL_DATA_DIR>/<company>/<job>/a<N>/index/geometry.json # bboxes
```

**BM25 only in production.** `ChunkIndex.build(pack, with_dense=False)` is what
ingest calls (`ingest.py:1450`). Dense retrieval and RRF fusion are
*implemented* (`index.py:42`, `RRF_K=60`) but **unreachable** — hybrid silently
degrades to `bm25_fallback` (`index.py:227`), and dense raises `ValueError`
(`index.py:250`).

The index is **per job, not per connection.** A connection can hold several
documents; scoping is done by the canonical artifact path
(`company_code/job_id/attempt`, escape-guarded by `resolve_contained`).

### 1.7 Retrieve + answer

`backend/document_intelligence/query_service.py` → `answer_question()` in
`backend/document_intelligence/answer.py`.

```
BM25 search (top_k) → rerank_hits() → evidence select → answerability gate → LLM answer
```

**The answerability gate** (`backend/document_intelligence/llm_answerability.py`)
is what makes the system refuse to answer from irrelevant evidence. It uses the
**decision model** (`typesafe-ai/jev`) to ask *"can this evidence support a
factual answer?"* and abstains when the answer is no.

Enabled by:

```bash
DOC_INTEL_DECISION_ANSWERABILITY=1
DOC_INTEL_DECISION_ANSWERABILITY_THRESHOLD=0.11
```

**Structural questions** are a separate path. "What are the main topics" is not
a passage lookup — it is answered from the document's heading index
(`backend/document_intelligence/structure_query.py`), classified by the same
decision model. See §4.

### 1.8 The citation objects

This is the contract the UI speaks. `AnswerResult` (`answer.py:68`):

| Field | Type | What it holds |
|---|---|---|
| `citations` | `list[str]` | label strings, e.g. `book.pdf p.12 l.3` |
| `citation_details` | `list[dict]` | **the authoritative structured list** |
| `table_cell_citations` | `list[str]` | full cell pins, e.g. `r.pdf p.4 l.5 table:table-0 r1c0` |
| `chunk_ids` | `list[str]` | the chunk ids behind the citations |

A `citation_details` entry:

```python
{
  "rank": 1,                    # 1-based position — what "[PDF + 1]" resolves to
  "score": 12.06,
  "score_is_probability": False,  # BM25 scores are NOT percentages
  "chunk_id": "abc123",
  "job_id": "...",              # which document
  "filename": "book.pdf",
  "connection_id": 4,
  "citation": "book.pdf p.12 l.3",
  "page_start": 12,
  "page_end": 14,
  "heading_text": "15.2 Transfer Learning",
  "text_preview": "...",        # 240 chars
  "block_ids": ["b1", "b2"],
  "passages": [                 # stored geometry — the highlight
    {
      "page_index": 11,
      "page_number": 12,
      "page_label": "p. 12",
      "bbox": {...},
      "text": "the quoted passage",
      "blocks": [{"bbox": {...}, "text": "..."}]
    }
  ],
  "table_cell_citations": []
}
```

> **`citations` and `citation_details` are not interchangeable.** `citations`
> holds only labels. The client renders `citation_details` and indexes into it
> when it resolves an inline `[PDF + N]` marker. A marker that resolved against
> the label list could bind to the wrong entry.

> **`score` is not a percentage.** BM25 scores are relevance metrics and
> `rank_bm25` returns negative values routinely. The UI shows a percentage
> only when `score_is_probability` is true. Never scale a BM25 score into a
> percentage — that invents a confidence nobody computed.

### 1.9 Attaching geometry to the payload

`query_service.py:81` — `_attach_geometry_to_payload()`.

The geometry is attached to **both** `hits` and `citation_details`.

> This mattered: the client renders the *citation list*, not the raw hit list.
> Geometry that only reached `hits` never reached the viewer, so the drawer had
> nothing to paint and fell back to text matching — which needs the page to be
> on screen, so the highlight appeared to be missing.

### 1.10 Persisting citations so a reloaded chat keeps them

`backend/nlsql/agent_core/memory.py:94` — `_citation_block_payload()`.

The backend persists a document answer **twice**:

- `message_type=bot` — the bubble the reader sees
- `message_type=assistant` — the row carrying the structured citations

The citations live in `thought_process.engine.blocks` where
`block_type == "citation"`:

```python
{
  "block_id": "b_citation_0",
  "block_type": "citation",
  "citations": [...],
  "table_cell_citations": [...]
}
```

The frontend hydrates from there on reload
(`src/components/ChatInterface.jsx` — `citationListFromThoughtProcess()`), and
publishes the list under **both** `citations` and `citation_details`.

> **The twin trap.** A reloaded chat loads both rows. The de-duplication
> (`dropAssistantWhenBotTwinExists` / `dropTwinWithoutEvidence`) must keep the
> row that carries the citations — dropping it leaves a reloaded chat with no
> page, no passage and no highlight. This was a real bug; see
> `citation-panel-and-page-range-fixes` in the project memory.

---

## 2. The frontend document UI

| Concern | File | Notes |
|---|---|---|
| Citation model | `src/utils/documentCitations.js` | `normalizeCitation()` is the single normaliser |
| Sources modal | `src/components/DocumentSourcesModal.jsx` | renders `citation_details` |
| Evidence snippet | `src/components/DocumentEvidenceSnippet.jsx` | the quoted passage, not a page image |
| Inline pill | `src/components/DocumentCitationChip.jsx` | resolves `[PDF + N]` |
| Passage drawer | `src/components/DocumentPassageDrawer.jsx` | the highlighted page |
| Blob cache | `src/utils/pdfBlobCache.js` | one download per document, per session |
| Ingest progress | `src/components/DocumentIngestActivity.jsx` | polls `GET /connections/{id}/ingest-status` |

### 2.1 The normaliser

`normalizeCitation()` accepts three input shapes and produces one object:

1. a rich object from the answer payload (preferred — carries chunk id, pages,
   geometry)
2. a bare label string, e.g. `report.pdf p.12 l.3`
3. a parsed label that only *looks* like a citation

The output shape is what every surface reads:

```js
{
  index, citation, label, filename,
  page_start, page_end, page_label,
  heading, quote, score, score_is_probability,
  chunk_id, connection_id, block_ids, passages
}
```

Page resolution: the **stored passages** win over the chunk's page range,
because a chunk can cover pages the quoted passage does not sit on.

### 2.2 The viewer

`DocumentPassageDrawer.jsx`:

- `pdfjs.GlobalWorkerOptions.workerSrc = '/pdf.worker.min.mjs'`
- **`suspense={false}` on both `<Document>` and `<Page>`** — see §6.2
- one page fills the panel at a time: the runway is a horizontal flex row whose
  children are pinned with `min-w-full` + `flex-shrink-0` + `snap-start`
- the highlight overlay is painted from `citation.passages[].blocks[].bbox`
- falls back to text-layer matching when there is no stored geometry, and to a
  quoted-excerpt card when there is neither

### 2.3 The store

`src/store/api/connectionsApi.js` holds most endpoints, but the document
calls that need progress or streaming are **raw `authenticatedFetch`**, not RTK
Query: upload, ingest-status, answer, PDF blob.

---

## 3. The database pipeline today

### 3.1 Connection

`POST /connections` — `backend/routers/connections.py:1121`.

Stored on the `Connection` row (`backend/models.py:564`): `type`,
`connection_name`, `host`, `port`, `database`, `username`, `schema_name`,
`ssl_mode`, `is_read_only`, `statement_timeout_ms`, and
`encrypted_password` (Fernet).

### 3.2 Pool

`backend/core/connection_pool.py`. `POST /establish-connections` opens the
live pool.

**Read-only is enforced in four layers** — this is the important part:

| Layer | Where |
|---|---|
| Postgres session | `connection_pool.py:361-363` — `default_transaction_read_only=on` + `statement_timeout` |
| MySQL session | `connection_pool.py:380` — `SET SESSION TRANSACTION READ ONLY` + `max_execution_time` |
| sqlglot AST allow-list | `backend/services/sql_guardrails.py:277` — fail-closed |
| Keyword block-list | `sql_guardrails.py:253` |
| Table/column/join scope | `sql_guardrails.py:589`, `:748`, `:1148` |

### 3.3 Catalog

`TableInfo` — `backend/models.py:728`:

```python
class TableInfo(Base):
    user_id, connection_id
    database_name, table_name
    schema_info      # Text — the column list
    description
```

Populated by `backend/services/connection_metadata_service.py`
(`_fetch_live_connection_metadata`), cached in Redis under a
connection+user key, and fingerprinted so a stale cache is detected.

`ConnectionTablePreference` — `backend/models.py:743` — holds the proactive
table recommendations and the user's final selection.

### 3.4 Row access

- `GET /connections/{id}/tables` — the table list
- `GET /connections/{id}/tables/{name}/sample?page=&limit=` — a page of rows

Both go through the same read-only session and the guardrails.

### 3.5 NL→SQL

Two live paths:

| Path | Where | Notes |
|---|---|---|
| `simple_nlsql` | `backend/simple_nlsql/` | catalog-direct, the fast path |
| `nlsql` | `backend/nlsql/` | the LangGraph agent, the full path |

`NLSQLState` — `backend/nlsql/state.py:21` — is the graph state. It carries
`grounded_table_bindings` (the tables the question was grounded to),
`generated_sql`, `merged_result`.

The SSE contract normalises the terminal event into an `AgentStep`
(`backend/schemas.py:2896`).

### 3.6 What a database answer carries

```python
class AgentStep(BaseModel):
    step, message, is_final, payload
    step_type, phase, status, detail
    tables_found: Optional[List[str]]     # table names
    columns_found: Optional[int]          # column count
    syntax_valid: Optional[bool]
    runtime_ms, pipeline_summary
    response_type, content, options
```

**There is no `citations`, no `citation_details`, no `table_cell_citations`,
no `passages`.**

> **This is the gap.** A document answer carries its evidence; a database
> answer carries only the numbers and a table-name list. The reader cannot
> check a single figure.

---

## 4. Sidebar: what the document pipeline has that the DB one does not

| Capability | Document | Database | Notes |
|---|:---:|:---:|---|
| Ingest job with per-page progress | ✅ | ❌ | DB connects instantly; nothing to index |
| Chunked unit of retrieval | ✅ | ❌ | DB has rows, not chunks |
| BM25 index over the content | ✅ | ❌ | BM25 is over *document* text |
| Answerability gate | ✅ | ❌ | DB has live SQL — it cannot "not find" anything |
| Structured citations | ✅ | ❌ | **the main gap** |
| Page-level navigation | ✅ | ❌ | no analogue |
| Highlighted region on an image | ✅ | ❌ | no analogue (a table is not a page) |
| Persisted across reload | ✅ | ⚠️ | `memory.py` supports `citations` — the NL-SQL path just doesn't populate it |
| Read-only enforcement | n/a | ✅ | four layers |
| Chart/table rendering | ❌ | ✅ | |

**The good news:** the plumbing for citations already exists on the shared
persistence layer, and the NL-SQL path already calls into it.

`backend/nlsql/agent_core/memory.py:504` (`persist_assistant_turn`) and `:642`
(`update_assistant_turn`) both accept `citations: Optional[list[dict]]` and
`table_cell_citations: Optional[list[str]]`, and write the same
`block_type: "citation"` block the document path uses.

The NL-SQL path already calls it — `backend/services/agent_stages/nl_sql_pipeline.py:347`:

```python
await persist_assistant_turn(
    db_session_id,
    final_response,
    sql_query=generated_sql or None,
    chart_data=None,
    db=db,
    # citations=...          <-- not passed
    # table_cell_citations=...  <-- not passed
)
```

So the persistence gap is one keyword argument wide. Everything downstream —
the `thought_process.engine.blocks` structure, the frontend hydration, the
de-duplication — already works for documents and needs no change to work for
databases.

---

## 5. Building the database equivalent

### 5.1 Decide the unit of evidence

A document's evidence unit is a **passage**: a span of text, on a page, with a
bbox. A database's evidence unit should be a **row set**: the rows, from which
tables, that a claim came from.

**Recommendation: the evidence unit is the table + the predicate + the sample
rows that support the figure.**

```
{ table, schema, connection_id, columns_used, row_count, sample_rows, sql }
```

Concretely, for "top 5 products by units sold" the evidence is:

```json
{
  "table": "walmart_sales",
  "schema": "public",
  "connection_id": 1,
  "columns_used": ["product_id", "units_sold"],
  "row_count": 5,
  "sample_rows": [ { "product_id": 12, "units_sold": 340 }, ... ],
  "sql": "SELECT product_id, units_sold FROM walmart_sales ORDER BY units_sold DESC LIMIT 5"
}
```

Why the table and not the row? Because the reader's question is *"where did
this come from?"* and the answer is *"this table, these columns, filtered this
way"*. Pinning individual rows is noise — a LIMIT 5 query is evidence about a
table, not about five rows.

### 5.2 Where to capture it

The capture point is the **execution** step, not the generation step. The SQL
is generated in the graph; the rows are produced by executing it. The evidence
must come from the same place the rows do, or it will not match them.

**The capture point is `executer_node` — `backend/nlsql/post_graph/executer.py:76`.**

That node already has everything: it reads `generated_sql` from the state,
resolves the pool (`connection_pool.pools`), runs the query, and returns
`{"query_result": rows, "rows_count": len(rows), ...}`. It also handles the
Spice (federated group) path and the file-backed path.

Capture the evidence in the same return, on every success path:

```python
# in executer_node, alongside the existing result
return {
    "query_result": rows,
    "execution_error": None,
    "rows_count": len(rows),
    # NEW — the evidence for the answer that will be built from these rows
    "row_evidence": build_row_evidence(
        connection_id=conn_id_int,
        sql=sql,
        rows=rows,
        columns=columns,      # from the cursor description
    ),
}
```

Then thread `row_evidence` through `NLSQLState` (`backend/nlsql/state.py:21`)
so the synthesiser and the persister can reach it.

> There are several success returns in `executer_node` — the Spice path
> (`:142`), the file-backed path (`:203`), the proxy path (`:227`) and the
> ordinary pool path. **All of them need the evidence**, or the answer will
> silently have none depending on which backend served it. A missing
> `row_evidence` key is a bug, not a "no evidence" case.

`build_row_evidence` is new, but **most of what it needs already exists**:

| Need | Existing helper |
|---|---|
| tables the query reads | `_extract_referenced_tables_ast(sql, dialect)` — `sql_guardrails.py:489` |
| columns the query references | `_ast_column_refs(sql, dialect)` — `sql_guardrails.py:704` |
| the parse itself | `sqlglot.parse(sql, read=_sqlglot_dialect(dialect))` — `sql_guardrails.py:283` |

So `build_row_evidence` is a small function:

1. Extract the tables and columns with the helpers above.
2. Take the first N rows of the result as the sample (N ≈ 5). Do **not** run a
   second query — the rows are already in hand.
3. Record `row_count` from the result, and the executed `sql`.

> Do **not** parse SQL with a regex, and do not write a second SQL parser.
> The repo already has a sqlglot-based guardrail layer that parses every
> query it validates; a regex-based SQL parser is exactly the defect class
> the audit flagged ("regex-as-parser"). Reuse `sql_guardrails`.

### 5.3 Shape it like a document citation

To reuse the UI, the evidence must speak the existing contract. The cleanest
way is to **keep the document's field names** and let the values differ:

```python
{
  "rank": 1,
  "score": None,
  "score_is_probability": False,
  "chunk_id": "rowset:walmart_sales:1",   # a stable id for the row set
  "job_id": None,                          # no ingest job for a database
  "filename": "walmart_sales",             # the table, in the filename slot
  "connection_id": 1,
  "citation": "walmart_sales (public)",    # the label
  "page_start": None,                      # no pages
  "page_end": None,
  "heading_text": "top 5 products by units sold",   # the question, in the heading slot
  "text_preview": "product_id | units_sold\n12 | 340\n...",
  "block_ids": [],
  "passages": [],                          # no geometry
  "table_cell_citations": [],
  # NEW — the database-specific evidence:
  "evidence": {
    "kind": "rowset",
    "table": "walmart_sales",
    "schema": "public",
    "columns_used": ["product_id", "units_sold"],
    "row_count": 5,
    "sample_rows": [...],
    "sql": "SELECT ..."
  }
}
```

`page_start`/`page_end` stay `null` and `passages` stays empty. The UI already
handles a citation with no page — `citationTargetPage()` returns `null` and
the caller shows the source without pretending to know where to jump.

### 5.4 Render it

**The Sources modal already renders any citation.** `DocumentSourcesModal.jsx`
iterates `rows` from `normalizeCitations(citations)`. A database citation with
`page_start: null` renders its filename and heading and shows an empty page
label — which is already handled (`{pLabel && ...}`).

Two additions:

1. **A row-set body.** `DocumentEvidenceSnippet` currently shows a quoted
   passage. It needs a sibling that shows a small table of the sample rows.
   Add a `kind` switch on the snippet component:

   ```jsx
   if (citation.evidence?.kind === 'rowset') {
     return <RowSetSnippet rows={citation.evidence.sample_rows}
                           columns={citation.evidence.columns_used}
                           sql={citation.evidence.sql} />;
   }
   ```

2. **The "Open passage" button must not appear for a database citation** —
   there is no page to open. It is already conditional
   (`{onOpenCitation && ...}`), so pass `onOpenCitation` only when the citation
   has pages.

> Do **not** reuse `DocumentPassageDrawer` for databases. It renders a PDF.
> A database needs a different viewer, or no viewer at all — the row set in
> the Sources modal is the evidence.

### 5.5 Persist it

`memory.py` already accepts `citations` and `table_cell_citations`. The NL-SQL
path needs to pass them where the assistant turn is persisted. Find the call
to `persist_assistant_turn` in the NL-SQL executor and pass the evidence
through.

Then the frontend needs the same hydration the document path has:

```js
// ChatInterface.jsx
const citationListFromThoughtProcess = (thoughtProcess) => {
  const block = parsed?.engine?.blocks?.find(
    (b) => b?.block_type === 'citation' && Array.isArray(b?.citations)
  );
  return block?.citations ?? null;
};
```

and the same de-duplication rule — keep the row that carries the citations.

### 5.6 Make the chip work

`DocumentCitationChip` renders `[PDF + N]`. For a database answer the marker
should be something else — `[DB + 1]`, or `[TABLE + 1]`. The marker is
resolved by **index into `citation_details`**, not by parsing text, so the
resolution logic is shared; only the label differs.

Check how the marker is produced on the backend (`build_prompt` /
`llm_answer_rules` in `backend/document_intelligence/llm_answer.py`) and make
the SQL path emit the same shape.

### 5.7 What to do about the answerability gate

**Do not port the gate.** It exists because BM25 might return irrelevant
passages from a static document. A live SQL query either returns rows that
answer the question or it does not, and the "not enough evidence" case is
handled by the graph (empty result set, unclear grounding → clarification
interrupt).

The gate's real value for databases is different: **did the query touch the
table the user meant?** The grounding machinery
(`grounded_table_bindings`, `grounded_table_ambiguity` interrupts) already
does that. Keep them separate.

---

## 6. Traps to not fall into

### 6.1 Read-only is not one switch

Turning off `is_read_only` does not make the database writable — the
session-level `default_transaction_read_only` and `SET SESSION TRANSACTION
READ ONLY` are what actually stop a write. Both are set. If you add a write
path, you are removing a safety property that four layers currently provide.

### 6.2 `suspense={false}` on react-pdf

react-pdf defaults `suspense` to `true`. A suspending component throws a
promise, which unwinds to the nearest `<Suspense>` boundary — and this app has
exactly one, at the **route** level in `src/router/AppRouter.jsx`. So opening
the PDF viewer replaced the **entire app** with a full-screen spinner and
remounted the tree. That is the "the page reloads" bug.

Both viewers now set `suspense={false}`.

### 6.3 Empty array defaults in query destructuring

```js
const { data: connections = [] } = useGetConnectionsQuery();
```

While the query is skipped or unanswered, `data` is `undefined` and this
default runs — producing a **new array on every render**. Any effect
depending on it re-runs every render, sets state, renders again. React:
"Maximum update depth exceeded".

Use the shared constant:

```js
import { EMPTY_ARRAY } from '../utils/emptyArray';
const { data: connections = EMPTY_ARRAY } = useGetConnectionsQuery();
```

Twenty call sites were fixed this way.

### 6.4 The decision model's API key

`backend/document_intelligence/decision_model.py` reads `DECISION_API_KEY` /
`TYPESAFE_API_KEY` — but the runtime settings store and the container
configure the key as **`JEV_API_KEY`**. The two clients disagreed about
whether the model was configured, and the document-intelligence one silently
fell back to the offline heuristic. Both read the same names now.

### 6.5 The decision gateway's question types

`boolean`, `choice`, `score`. **Not `number`** — sending a numeric question
is a 400, and it fails silently by disabling the model path.

---

## 7. A suggested order of work

| # | Task | Size | Why first |
|---|---|---|---|
| 1 | Capture row evidence at SQL execution | small | everything else needs the data |
| 2 | Shape it as a `citation_details` entry | small | reuses the whole UI contract |
| 3 | Render the row set in the Sources modal | small | the reader sees the evidence |
| 4 | Persist it (`memory.py` already supports it) | small | a reloaded chat keeps the evidence |
| 5 | Hydrate it in the frontend | small | same as the document path |
| 6 | `evidence` → `citation_details` in the chat bubble | medium | inline markers |
| 7 | A table-level viewer | large | optional — the Sources modal may be enough |

Steps 1–5 are the parity work. Step 6 makes it inline. Step 7 is polish.

---

## 8. Where to verify

| Check | Command |
|---|---|
| Document citations persist | `node FRONTEND/dashboard/scripts/verify-reload-citations.mjs` |
| The drawer paints the highlight | `node FRONTEND/dashboard/scripts/verify-citation-panel.mjs` |
| Answer quality (the real gate) | `docker exec spxbiai-api-api-1 sh -c 'cd /app && python -m document_intelligence.run_answer_quality_eval'` |
| Backend tests | `.venv-backend/bin/pytest BACKEND/api/backend/document_intelligence/tests/ -q` |
| The console is clean | `node FRONTEND/dashboard/scripts/verify-console-clean.mjs` |

The answer-quality eval is the one that matters: it measures answer
correctness, abstention correctness, citation grounding and citation coverage
against a gold set. **A database change that adds citations must not move
those numbers.**

---

A guided script for showing a developer how the document pipeline presents
its data, so they can build the same for databases.

**Time:** ~15 minutes.
**Before you start:** the API (`localhost:8002`) and the dev server
(`localhost:30036`) must be up. Sign in as `testadmin@testco.com`.

Every step below is a *thing the reader sees*, followed by *the code that
produces it*. Do the demo and the code in that order — the reader should
always see the behaviour first, then learn where it lives.

---

## 9. Demo walkthrough

The "show it" half of this guide. Each step is *what the reader sees*, then
*the code that produces it*.

### Step 0 — The one-picture version

Open a chat with a document answer (`/chat/37`). You will see:

1. the answer text
2. inline pills like `DeepLearning_Go… pp. 532–537`
3. a "Sources 3" button
4. clicking a pill opens a **right-hand panel** with the page image and a
   **violet highlight** on the exact words the answer used

**That is the whole product idea:** an answer you can check. Every number,
every claim, every quoted sentence points at the place it came from.

**Say this to the developer:**

> "For a database, the same thing has to be true. When I ask 'top 5 products
> by units sold', I want to see *which table*, *which columns*, and *the rows
> behind the number* — not just the number. Right now we give them the number
> and nothing else. Your job is to close that gap."

---

### Step 1 — Upload, and watch it index

**What the reader sees**

Go to Sources → New connection → Document. Drop a PDF.

- The drop zone says exactly what is accepted: *"PDF, DOCX, or XLSX · max
  100MB each · multiple files on one connection"*
- Drop it, name the connection, save
- The card switches to an **ingest progress** state with a percentage, a
  named step, and a page count

**The code**

| What | Where |
|---|---|
| Drop zone | `FRONTEND/dashboard/src/components/DocumentConnectionForm.jsx:435-479` |
| Accepted types + size cap | `FRONTEND/dashboard/src/utils/documentConnection.js:7-9` |
| Upload call | `FRONTEND/dashboard/src/utils/documentIntelligenceApi.js:66` |
| Backend upload endpoint | `BACKEND/api/backend/routers/connections.py:173` |
| Size cap | `BACKEND/api/backend/routers/connections.py:156` |
| Progress UI | `FRONTEND/dashboard/src/components/DocumentIngestActivity.jsx` |
| Polling | `GET /connections/{id}/ingest-status` every 1.5 s |

**The shape to copy for a database:** the *progress* component. A database
connects in a second, so there is no ingest — but the **table discovery
step** is the analogue. When a database connects, we fetch its catalog. Show
that as a step: *"Reading schema — 42 tables, 380 columns."* Same component,
different steps.

---

### Step 2 — The answer, and what it carries

**What the reader sees**

Ask the chat a question about the document. The answer arrives with:
- inline `[PDF + N]` markers
- a "Sources 3" button

**The code**

`BACKEND/api/backend/document_intelligence/answer.py:68` — the `AnswerResult`:

| Field | What it holds |
|---|---|
| `citations` | label strings, e.g. `book.pdf p.12 l.3` |
| `citation_details` | **the authoritative structured list** |
| `table_cell_citations` | full cell pins |
| `chunk_ids` | the chunk ids behind the citations |

A `citation_details` entry (`answer.py`, `ordered_source_citations()`):

```python
{
  "rank": 1,                  # what "[PDF + 1]" resolves to
  "score": 12.06,
  "score_is_probability": False,
  "chunk_id": "abc123",
  "job_id": "...",            # which document
  "filename": "book.pdf",
  "connection_id": 4,
  "citation": "book.pdf p.12 l.3",
  "page_start": 12,
  "page_end": 14,
  "heading_text": "15.2 Transfer Learning",
  "text_preview": "...",
  "block_ids": ["b1", "b2"],
  "passages": [               # the stored geometry — the highlight
    {"page_number": 12, "bbox": {...}, "text": "...",
     "blocks": [{"bbox": {...}, "text": "..."}]}
  ]
}
```

**The database equivalent — this is the answer to "what is a chunk for a
database?":**

```python
{
  "rank": 1,
  "chunk_id": "rowset:walmart_sales:1",   # a stable id for the row set
  "filename": "walmart_sales",             # the table, in the filename slot
  "connection_id": 1,
  "citation": "walmart_sales (public)",    # the label
  "page_start": None,                      # no pages
  "heading_text": "top 5 products by units sold",
  "text_preview": "product_id | units_sold\n12 | 340\n...",
  "passages": [],                          # no geometry
  "evidence": {                            # NEW — the database evidence
    "kind": "rowset",
    "table": "walmart_sales",
    "schema": "public",
    "columns_used": ["product_id", "units_sold"],
    "row_count": 5,
    "sample_rows": [...],
    "sql": "SELECT product_id, units_sold FROM walmart_sales
            ORDER BY units_sold DESC LIMIT 5"
  }
}
```

**Keep the field names.** That is the whole trick: the UI does not need to
know whether it is showing a page or a row set. `page_start: null` and
`passages: []` are already handled — the reader sees the source without a
page label, and the "Open passage" button simply does not appear.

---

### Step 3 — The Sources list (this is the screen to copy)

**What the reader sees**

Click "Sources 3". A modal opens titled **"Sources & Evidence"**. Each row has:

- a numbered circle (1, 2, 3)
- the document name
- the page range in violet monospace (`pp. 532–537`)
- the section heading
- **the quoted passage itself**, in the card
- an **"Open passage"** button

**The code**

`FRONTEND/dashboard/src/components/DocumentSourcesModal.jsx:96-160` renders
the rows. `FRONTEND/dashboard/src/components/DocumentEvidenceSnippet.jsx`
renders the quoted passage.

**The database equivalent:** the same modal, same row shape, but the body of
the card is a small table of the sample rows instead of a quoted passage:

```jsx
if (citation.evidence?.kind === 'rowset') {
  return <RowSetSnippet rows={citation.evidence.sample_rows}
                        columns={citation.evidence.columns_used}
                        sql={citation.evidence.sql} />;
}
```

**Do not build a second modal.** Reuse `DocumentSourcesModal` — it already
iterates `normalizeCitations()`, and a citation with no page renders fine.

---

### Step 4 — The passage drawer (the highlight)

**What the reader sees**

Click "Open passage". A panel slides in from the right. It shows:

- the document name, the page range, the retrieval score
- a pager (`p. 536 of 537`)
- **the page image, filling the panel**
- **a violet rectangle over exactly the quoted words**
- the extracted passage as text above the image

**The code**

`FRONTEND/dashboard/src/components/DocumentPassageDrawer.jsx`.

The three things to understand:

1. **The highlight comes from stored geometry**, not from re-finding the
   text. `citation.passages[].blocks[].bbox` are the coordinates Docling
   recorded during OCR. `highlightRectsFromStoredGeometry()` scales them to
   the rendered size.
2. **One page at a time.** The runway is a horizontal flex row whose children
   are pinned with `min-w-full` + `flex-shrink-0` + `snap-start`.
3. **`suspense={false}`** on both `<Document>` and `<Page>`. react-pdf
   defaults `suspense` to true, which unwinds to the app's only
   `<Suspense>` boundary — at the route level — and remounts the entire app.
   That was the "the page reloads" bug. See §6.2 of the parity guide.

**The database equivalent:** there is no page image, so **do not reuse this
component.** A table is not a page. The row set in the Sources modal is the
evidence. If you later want an in-line view, build a `RowSetDrawer` — a
table plus the SQL that produced it.

---

### Step 5 — It survives a reload

**What the reader sees**

Hard-refresh the chat. The answer, the pills, the Sources list and the
highlight are all still there.

**The code**

The backend persists a document answer **twice**:

- `message_type=bot` — the bubble
- `message_type=assistant` — the row carrying the citations

The citations live in `thought_process.engine.blocks` where
`block_type == "citation"`.

- Persisted: `BACKEND/api/backend/nlsql/agent_core/memory.py:94`
  (`_citation_block_payload`)
- Hydrated: `FRONTEND/dashboard/src/components/ChatInterface.jsx:139`
  (`citationListFromThoughtProcess`)
- De-duplicated: `ChatInterface.jsx:733` and `:771`
  (`dropAssistantWhenBotTwinExists` / `dropTwinWithoutEvidence`)

**The database equivalent is nearly free.** `persist_assistant_turn` already
accepts `citations` and `table_cell_citations`. The NL-SQL path already calls
it — `BACKEND/api/backend/services/agent_stages/nl_sql_pipeline.py:347` —
without passing either:

```python
await persist_assistant_turn(
    db_session_id, final_response,
    sql_query=generated_sql or None,
    chart_data=None, db=db,
    # citations=...              <-- add this
    # table_cell_citations=...   <-- add this
)
```

That is the whole persistence gap: one keyword argument.

---

### Step 6 — Show the gap, side by side

Now ask the chat a **database** question. The answer is a table of numbers
and — this is the point — **no Sources button, no evidence, nothing to
check.**

**Say this:**

> "Same question, same chat, and the document answer proves itself while the
> database answer does not. Everything you just saw — the pill, the Sources
> list, the passage, the highlight, the reload — the database version needs
> the same set. Except: no page, no highlight. The page becomes *the table
> and the rows*."

---

### Step 7 — The plan

The full plan is in `docs/DATABASE_PIPELINE_PARITY.md` §5 and §7. The
short version:

| # | Task | File | Size |
|---|---|---|---|
| 1 | Capture the row evidence at execution | `backend/nlsql/post_graph/executer.py` (`executer_node`) | small |
| 2 | Shape it as a `citation_details` entry | new `build_row_evidence()` | small |
| 3 | Render the row set in Sources | `DocumentEvidenceSnippet.jsx` | small |
| 4 | Pass `citations=` when persisting | `services/agent_stages/nl_sql_pipeline.py:347` | small |
| 5 | Hydrate it in the chat bubble | `ChatInterface.jsx` | small |
| 6 | `evidence` → `citation_details` inline markers | the synthesiser | medium |

**Step 1 is the one to start with.** `executer_node` already has the SQL and
the rows in hand; nothing needs a new query.

Two helpers that make step 2 trivial — **do not write a second SQL parser**:

| Need | Existing |
|---|---|
| tables the query reads | `_extract_referenced_tables_ast()` — `backend/services/sql_guardrails.py:489` |
| columns the query references | `_ast_column_refs()` — `sql_guardrails.py:704` |

---

### Step 8 — What NOT to build

| Do not | Why |
|---|---|
| Port the answerability gate to databases | It exists because BM25 might return irrelevant passages from a static document. A live query either returns the rows or it does not. The graph already handles the empty/ambiguous case. |
| Build a second Sources modal | `DocumentSourcesModal` already renders any citation. A citation with no page renders fine. |
| Reuse `DocumentPassageDrawer` | It renders a PDF. A database needs a different viewer, or none. |
| Write a regex SQL parser | The repo already parses every query with sqlglot. A second parser is the defect class the audit flagged. |
| Turn off read-only to make the query work | Read-only is enforced in four layers (session `default_transaction_read_only`, MySQL `SESSION TRANSACTION READ ONLY`, the sqlglot allow-list, the keyword block-list). Fix the query, not the guardrail. |

---

### Reference: the demo's moving parts

| Screen | Component |
|---|---|
| Upload drop zone | `DocumentConnectionForm.jsx` |
| Ingest progress | `DocumentIngestActivity.jsx` |
| Sources modal | `DocumentSourcesModal.jsx` |
| Quoted passage | `DocumentEvidenceSnippet.jsx` |
| Inline pill | `DocumentCitationChip.jsx` |
| Passage drawer + highlight | `DocumentPassageDrawer.jsx` |
| Citation model | `utils/documentCitations.js` |
| Blob cache | `utils/pdfBlobCache.js` |

---

## 10. Companion docs

| Doc | Use for |
|---|---|
| `docs/audit/ARCHITECTURE_AND_DEFECTS.md` | the nine-subsystem map and the recurring defect classes |
| `docs/handbooks/nlsql-implementation/implementation/simple-nlsql-frontend-handbook.md` | the NL-SQL SSE contract |
| `docs/handbooks/dashboards/ux/answer-presentation-frontend-handbook.md` | caption vs table vs chart |
| `docs/handbooks/kb-governance/grounding-table-ambiguity-frontend-handbook.md` | table grounding interrupts |
| `docs/proactive-engine-unified-chat.md` | how a chat question reaches the document or DB branch |
| `docs/TALK_TRACK.md` | the same thing as a script you can read aloud to someone |

> The files under `docs/handbooks/` are present on disk but **not tracked by
> git** (the repo's `.gitignore` excludes `*.md` below `docs/`). This guide
> lives at `docs/*.md` precisely so it *is* tracked and can be shared.
