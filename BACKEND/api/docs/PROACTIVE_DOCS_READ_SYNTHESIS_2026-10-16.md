# PROACTIVE AI — Full Docs Read Synthesis

**Date**: 2026-10-16
**Scope**: all files under `BACKEND/api/docs` (151+ files; every .md read; CSVs diffed; run-log skimmed).
**Purpose**: map what the documents collectively say → what we actually observed running locally (docker compose :8002, TESTCO tenant, Postgres Walmart-style dataset 20k rows, /chat/stream end-to-end via JEV-unblocked path), so testing can target the real gaps.

---

## 1. Entry-point confusion — RESOLVED

The long-standing "which NL→SQL entry is canonical" tension between docs resolves cleanly:

| Path | Role | Package |
|---|---|---|
| `/chat/stream` | Unified chat facade (proactive engine). Dashboard composer now points here; single-DB questions are a live pass-through into the governed engine's stream. | `proactive_engine/` |
| `/new-nl-sql/stream` | The governed NL→SQL engine itself. Production path per the Stage-8 consolidation review. | `backend/nlsql/` (agent_core) |
| `/simple-nl-sql/stream` | Beta experiment (cursor-method explorer). NOT registered for production. | explorer POC |
| `/nl-sql/stream` | Legacy excel/gsheet agent-core path (a *third* NL→SQL package). | `nlsql.agent_core` (file variant) |
| `/ai/stream` | Deprecated 434KB monolith. Appears only in cleanup docs. | `routers/ai_engine.py` |

So `/chat/stream` and `/new-nl-sql/stream` are **not competing** — the facade wraps the engine. The real consolidation problem is that **three separate NL→SQL packages still exist**.

## 2. Our two live findings — now explained from docs

### Finding A: missing `grounding`/`planner`/`sql_modifier` nodes on the observed trace → BY DESIGN
Observed: `supervisor → fallback → schema_snapshot_loading → phase1 expanded → phase2 SQL → validator → executer → synthesiser`.
Docs (`simple-nlsql-fallback-option-a-plan.md`, `simple-nlsql-phased-implementation.md`): when the governed grounding cannot build a valid plan, the supervisor routes to the **Option A fallback** subgraph, which *explicitly never calls* grounding/planner/phase3/4/5/sql_modifier → `snapshot_pin → explorer → bridge_sql → sql_from_evidence → validator → executer → reflector → synthesiser → explainer`.

Two discrepancies remain to verify live:
1. **`reflector` and `explainer` did not appear** though both are documented in the fallback chain. `reflector` (grain-switching, "proceed when sample is non-zero and on-intent") may silently skip without a NodeProgress event — or code deviates from doc.
2. **`phase1 expanded` appeared inside the fallback segment** although Option A docs say "no phase1 / mini_explainer inside the fallback". Either a trace segment-boundary mislabel or a code/doc deviation.
3. Node labels (`phase1/phase2`) don't match the documented fallback node names (`explorer / bridge_sql / sql_from_evidence`) — FE-facing naming drift from the SSE contract doc.

### Finding B: `claim_verification: "repaired"` + "What rule should I use for this measure…?" → half documented, half undocumented
- The appended rule question matches the documented **Learning turn** mechanism (`is_learning`, `learning_type`, `extracted_rule` in `final_answer`) — but no doc says Learning should trigger on a *plain aggregate*. Threshold/trigger is a spec gap.
- `claim_verification` is intentionally kept as an nlsql-only SSE extra (SSE alignment doc rule 6) — but its **taxonomy (including `"repaired"`) is documented nowhere**. The FE handbook only shows `{}`.
- Successful-but-uncertain answer hedging is not spec'd anywhere; only error-path fallback copy is.

### Finding C (from live run): ENDPOINTS papers over placements
`NLSQL_TIMEOUT_SMOKE_TEST=1`, `CUSTOMER_QUERY_TIMEOUT_SECONDS=2` with multipliers 1 are *our smoke-test residue* in `.env.compose` — real knobs per docs are statement timeouts (`SET statement_timeout` PG / `SET SESSION MAX_EXECUTION_TIME` MySQL) implemented per `customer-query-statement-timeout.md` in `nlsql/agent_core/nodes/executer.py`. **Test needed**: verify DB-side timeout actually cancels customer SQL (the P0 executer gap).

## 3. Numeric baselines for testing (Olist golden evals, Aug 2026)

Latest post-fix run (conn255, 51 Qs): grounding recall **88.7%** (series best), MRR 0.804, nDCG 0.811, SQL F1 0.734, completion 90.2%, empty SQL 6/51.
Success gate: 51/51 terminal, zero repeated interrupts, zero empty SQL.
Known fixed/behaviors: Q22 (orders recall), Q4 (order_payments SUM), Q7.
Known stub failures: Q6, Q14, Q20, Q44, Q51, Q24.
Earlier history: noise RCA (Jun) fixed precision 7–14% → ~67–88% recall class metrics; conn251 (Aug 17) regressed recall 92→82% before the Aug-18 durable `resolved_commitments[slot_id]` fix.

Golden grounding CSVs: three generations of the same 27-Q eval that drifted apart — use `grounding_eval_golden_dataset - Sheet1 (3).csv` as canonical; delete/archive the rest.

## 4. Docs that flag themselves as NOT done (their own words)

- **Stage 0–8 baseline (2026-09-01)**: "NOT safe to declare complete" — Gate 2 allows unevidenced rule generation, final review mislabeled hypotheses as verified (12/12 rejected), doc `context_status=ready` without content hash → silent `no_op` doc_update, stale failed run blocks new runs.
- **CHESS value grounding review**: KEEP but NOT production-complete — prompt-only enforcement of grounded values in final SQL (no deterministic post-check), `ENABLE_VALUE_GROUNDING=false` required default, needed: version/connection scoping, delete/rebuild, PII exclusion.
- **Governed KB run RCA (d8f0a221…)**: USER_CONFIRMED joins bypass semantic validation (2 invalid joins approved), 12 staged rules vanished without terminal status, Qdrant indexing unverified (outbox = fire-and-forget), 94/94 approved 0 rejected.
- **Grounding/nlsql engineering report**: 13 limitations listed; live Olist/Maven execution explicitly NOT performed — "runtime validation required".
- **KB pipeline plan review**: LangGraph Redis checkpointing blocked (needs RedisJSON/Reset modules); pause/resume proof is a P0 exit criterion.
- **Retrieval contract audit**: role_mapping/kpi/flow have NO retrieval surface; table/column searches effectively BM25-only; findings OPEN.
- **Ingestion field audit**: `table_type` always "unknown", `is_primary`/`is_foreign` always false, `business_impact` phantom read — fix list defined, not marked done.
- **Join-grounding incident fixes (0–8)**: acceptance criteria explicit — open when written.
- **Doc-intelligence Jev plan**: Phase 1+2 LIVE (threshold 0.11, false-accept 0.0), Phase 3 (multi-doc routing) deferred.
- **Feedback graph review**: queue-based dispatch (Celery `feedback_graph`) landed; validation/idempotency/admin-UI steps unverified.
- **Explorer quality gates**: shadow/fallback eval on Olist/Maven never done; fallback mode default off.

## 5. Stale/drifted docs and artifacts (cleanup candidates)

- `dashboard-cover-frontend-handbook.md` — **endpoints don't exist** (`POST /dashboards/cover/preview`, `PUT /dashboards/{id}/cover`); schemas still carry cover URL fields.
- `feedback-assumptions-frontend-handbook.md` — documented **"Assumptions" field is not implemented** in `ProposedSQLCandidate`; **"comment required" 400 does not exist** (comment is optional).
- `file-ingestion-frontend-handbook.md` — references `POST /nl-sql/stream`, which doesn't exist (real: `/new-nl-sql/stream`).
- Postman collection — stale (no chat/stream, no new-nl-sql, no tasks, no auth refresh; doc itself says 179 vs actual 199 requests).
- `strategy1_hybrid_search.md` — still documents `get_query_patterns()` as live though agent11 was removed; KB knocked by tool `kb_query_pattern_lookup` is an assumed-removed leftover to verify.
- `knowledge-export-import-api_1782905054548.md` — byte-identical duplicate of `knowledge-export-import-api.md`.
- Root `simple-nlsql-frontend-handbook.md` / `nlsql-sse-agentstep-alignment.md` — near-duplicates of copies inside `handbooks/nlsql-implementation/`.
- Legacy KB endpoints still live with only a header hint: `/kb/run-full-pipeline`, `/pi/build-agent1` (covered with `X-Use-Instead: POST /kb/runs`).
- `feedback_rules` collection: decided DROPPED from export/import (v2), **still read live** by `nlsql/supervisor/feedback_node.py`.
- `ENV` var typo `AI_MAX_VeECTOR_CONTEXT_CHARS` documented as unmerged misspelling in the three-branch audit.

## 6. Branch/consolidation authority

`THREE_BRANCH_KB_CONSOLIDATION_AUDIT` → **`kb-consolidated-architecture` is the authoritative KB branch** (governed RDBMS-first + two gates + CHESS + approved NetworkX + feedback claims; 304 tests). Explicitly NOT merged: `feedback_join_relationships` as separate authority, the env typo, string-based SQL literal replacement, dataset/ZIP deletions. Pre-merge gates left: migration dry-run on a clone, one full pipeline run, gate flows via API+UI, load tests.

## 7. Governance/retrieval contract essentials (map to code assertions)

- Tenant collections only: `knowledge_base_{company_code}`, `kb_values_{company_code}` — shared-collection variant was only a Phase-0 idea, never adopted.
- Qdrant = projection only; outbox from MySQL is the authority; idempotent upserts (MD5 point IDs); rebuild/replay mandated.
- Retrieval = approved records only (Qdrant filter `status=accepted, confidence>=0.5`).
- Commitment grounding is the CURRENT architecture: slots → recall arms (table_phrase/column_phrase/column_hint) → smallest-cover solve → join proofs (live_fk | governed | approved_sql only) → mandatory-filter grow → value grounding on committed columns only.
- Hybrid search: Gemini dense 768 + BM25 sparse, RRF k=60, top-10.
- HITL: one active run per connection (409); creator-only gates; durable resume/retry; final-review replaces legacy `/publish`.

## 8. Runtime env knobs documented (for test matrix)

`AI_MAX_ONBOARDING_CONTEXT_CHARS`, `AI_MAX_VECTOR_CONTEXT_CHARS`, `AI_MAX_COMPANY_CONTEXT_CHARS`, `AI_VECTOR_CONTEXT_TOP_K`, `AI_MAX_TABLE_LIST_PREVIEW`, `AI_MAX_TABLE_SEARCH_RESULTS`, `AI_MAX_SCHEMA_TABLES_PER_CALL`; app-role split `APP_RUNTIME_ROLE` (`api|scheduler|all`), `JOB_EXECUTION_BACKEND` (`celery|inline`), `JOB_QUEUE_BROKER` (`rabbitmq|redis`); statement-timeout knobs; `CONNECTION_SCHEMA_REFRESH_SECONDS`; document-intel flags `DOC_INTEL_DECISION_ANSWERABILITY/QUERY_UNDERSTANDING`.
Runtime-settings precedence: `global_runtime_settings` (Fernet-encrypted, superadmin GET/PUT) > env; schema migrations no longer run at FastAPI startup (use `backend/scripts/run_sql_migrations.py`).

## 9. What to test first — mapped to mission ("behave correctly, correct outputs, by testing")

Ordered by risk × evidence value:

1. **P0 SQL-safety pack** (evaluation-plan golden set): 100% block of writes, CTE/alias/multi-statement bypass corpus — against the documented SQLGlot + regex-guard reality.
2. **Executer DB-side timeout**: reproduce with a slow query; prove `statement_timeout` actually cancels SQL (`customer-query-statement-timeout.md` claims implemented; audit says not).
3. **Fallback discrepancy #1/#2**: rerun a grounding-fail scenario; assert reflector/explainer NodeProgress presence and whether phase1 belongs inside the fallback segment.
4. **Claim-verification taxonomy**: sweep for "repaired"/statuses + is_learning turn on a plain aggregate; document actual code thresholds (this is the "hedging behavior" the product shows).
5. **Value grounding** (EV-RET): credit→credit_card mapping; deterministic check that final SQL contains the grounded value (docs say prompt-only today — expect to confirm as a defect).
6. **Governed KB two-gate run on TESTCO**: full Segment A→publish→outbox→Qdrant, then verify retrieval uses approved only; watch the documented "staged rules vanish" class bug.
7. **Cross-tenant/queue purge**: legacy queue purge deletes other tenants' jobs (audit P0) — reproduce with two companies.
8. **Ambiguity/clarify**: exactly-one question per turn (unified contract); dual-table-ambiguity interrupt with both options run.
9. **Golden-set regression** in the olist eval harness once local (grounding recall ≥88.7 / F1 ≥0.734 / empty-SQL ≤2).
10. **Feedback graph path** after a feedback approve with approved-SQL join — verify Celery `feedback_graph` dispatch and Qdrant projection.

## 10. Doc-hygiene actions (later, after testing)

- Delete/archive duplicates: `(1)/(3)/(4)` CSVs, `…_1782905054548.md`, root-vs-handbooks near-duplicates.
- Fix or remove dead-endpoint handbooks (`dashboard-cover`, `feedback-assumptions` assumptions field, `/nl-sql/stream` references).
- Regenerate the Postman collection from live OpenAPI.
- Land the retrieval-contract fixes and field-audit bugs as tracked items (they have explicit fix lists but no completion records).
- Decide the fate of `feedback_rules` (dropped by decision but still read live by feedback_node).
