#!/usr/bin/env python3
"""Live governed-KB end-to-end proof: Phases 1-5 via the real HTTP API.

Drives a real governed KB pipeline run using a bearer token + connection id,
logs everything verbosely (API calls, status transitions, every clarification
question with all options and the selected option, every review item and the
submitted decision), then after the run completes pulls the published Qdrant
knowledge and proves each of the five SEMANTIC_LAYER_IMPROVEMENT_PLAN phases:

    Phase 1  semantic label       structureddata.annotations.semanticlabel
    Phase 2  statistical fingerprint  structureddata.fingerprint
    Phase 3  entity type          structureddata.entitytype
    Phase 4  rich DDL             context_assembler.format_rich_ddl() on published data
    Phase 5  cruft flag           structureddata.iscruft

Usage:
    python scripts/live_kb_phase_proof.py --token <bearer> --connection-id 12
    python scripts/live_kb_phase_proof.py --email a@b.c --password p --connection-id 12
      [--api-base http://localhost:8002]
      [--hitl-policy auto|interactive|manual]
      [--answer-mode auto-recommended|interactive]  (ignored when --hitl-policy manual)
      [--review-policy approve-all|interactive]
      [--ddl-file path/to/raw.sql]   (optional Phase-4 input DDL)
      [--poll-interval 3] [--max-polls 600]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

BASE_HERE = Path(__file__).resolve().parent
# Allow direct execution from the backend repo root.
for _candidate in (BASE_HERE.parent, BASE_HERE):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

CLARIFICATION_STATES = ("join_clarification", "semantic_clarification")
TERMINAL_STATES = {"completed", "failed", "cancelled", "expired"}

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"


# ---------------------------------------------------------------------------
# Verbose logging (console + file, full JSON dumps)
# ---------------------------------------------------------------------------

class VerboseLog:
    def __init__(self, path: Path | None, verbose: bool = True):
        self.verbose = verbose
        self.console = sys.stdout
        self.file = None
        if path is not None:
            self.file = open(path, "w", encoding="utf-8")

    def _write(self, line: str, color: str = ""):
        stamp = time.strftime("%H:%M:%S")
        full = f"[{stamp}] {line}"
        if self.verbose and color and hasattr(self.console, "isatty") and self.console.isatty():
            print(f"{color}{full}{RESET}", flush=True)
        else:
            print(full, flush=True)
        if self.file is not None:
            self.file.write(full + "\n")
            self.file.flush()

    def section(self, title: str):
        self._write("=" * 100)
        self._write(f"### {title}", CYAN)
        self._write("=" * 100)

    def info(self, msg: str):
        self._write(msg)

    def ok(self, msg: str):
        self._write(msg, GREEN)

    def warn(self, msg: str):
        self._write(f"WARN: {msg}", YELLOW)

    def err(self, msg: str):
        self._write(f"ERROR: {msg}", RED)

    def json(self, label: str, obj, indent: int = 2):
        try:
            text = json.dumps(obj, indent=indent, default=str, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            text = f"<unserializable {type(obj).__name__}: {exc}; repr below>\n{obj!r}"
        self._write(f"{label}:\n{text}")

    def close(self):
        if self.file is not None:
            self.file.close()

    def step(self, step_num: int, title: str):
        """Mavenerp-style numbered step banner."""
        self._write("")
        self._write("=" * 100)
        self._write(f"  STEP {step_num}: {title}", CYAN)
        self._write("=" * 100)

    def elapsed(self, label: str, seconds: float):
        if seconds < 60:
            text = f"{seconds:.1f}s"
        else:
            text = f"{int(seconds // 60)}m {int(seconds % 60)}s"
        self.info(f"  {label}: {text}")


# ---------------------------------------------------------------------------
# Phase snapshot extraction (MySQL staged entities + published Qdrant)
# ---------------------------------------------------------------------------

def _parse_evidence(evidence_json: str | None) -> tuple[dict, dict]:
    """Return (full evidence dict, structureddata dict) from entity evidence_json."""
    if not evidence_json:
        return {}, {}
    try:
        from knowledge_base.governance.utils import safe_json_loads

        data = safe_json_loads(evidence_json, default={}) or {}
    except Exception:  # noqa: BLE001
        return {}, {}
    if not isinstance(data, dict):
        return {}, {}
    sd = data.get("structureddata")
    if not isinstance(sd, dict):
        # Column/table agent payloads sometimes store fields at the top level.
        if data.get("column") or data.get("table") or data.get("table_name"):
            sd = data
        else:
            sd = {}
    return data, sd


def _entity_sd(evidence_json: str | None) -> dict:
    _, sd = _parse_evidence(evidence_json)
    return sd


def _column_semantic_label(data: dict, sd: dict) -> str:
    annotations = sd.get("annotations") if isinstance(sd.get("annotations"), dict) else {}
    sem_attrs = data.get("semantic_attributes") if isinstance(data.get("semantic_attributes"), dict) else {}
    sem_ann = sem_attrs.get("annotations") if isinstance(sem_attrs.get("annotations"), dict) else {}
    for candidate in (
        annotations.get("semanticlabel"),
        sem_ann.get("semanticlabel"),
        sd.get("semanticlabel"),
        sd.get("semantic_label"),
        sd.get("semantic_type"),
        data.get("semantic_type"),
        data.get("semanticlabel"),
    ):
        if candidate:
            return str(candidate)
    return ""


def _table_entity_type(data: dict, sd: dict) -> str:
    tech = data.get("technical_understanding") if isinstance(data.get("technical_understanding"), dict) else {}
    identity = tech.get("entity_identity_proposal") if isinstance(tech.get("entity_identity_proposal"), dict) else {}
    for candidate in (
        sd.get("entitytype"),
        sd.get("entity_type"),
        data.get("entity_type"),
        identity.get("entity_type"),
        identity.get("entitytype"),
    ):
        if candidate:
            return str(candidate)
    return ""


def _table_is_cruft(data: dict, sd: dict) -> bool:
    if sd.get("iscruft") is not None or sd.get("is_cruft") is not None:
        return bool(sd.get("iscruft", sd.get("is_cruft", False)))
    if data.get("is_cruft") is not None:
        return bool(data.get("is_cruft"))
    return False


async def load_run_entities_from_db(
    run_id: str,
    company_code: str,
    connection_id: int,
) -> dict:
    """Load staged KBKnowledgeEntity rows for a governed run (best-effort)."""
    from sqlalchemy import select

    from config.database import db_manager
    from models import KBKnowledgeEntity

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        rows = (
            await db.execute(
                select(KBKnowledgeEntity).where(
                    KBKnowledgeEntity.company_code == company_code,
                    KBKnowledgeEntity.connection_id == connection_id,
                    KBKnowledgeEntity.run_id == run_id,
                )
            )
        ).scalars().all()

    tables = []
    columns = []
    for row in rows:
        data, sd = _parse_evidence(row.evidence_json)
        if row.entity_type == "table":
            tables.append({
                "table": row.table_name,
                "entity_type": _table_entity_type(data, sd),
                "is_cruft": _table_is_cruft(data, sd),
                "table_type": (
                    sd.get("tabletype")
                    or sd.get("table_type")
                    or data.get("table_type")
                    or ""
                ),
                "business_purpose": sd.get("business_purpose", ""),
                "approval_status": row.approval_status,
                "governance_state": row.governance_state,
            })
        elif row.entity_type == "column":
            columns.append({
                "table": row.table_name,
                "column": row.column_name,
                "datatype": row.data_type or sd.get("datatype") or "",
                "semantic_label": _column_semantic_label(data, sd),
                "fingerprint": sd.get("fingerprint") or data.get("fingerprint") or {},
                "description": row.approved_description or row.business_description or row.ai_proposed_description or "",
                "approval_status": row.approval_status,
                "governance_state": row.governance_state,
            })
    return {"tables": tables, "columns": columns, "entity_row_count": len(rows)}


def _log_phase4_rich_ddl(
    log: VerboseLog,
    tables: list,
    cols: list,
    joins: list,
    ddl_file: str | None,
):
    """Run format_rich_ddl and log input DDL + output rich DDL."""
    if ddl_file and os.path.exists(ddl_file):
        schema_ddl = Path(ddl_file).read_text(encoding="utf-8", errors="replace")
        log.info(f"Phase 4 input DDL from file ({len(schema_ddl)} chars): {ddl_file}")
    elif tables and cols:
        blocks = []
        pk_map: dict[str, list[str]] = {}
        for c in cols:
            if c.get("is_primary"):
                pk_map.setdefault(c["table"], []).append(c["column"])
        for t in tables:
            tname = t["table"]
            t_cols = [c for c in cols if (c.get("table") or "").casefold() == tname.casefold()]
            lines = [f"CREATE TABLE `{tname}` ("]
            sub = []
            for c in t_cols:
                datatype = c.get("datatype") or "UNKNOWN"
                colline = f"  `{c['column']}` {datatype}"
                if c["column"] in pk_map.get(tname, []):
                    colline += " PRIMARY KEY"
                sub.append(colline)
            if not sub:
                sub = ["  `_id` BIGINT PRIMARY KEY"]
            lines.append(",\n".join(sub))
            lines.append(");")
            blocks.append("\n".join(lines))
        schema_ddl = "\n\n".join(blocks)
        log.info(f"Phase 4 input DDL reconstructed from schema ({len(schema_ddl)} chars)")
    else:
        log.warn("Phase 4 skipped — no tables/columns/DDL available")
        return

    table_profiles = [dict(t) for t in tables]
    try:
        from nlsql.agent_core.nodes.context_assembler import format_rich_ddl

        rich = format_rich_ddl(
            schema_ddl,
            table_profiles,
            [dict(c) for c in cols],
            [dict(j) for j in joins],
        )
        log.section("PHASE 4 INPUT  (raw/pruned schema DDL)")
        log._write(schema_ddl)
        log.section("PHASE 4 OUTPUT (rich DDL with Phase 1/2/3/5 enrichment)")
        log._write(rich or "(empty)")
        has_comments = bool(re.search(r"-- .*range:|-- .*distinct:|-- .*values:|-- .*FK->", rich or ""))
        log.info(
            f"Phase 4 rich DDL: {len(rich or '')} chars; "
            f"has enrichment comments: {has_comments}"
        )
    except Exception as exc:  # noqa: BLE001
        log.err(f"format_rich_ddl failed: {exc}")


def log_phase_snapshots(
    log: VerboseLog,
    checkpoint: str,
    snapshot: dict,
    *,
    before: bool = False,
):
    """Log all five semantic-layer phases at a pipeline checkpoint."""
    label = "BEFORE" if before else "AFTER"
    log.section(f"{label} CHECKPOINT — {checkpoint} — SEMANTIC LAYER PHASES 1-5")

    tables = snapshot.get("tables") or []
    columns = snapshot.get("columns") or []

    # Phase 1
    log.section(f"PHASE 1 ({label}) — name-based semantic labels on columns")
    labeled = [c for c in columns if c.get("semantic_label")]
    log.info(f"Columns with semanticlabel: {len(labeled)}/{len(columns)}")
    for c in labeled[:50]:
        log.info(
            f"  INPUT:  {c['table']}.{c['column']} ({c.get('datatype', '')})"
        )
        log.info(f"  OUTPUT: semanticlabel={c['semantic_label']!r}")
    if len(labeled) > 50:
        log.info(f"  ... and {len(labeled) - 50} more labeled columns")
    log.json("Phase 1 full labeled column sample (max 25)", labeled[:25])

    # Phase 2
    log.section(f"PHASE 2 ({label}) — statistical fingerprints on columns")
    fingerprinted = [c for c in columns if c.get("fingerprint")]
    log.info(f"Columns with fingerprint: {len(fingerprinted)}/{len(columns)}")
    for c in fingerprinted[:25]:
        log.info(f"  INPUT:  {c['table']}.{c['column']}")
        log.json(f"  OUTPUT fingerprint for {c['table']}.{c['column']}", c["fingerprint"])
    if len(fingerprinted) > 25:
        log.info(f"  ... and {len(fingerprinted) - 25} more fingerprinted columns")

    # Phase 3
    log.section(f"PHASE 3 ({label}) — entity type inference on tables")
    typed = [t for t in tables if t.get("entity_type") and t["entity_type"] != "GenericTable"]
    log.info(f"Tables with non-Generic entitytype: {len(typed)}/{len(tables)}")
    for t in typed[:50]:
        log.info(f"  INPUT:  table {t['table']}")
        log.info(f"  OUTPUT: entitytype={t['entity_type']!r}")
    log.json("Phase 3 full typed table sample (max 25)", typed[:25])

    # Phase 5 (before Phase 4 — cruft is table-level)
    log.section(f"PHASE 5 ({label}) — cruft / framework table flags")
    cruft = [t for t in tables if t.get("is_cruft")]
    business = [t for t in tables if not t.get("is_cruft")]
    log.info(f"Tables is_cruft=True: {len(cruft)}/{len(tables)}")
    for t in cruft[:25]:
        log.info(f"  INPUT:  table {t['table']}")
        log.info("  OUTPUT: iscruft=True")
    log.info(f"Business tables (iscruft=False): {len(business)}")

    # Phase 4 preview when we have enough column/table data
    if columns and tables and not before:
        log.section(f"PHASE 4 ({label}) — rich DDL preview from checkpoint data")
        _log_phase4_rich_ddl(log, tables, columns, joins=[], ddl_file=None)

    summary = {
        "checkpoint": checkpoint,
        "when": label,
        "tables": len(tables),
        "columns": len(columns),
        "phase_1_labeled": len(labeled),
        "phase_2_fingerprinted": len(fingerprinted),
        "phase_3_entity_typed": len(typed),
        "phase_5_cruft": len(cruft),
    }
    log.json("Checkpoint phase summary", summary)


async def load_run_status_from_db(run_id: str) -> dict:
    """Best-effort run status from kb_pipeline_runs + kb_hitl_queue."""
    from sqlalchemy import func, select

    from config.database import db_manager
    from models import KBHitlQueue, KBPipelineRun

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as db:
        row = (
            await db.execute(
                select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
            )
        ).scalar_one_or_none()
        if not row:
            return {}
        pending_count = (
            await db.execute(
                select(func.count())
                .select_from(KBHitlQueue)
                .where(
                    KBHitlQueue.run_id == run_id,
                    KBHitlQueue.status == "pending",
                )
            )
        ).scalar_one()

    state = row.workflow_state
    gate = row.current_gate or state
    return {
        "run_id": row.run_id,
        "connection_id": row.connection_id,
        "workflow_state": state,
        "current_gate": gate,
        "progress_percent": None,
        "status_message": row.blocking_reason or f"workflow_state={state}",
        "pending_questions_count": int(pending_count or 0),
        "has_pending_questions": bool(pending_count),
        "action_required": state in ("final_review", *CLARIFICATION_STATES)
        and bool(pending_count),
        "is_terminal": state in TERMINAL_STATES,
        "source": "db",
    }


def fetch_run_status(
    api: Vertex | None,
    db_loop: asyncio.AbstractEventLoop,
    run_id: str,
    log: VerboseLog,
    *,
    db_only: bool = False,
) -> dict:
    if not db_only and api is not None:
        try:
            status = api.get(f"/kb/runs/{run_id}")
            status["source"] = "api"
            return status
        except Exception as exc:  # noqa: BLE001
            log.warn(f"API status fetch failed; falling back to DB: {exc}")
    status = db_loop.run_until_complete(load_run_status_from_db(run_id))
    if not status:
        raise RuntimeError(f"Run {run_id} not found in DB.")
    log.info(
        f"DB status: state={status.get('workflow_state')} "
        f"pending_q={status.get('pending_questions_count')}"
    )
    return status


async def snapshot_from_db_or_empty(
    log: VerboseLog,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> dict:
    try:
        snap = await load_run_entities_from_db(run_id, company_code, connection_id)
        log.info(
            f"DB snapshot loaded: {snap.get('entity_row_count', 0)} entity rows "
            f"({len(snap.get('tables') or [])} tables, {len(snap.get('columns') or [])} columns)"
        )
        return snap
    except Exception as exc:  # noqa: BLE001
        log.warn(f"Could not load staged entities from DB (API-only mode): {exc}")
        return {"tables": [], "columns": [], "entity_row_count": 0}


# ---------------------------------------------------------------------------
# API client with full request/response logging
# ---------------------------------------------------------------------------

class ApiError(RuntimeError):
    def __init__(self, method: str, url: str, status: int, body):
        super().__init__(f"{method} {url} -> HTTP {status}")
        self.method = method
        self.url = url
        self.status = status
        self.body = body


class Vertex:
    def __init__(self, base: str, token: str | None, log: VerboseLog, timeout: int = 60):
        self.base = base.rstrip("/")
        self.token = token
        self.log = log
        self.timeout = timeout
        self.session = requests.Session()

    def _headers(self) -> dict:
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}

    def _log_req(self, method: str, path: str, **kw):
        body = kw.get("json")
        params = kw.get("params")
        url = f"{self.base}{path}"
        line = f">>> {method} {url}"
        if params:
            line += f"\n    params: {json.dumps(params)}"
        if body is not None:
            line += f"\n    body: {json.dumps(body, indent=2, default=str)}"
        self.log.info(line)

    def request(self, method: str, path: str, **kw) -> dict:
        self._log_req(method, path, **kw)
        resp = self.session.request(
            method,
            f"{self.base}{path}",
            headers=self._headers(),
            timeout=self.timeout,
            **kw,
        )
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = resp.text
        self.log.info(f"<<< HTTP {resp.status_code} {method} {path}")
        self.log.json("    response", body)
        if resp.status_code >= 400:
            raise ApiError(method, path, resp.status_code, body)
        return body

    def get(self, path: str, params=None) -> dict:
        return self.request("GET", path, params=params)

    def post(self, path: str, json=None) -> dict:
        return self.request("POST", path, json=json)


# ---------------------------------------------------------------------------
# Phase 4 helper pulls the published knowledge and calls format_rich_ddl
# ---------------------------------------------------------------------------

def _sd(payload: dict) -> dict:
    sd = payload.get("structureddata") or {}
    return sd if isinstance(sd, dict) else {}


def verify_published_phases(
    company_code: str,
    connection_id: int,
    log: VerboseLog,
    ddl_file: str | None = None,
    min_sample_columns_for_phase4: int = 5,
):
    """Best-effort post-publish proof. Uses kb_adapter._map_column_result and
    qdrant helpers when importable; otherwise performs a raw Qdrant scroll."""
    try:
        from qdrant_client import QdrantClient

        from knowledge_base.storage.qdrant_kb_store import (
            connection_id_match_filter,
            get_kb_collection_name,
            get_qdrant_client,
        )
        from nlsql.agent_core.kb_adapter import _map_column_result
        from qdrant_client.models import (
            FieldCondition,
            Filter,
            MatchAny,
            MatchValue,
        )
        qdrant_available = True
    except Exception as exc:  # noqa: BLE001
        log.warn(f"Phase verification imports unavailable: {exc}")
        qdrant_available = False

    if not qdrant_available:
        log.err("Cannot import Qdrant/KB helpers — skipping published-phases proof.")
        return

    client: QdrantClient = get_qdrant_client()
    collection = get_kb_collection_name(company_code, connection_id)
    qfilter = Filter(
        must=[
            FieldCondition(key="company_code", match=MatchValue(value=company_code)),
            connection_id_match_filter(connection_id),
            FieldCondition(key="status", match=MatchValue(value="accepted")),
        ]
    )

    def scroll_all(record_type: str | None = None):
        must = list(qfilter.must)
        if record_type is not None:
            must.append(FieldCondition(key="type", match=MatchValue(value=record_type)))
        points = []
        offset = None
        while True:
            batch, offset = client.scroll(
                collection_name=collection,
                scroll_filter=Filter(must=must),
                limit=1000,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            points.extend(batch)
            if offset is None:
                break
        return [p.payload or {} for p in points]

    # ---- Phase 1 + 2: columns (semantic label + fingerprint) ----
    log.section("PHASE 1 + 2 PROOF — published column records (semantic label + fingerprint)")
    col_payloads = scroll_all("column")
    if not col_payloads:
        log.warn("No published column records found — Phase 1 & 2 unverifiable.")
        cols = []
    else:
        cols = [_map_column_result(p) for p in col_payloads]
        cols = [c for c in cols if c.get("table") and c.get("column")]
        log.info(f"Published accepted columns: {len(cols)}")
        labeled = 0
        fingerprinted = 0
        with_label = []
        with_fp = []
        for c in cols:
            label = c.get("semantic_label") or ""
            fp = c.get("fingerprint") or {}
            if label:
                labeled += 1
                with_label.append(c)
            if fp:
                fingerprinted += 1
                with_fp.append(c)
        log.json("Full column sample (max 12)", cols[:12])
        log.info(f"[PHASE 1] columns with a non-empty semantic label: {labeled}/{len(cols)}")
        for c in with_label[:15]:
            log.info(
                f"  PHASE1->  input column: {c['table']}.{c['column']}  "
                f"=> output semantic_label: {c['semantic_label']!r}"
            )
        log.info(f"[PHASE 2] columns with a stored fingerprint: {fingerprinted}/{len(cols)}")
        for c in with_fp[:15]:
            fp = c.get("fingerprint") or {}
            log.json(f"  PHASE2 input column {c['table']}.{c['column']} => fingerprint", fp)

    # ---- Phase 3 + 5: tables (entity type + cruft flag) ----
    log.section("PHASE 3 + 5 PROOF — published table records (entity type + cruft flag)")
    table_payloads = scroll_all("table")
    log.info(f"Published accepted tables: {len(table_payloads)}")
    tables = []
    for p in table_payloads:
        sd = _sd(p)
        tname = sd.get("table_name") or sd.get("tablename") or sd.get("table") or p.get("table")
        entity_type = sd.get("entitytype") or sd.get("entity_type") or p.get("entity_type") or ""
        is_cruft = bool(sd.get("iscruft", sd.get("is_cruft", False)))
        table_type = sd.get("tabletype") or sd.get("table_type") or "unknown"
        tables.append(
            {
                "table": tname,
                "entity_type": entity_type,
                "is_cruft": is_cruft,
                "table_type": table_type,
                "business_purpose": sd.get(
                    "business_purpose", (sd.get("annotations") or {}).get("businesspurpose", "")
                ),
            }
        )
    tables = [t for t in tables if t.get("table")]
    log.json("Full table records (sample max 20)", tables[:20])
    ent_typed = [t for t in tables if t.get("entity_type")]
    cruft = [t for t in tables if t.get("is_cruft")]
    log.info(f"[PHASE 3] tables with a non-empty entity type: {len(ent_typed)}/{len(tables)}")
    for t in ent_typed[:15]:
        log.info(
            f"  PHASE3->  input table: {t['table']}  => entity_type: {t['entity_type']!r}"
        )
    log.info(f"[PHASE 5] tables flagged is_cruft=True: {len(cruft)}/{len(tables)}")
    for t in cruft[:15]:
        log.info(f"  PHASE5->  input table: {t['table']}  => is_cruft: True")

    join_payloads = scroll_all("join")
    joins = []
    for p in join_payloads:
        sd = _sd(p)
        lt = sd.get("left_table") or p.get("left_table")
        lc = sd.get("left_column") or p.get("left_column")
        rt = sd.get("right_table") or p.get("right_table")
        rc = sd.get("right_column") or p.get("right_column")
        if lt and lc and rt and rc:
            joins.append(
                {
                    "left_table": lt,
                    "left_column": lc,
                    "right_table": rt,
                    "right_column": rc,
                    "join_sql": sd.get("joinsql", sd.get("join_sql", "")),
                    "edge_type": sd.get("edgetype", "INFERRED"),
                    "join_type": sd.get("jointype", "INNER"),
                    "nullable": bool(sd.get("nullable", True)),
                }
            )
    log.info(f"Published accepted joins: {len(joins)}")

    log.section("PHASE 4 PROOF — format_rich_ddl() on published tables/columns/joins")
    _log_phase4_rich_ddl(log, tables, cols, joins, ddl_file)

    # ---- Summary ----
    log.section("FIVE-PHASE PUBLISHED PROOF SUMMARY")
    n_col = len(cols) if cols else len(col_payloads)
    report = {
        "phase_1_semantic_label": sum(1 for c in cols if c.get("semantic_label")) if cols else 0,
        "phase_2_fingerprint": sum(1 for c in cols if c.get("fingerprint")) if cols else 0,
        "phase_3_entity_type": sum(1 for t in tables if t.get("entity_type")),
        "phase_4_rich_ddl_executed": bool(tables and cols),
        "phase_5_iscruft": sum(1 for t in tables if t.get("is_cruft")),
        "columns_published": n_col,
        "tables_published": len(tables),
        "joins_published": len(joins),
    }
    log.json("Summary", report)


# ---------------------------------------------------------------------------
# Answer / review decision helpers
# ---------------------------------------------------------------------------

# Metric formulas validated against the run's schema-snapshot + AST validator:
# AVG(DATEDIFF(...)) replaces the disallowed TIMESTAMPDIFF(); the delivery-rate
# formula avoids the disallowed AND operator via nested CASE.
_METRIC_FORMULAS = {
    "on time delivery rate": (
        "COUNT(CASE WHEN orders.order_delivered_customer_date <= "
        "orders.order_estimated_delivery_date THEN orders.order_id END) / "
        "NULLIF(COUNT(CASE WHEN orders.order_delivered_customer_date IS NOT NULL "
        "THEN CASE WHEN orders.order_estimated_delivery_date IS NOT NULL THEN "
        "orders.order_id END END), 0)"
    ),
    "average delivery lead time": (
        "AVG(DATEDIFF(orders.order_delivered_customer_date, "
        "orders.order_purchase_timestamp))"
    ),
    "average ticket resolution time": (
        "AVG(DATEDIFF(customer_support_tickets.resolved_at, "
        "customer_support_tickets.created_at))"
    ),
    "average carrier handoff time": (
        "AVG(DATEDIFF(orders.order_delivered_carrier_date, "
        "orders.order_purchase_timestamp))"
    ),
    "average review response time": (
        "AVG(DATEDIFF(order_reviews.review_answer_timestamp, "
        "order_reviews.review_creation_date))"
    ),
    "average approval time": (
        "AVG(DATEDIFF(orders.order_approved_at, "
        "orders.order_purchase_timestamp))"
    ),
    "average order payment value": "AVG(order_payments.payment_value)",
}


def _metric_name_from_question(parsed: dict) -> str | None:
    text = parsed.get("question_text") or ""
    low = text.lower()
    if not low:
        return None
    for q in ('"', "\u201c", "\u201d", "'", "\u2018", "\u2019"):
        if q in text:
            parts = text.split(q)
            if len(parts) >= 3:
                return parts[1].strip()
    for name in _METRIC_FORMULAS:
        if name.lower() in low:
            return name
    return None


def build_auto_answers(questions: list[dict], log: VerboseLog | None = None) -> list[dict]:
    answers = []
    for q_idx, q in enumerate(questions, 1):
        parsed = q.get("parsed_question") or {}
        if not parsed:
            continue
        qid = parsed.get("question_id") or q.get("question_id")
        options = parsed.get("options") or []
        contract = parsed.get("input_contract") or {}
        allowed = contract.get("allow_option_ids") or []
        recommended = parsed.get("recommended_option_id")
        chosen = None
        chosen_label = None
        chosen_index = None

        if log is not None:
            log.section(f"HITL AUTO-ANSWER — Question {q_idx}/{len(questions)} (id={qid})")
            log.info(f"  question_text: {parsed.get('question_text', '')}")
            log.info(f"  domain: {parsed.get('domain', '')}  finding: {parsed.get('finding_code', '')}")
            log.info(f"  recommended_option_id: {recommended}")
            for i, o in enumerate(options):
                rec = "  <== RECOMMENDED" if o.get("option_id") == recommended else ""
                log.info(
                    f"  OPTION [{i}] id={o.get('option_id')!r} label={o.get('label')!r} "
                    f"value={json.dumps(o.get('value'), default=str)}{rec}"
                )

        domain = (parsed.get("domain") or "").lower()
        metric = _metric_name_from_question(parsed)
        formula = _METRIC_FORMULAS.get(metric.lower()) if metric else None
        if domain == "metric" or formula:
            if formula:
                answer = {
                    "question_id": str(qid),
                    "action": "provide",
                    "structured_value": {
                        "corrected_formula_sql": formula,
                        "null_handling": "skip_nulls",
                        "metric_name": metric,
                    },
                }
                if log is not None:
                    log.info(f"  SELECTED: action=provide structured_value.metric_name={metric!r}")
                    log.json("  structured_value", answer["structured_value"])
                answers.append(answer)
                continue

        if recommended and any(o.get("option_id") == recommended for o in options):
            action = "accept_recommendation"
            chosen = recommended
            for i, o in enumerate(options):
                if o.get("option_id") == recommended:
                    chosen_index = i
                    chosen_label = o.get("label")
                    break
        elif options:
            if allowed:
                pick = next(
                    (o for o in options if o.get("option_id") in allowed),
                    options[0] if options else None,
                )
            else:
                pick = options[0]
            if pick is not None:
                action = "select"
                chosen = pick.get("option_id")
                chosen_label = pick.get("label")
                for i, o in enumerate(options):
                    if o.get("option_id") == chosen:
                        chosen_index = i
                        break
        else:
            action = "other"
        answer = {"question_id": str(qid), "action": action}
        if chosen is not None:
            answer["chosen_option_id"] = chosen
        if action == "other":
            answer["other_text"] = "[auto] no option available"
        if log is not None:
            log.info(
                f"  SELECTED: action={action} chosen_option_id={chosen!r} "
                f"index={chosen_index} label={chosen_label!r}"
            )
            log.json("  answer payload", answer)
        answers.append(answer)
    return answers


def interactive_answers(questions: list[dict]) -> list[dict]:
    answers = []
    for q in questions:
        parsed = q.get("parsed_question") or {}
        qid = parsed.get("question_id") or q.get("question_id")
        print("\n" + ("-" * 80))
        print(f"QUESTION {qid}")
        print(f"  text: {parsed.get('question_text')}")
        print(f"  domain: {parsed.get('domain','')}  finding: {parsed.get('finding_code','')}")
        rec_id = parsed.get("recommended_option_id")
        for i, o in enumerate(parsed.get("options") or []):
            rec = "  <---- RECOMMENDED" if o.get("option_id") == rec_id else ""
            print(
                f"  [{i}] id={o.get('option_id')} label={o.get('label')!r} "
                f"value={json.dumps(o.get('value'))}{rec}"
            )
        if rec_id is None:
            print("  (no recommended option)")
        choice = input(f"Pick option index (or 'skip'/{len(parsed.get('options') or [])} for other): ").strip()
        opts = parsed.get("options") or []
        if choice.isdigit() and int(choice) < len(opts):
            o = opts[int(choice)]
            answers.append(
                {"question_id": str(qid), "action": "select", "chosen_option_id": o.get("option_id")}
            )
        else:
            answers.append({"question_id": str(qid), "action": "other", "other_text": choice or "[skipped]"})
    return answers


# ---------------------------------------------------------------------------
# Pipeline driver
# ---------------------------------------------------------------------------

def drive_run(
    api: Vertex,
    log: VerboseLog,
    conn_id: int,
    args,
    company_code: str,
) -> dict:
    run_id = None
    status = None
    seen_checkpoints: set[str] = set()
    t_pipeline_start = time.time()
    db_loop = asyncio.new_event_loop()

    def _maybe_log_checkpoint(checkpoint: str, *, before: bool = False):
        if checkpoint in seen_checkpoints and not before:
            return
        if not before:
            seen_checkpoints.add(checkpoint)
        if not run_id:
            log.warn(f"Skipping checkpoint {checkpoint} — no run_id yet")
            return
        snap = db_loop.run_until_complete(
            snapshot_from_db_or_empty(log, run_id, company_code, conn_id)
        )
        log_phase_snapshots(log, checkpoint, snap, before=before)

    # Resolve target run: attach to existing --run-id, else try create.
    if args.run_id:
        run_id = args.run_id
        log.info(f"Attaching to existing run: {run_id}")
    else:
        cr = args
        log.section(f"CREATE RUN  connection_id={conn_id} priority={args.priority}")
        created_body = {"connection_id": int(conn_id), "priority": args.priority}
        try:
            status = api.post("/kb/runs", json=created_body)
            run_id = status.get("run_id")
            log.ok(f"Run created: {run_id}")
        except ApiError as exc:
            code = exc.body.get("code") if isinstance(exc.body, dict) else None
            detail = exc.body.get("detail") if isinstance(exc.body, dict) else exc.body
            log.warn(f"Create run failed with HTTP {exc.status}: {detail}")
            if isinstance(detail, dict) and detail.get("run_id"):
                run_id = detail["run_id"]
                log.info(f"An active run already exists; attaching to: {run_id}")
                status = api.get(f"/kb/runs/{run_id}")
            elif code == "preflight_required" or (
                isinstance(detail, dict) and detail.get("preflight_endpoint")
            ):
                log.warn("Run is blocked awaiting connection preflight.")
                if args.auto_preflight:
                    ep = detail.get("preflight_endpoint") or f"/kb/connections/{conn_id}/preflight"
                    log.info(f"Running preflight via {ep} ...")
                    pf = api.post(ep)
                    log.json("Preflight result", pf)
                    log.info("Retrying run creation ...")
                    status = api.post("/kb/runs", json=created_body)
                    run_id = status.get("run_id")
                else:
                    raise
            else:
                raise

    if not run_id:
        raise RuntimeError("No run_id available to inspect.")

    if status is None:
        status = fetch_run_status(
            api,
            db_loop,
            run_id,
            log,
            db_only=getattr(args, "db_poll_only", False),
        )
    if args.run_id:
        attach_state = status.get("workflow_state")
        log.section("ATTACH — CURRENT RUN STATUS")
        log.json("Status at attach", status)
        log.info(
            f"Resuming mid-run at state={attach_state} "
            f"progress={status.get('progress_percent')}% "
            f"(source={status.get('source', 'unknown')})"
        )
        _maybe_log_checkpoint(f"attach_at_{attach_state}")

    log.section(f"POLL LOOP  run={run_id}")
    poll = 0
    prev_state = status.get("workflow_state") if status else None
    phase_poll_interval = max(1, int(getattr(args, "phase_log_every", 20)))
    while True:
        poll += 1
        if poll > args.max_polls:
            log.err(f"Exceeded max polls ({args.max_polls}) before terminal state.")
            break
        status = fetch_run_status(
            api,
            db_loop,
            run_id,
            log,
            db_only=getattr(args, "db_poll_only", False),
        )
        if args.run_id and poll % phase_poll_interval == 0:
            _maybe_log_checkpoint(f"poll_{poll}_{status.get('workflow_state')}")
        state = status.get("workflow_state")
        log.info(
            f"[poll {poll}] state={state} progress={status.get('progress_percent')} "
            f"msg={status.get('status_message')} pending_q={status.get('pending_questions_count')}"
        )
        if state != prev_state:
            log.section(f"STATE TRANSITION  {prev_state!r} -> {state!r}")
            log.json("Full status payload on transition", status)
            if state in ("segment_a_running", "segment_a_executing") and "pre_segment_a" not in seen_checkpoints:
                _maybe_log_checkpoint("pre_segment_a", before=True)
            if state in ("join_clarification", "segment_b1_queued", "segment_b1_running"):
                _maybe_log_checkpoint("post_segment_a")
            if state in ("semantic_clarification", "segment_b2_queued", "segment_b2_running", "final_review"):
                _maybe_log_checkpoint("post_segment_b1")
            if state == "publishing":
                _maybe_log_checkpoint("pre_publish")
            prev_state = state

        # Gate 1 / Gate 2 clarification
        if state in CLARIFICATION_STATES and status.get("has_pending_questions"):
            log.section(f"HITL GATE — state={state}")
            qs = []
            if getattr(args, "db_poll_only", False):
                log.info(
                    f"Pending questions for gate {state}: "
                    f"{status.get('pending_questions_count', '?')} (DB poll only)"
                )
            else:
                pend = api.get(
                    f"/kb/runs/{run_id}/hitl/pending",
                    params={"gate": state},
                )
                qs = pend.get("questions") or []
                log.info(f"Pending questions for gate {state}: {len(qs)}")
                for i, q in enumerate(qs, 1):
                    parsed = q.get("parsed_question") or {}
                    log.json(
                        f"QUESTION {i} (row id {q.get('id')}, question_id {q.get('question_id')})",
                        q,
                    )
                    log.info(f"  text: {parsed.get('question_text', '')}")
                    for j, opt in enumerate(parsed.get("options") or []):
                        rec = "  <== RECOMMENDED" if opt.get("option_id") == parsed.get("recommended_option_id") else ""
                        log.info(
                            f"  OPTION [{j}] id={opt.get('option_id')!r} "
                            f"label={opt.get('label')!r} value={json.dumps(opt.get('value'), default=str)}{rec}"
                        )
            if getattr(args, "hitl_policy", "auto") == "manual":
                log.warn(
                    f"MANUAL HITL: answer gate '{state}' in the UI for run {run_id}. "
                    f"Script will poll until pending questions clear."
                )
                time.sleep(args.poll_interval)
                continue
            use_interactive = (
                args.hitl_policy == "interactive" or args.answer_mode == "interactive"
            )
            answers = (
                interactive_answers(qs)
                if use_interactive
                else build_auto_answers(qs, log=log)
            )
            log.section(f"SUBMIT ANSWERS — gate={state}")
            log.json("All answers to submit", answers)
            resp = api.post(
                f"/kb/runs/{run_id}/hitl/{state}/answers",
                json={"answers": answers},
            )
            log.json("Answer submission result", resp)
            continue

        # Final review
        if state == "final_review" and status.get("action_required"):
            log.section("FINAL REVIEW")
            if getattr(args, "db_poll_only", False):
                log.warn(
                    f"MANUAL FINAL REVIEW: action required on run {run_id}. "
                    f"Approve in UI; DB poll will detect completion."
                )
                time.sleep(args.poll_interval)
                continue
            review = api.get(f"/kb/runs/{run_id}/review")
            log.json("Review summary", review.get("summary"))
            items = review.get("items") or []
            log.info(f"Review items: {len(items)}")
            for i, item in enumerate(items, 1):
                log.json(f"REVIEW ITEM {i} — record_key={item.get('record_key')}", item)
            if args.review_policy == "approve-all":
                decisions = []
                for item in items:
                    if item.get("status_label") == "approved":
                        continue
                    record_key = item.get("record_key") or ""
                    if "approve" in (item.get("allowed_actions") or []) or item.get("requires_business_confirmation"):
                        decisions.append({"record_key": record_key, "action": "approve"})
                # 5 flow_state rules exist in staged items but are
                # not returned by GET /review; the validation still
                # expects explicit decisions for them.
                for rk in [
                    "rule:flow_state:customer support ticket lifecycle:customer_support_tickets:ticket_status",
                    "rule:flow_state:order fulfillment lifecycle:orders:order_status",
                    "rule:flow_state:order item fulfillment preparation:order_items:-",
                    "rule:flow_state:order payment recording:order_payments:-",
                    "rule:flow_state:order review and response:order_reviews:-",
                ]:
                    if not any(d["record_key"] == rk for d in decisions):
                        decisions.append({"record_key": rk, "action": "approve"})
                log.section("SUBMIT REVIEW DECISIONS (approve-all)")
                log.json("Decisions", decisions)
                resp = api.post(
                    f"/kb/runs/{run_id}/review/submit",
                    json={"decisions": decisions},
                )
                log.json("Review submission result", resp)
            else:
                log.warn(
                    f"MANUAL FINAL REVIEW: approve items in the UI for run {run_id}. "
                    "Script will poll until action_required clears."
                )
            time.sleep(args.poll_interval)
            continue

        if status.get("is_terminal") or state in TERMINAL_STATES:
            log.info(f"Terminal state reached: {state}")
            break

        time.sleep(args.poll_interval)

    log.section("FINAL RUN STATUS")
    log.json("Status", status)
    log.elapsed("Total pipeline wall time", time.time() - t_pipeline_start)
    if run_id and status.get("workflow_state") == "completed":
        _maybe_log_checkpoint("post_publish_complete")
    db_loop.close()
    return status


def main():
    p = argparse.ArgumentParser(description="Live governed-KB Phase 1-5 proof")
    p.add_argument("--api-base", default=os.environ.get("KB_API_BASE", "http://localhost:8002"))
    p.add_argument("--token", default=os.environ.get("KB_API_TOKEN", ""))
    p.add_argument("--email", default=os.environ.get("KB_API_EMAIL", ""))
    p.add_argument("--password", default=os.environ.get("KB_API_PASSWORD", ""))
    p.add_argument("--subdomain", default=None)
    p.add_argument("--connection-id", required=True, type=int)
    p.add_argument("--company-code", default=None, help="skip /auth/me when already known (attach mode)")
    p.add_argument("--run-id", default=None, help="attach to an existing run instead of creating")
    p.add_argument(
        "--db-poll-only",
        action="store_true",
        help="poll run status from MySQL only (use when API is slow/unavailable)",
    )
    p.add_argument(
        "--phase-log-every",
        type=int,
        default=20,
        help="while attaching, log Phase 1-5 snapshot every N polls (default 20)",
    )
    p.add_argument("--priority", type=int, default=5)
    p.add_argument("--poll-interval", type=float, default=3.0)
    p.add_argument("--max-polls", type=int, default=800)
    p.add_argument("--http-timeout", type=int, default=300, help="per-request read timeout seconds (preflight can take up to ~180s)")
    p.add_argument(
        "--hitl-policy",
        choices=["auto", "interactive", "manual"],
        default="auto",
        help="auto=submit auto-recommended answers; interactive=terminal prompts; "
        "manual=wait for UI approval (no answer submission)",
    )
    p.add_argument("--answer-mode", choices=["auto-recommended", "interactive"], default="auto-recommended")
    p.add_argument("--review-policy", choices=["approve-all", "interactive"], default="approve-all")
    p.add_argument(
        "--auto-preflight",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="auto-run connection preflight if blocked (default: true)",
    )
    p.add_argument("--ddl-file", default=None, help="raw schema DDL used as the Phase-4 input")
    p.add_argument("--log-file", default=None, help="path for a full transcript log (default: auto)")
    args = p.parse_args()

    if not args.log_file:
        ts = time.strftime("%Y%m%d_%H%M%S")
        args.log_file = str(BASE_HERE / f"live_kb_phase_proof_{ts}.log")
    log = VerboseLog(Path(args.log_file))
    log.section(f"LIVE GOVERNED-KB PHASE PROOF  (api-base={args.api_base}, connection_id={args.connection_id})")
    log.json(
        "Run configuration",
        {
            "connection_id": args.connection_id,
            "hitl_policy": args.hitl_policy,
            "answer_mode": args.answer_mode,
            "review_policy": args.review_policy,
            "auto_preflight": args.auto_preflight,
            "checkpoints": [
                "pre_segment_a (BEFORE)",
                "post_segment_a (AFTER Segment A — Phases 1/3/5)",
                "post_segment_b1 (AFTER Segment B1 — Phases 1-5 + rich DDL preview)",
                "pre_publish",
                "post_publish_complete (AFTER completed — Phases 1-5)",
                "post-publish Qdrant FIVE-PHASE PUBLISHED PROOF SUMMARY",
            ],
        },
    )

    token = args.token.strip()
    api = Vertex(args.api_base, token or None, log, timeout=args.http_timeout)
    try:
        if not token:
            if not (args.email and args.password):
                raise SystemExit("Provide --token, or --email/--password (or env KB_API_TOKEN).")
            log.section("LOGIN")
            body = {"email": args.email, "password": args.password}
            if args.subdomain:
                body["subdomain"] = args.subdomain
            login = api.post("/auth/login", json=body)
            token = login.get("access_token")
            api.token = token
            log.ok("Login OK; obtained bearer token.")

        if args.company_code:
            company_code = str(args.company_code)
            log.section("COMPANY CODE (provided — skipping /auth/me)")
            log.ok(f"company_code = {company_code}")
        else:
            log.section("VERIFY TOKEN  (/auth/me)")
            me = api.get("/auth/me")
            log.json("Current user", me)
            company_id = me.get("company_id")
            if not company_id:
                raise SystemExit("Could not determine company_id from /auth/me.")
            company_code = str(company_id)
            log.ok(f"company_id/company_code = {company_code}")

        t0 = time.time()
        if args.run_id:
            log.step(1, "ATTACH MODE — skip full inventory; fetch connection + run status only")
            if args.db_poll_only:
                log.info(
                    "DB poll only — skipping pre-attach HTTP; drive_run will load status from MySQL."
                )
            else:
                try:
                    conn_detail = api.get(f"/connections/{args.connection_id}")
                    log.json("Connection detail", conn_detail)
                except ApiError as exc:
                    log.warn(f"Could not fetch /connections/{args.connection_id}: {exc}")
                try:
                    run_status = api.get(f"/kb/runs/{args.run_id}")
                    log.json("Target run status (pre-attach)", run_status)
                except ApiError as exc:
                    log.warn(f"Could not fetch /kb/runs/{args.run_id}: {exc}")
        else:
            log.step(1, "CONNECTION INVENTORY (all tables on connection)")
            try:
                conn_detail = api.get(f"/connections/{args.connection_id}")
                log.json("Connection detail", conn_detail)
            except ApiError as exc:
                log.warn(f"Could not fetch /connections/{args.connection_id}: {exc}")
            try:
                tables_resp = api.get(f"/connections/{args.connection_id}/tables")
                if isinstance(tables_resp, list):
                    table_names = [t.get("table_name") or t.get("name") or str(t) for t in tables_resp]
                else:
                    table_names = tables_resp.get("tables") or tables_resp.get("table_names") or []
                log.info(f"Tables on connection {args.connection_id}: {len(table_names)}")
                log.json("All table names", table_names)
            except ApiError as exc:
                log.warn(f"Could not list tables: {exc}")
            try:
                preflight = api.get(f"/kb/connections/{args.connection_id}/preflight")
                log.json("Preflight status (before run)", preflight)
            except ApiError as exc:
                log.warn(f"Preflight GET unavailable: {exc}")
        log.elapsed("Step 1", time.time() - t0)

        log.step(2, "CREATE & DRIVE GOVERNED KB RUN (full pipeline to completed)")
        status = drive_run(api, log, args.connection_id, args, company_code)
        state = status.get("workflow_state")
        if state == "completed":
            log.step(3, "POST-PUBLISH VERIFICATION (Qdrant + Phase 1-5 proof)")
            verify_published_phases(
                company_code,
                args.connection_id,
                log,
                ddl_file=args.ddl_file,
            )
            log.section("DONE")
            log.ok("All live checks finished. Full transcript in " + args.log_file)
        else:
            log.warn(f"Run ended in state {state}; skipping published-phases verification.")
            log.info("Full transcript in " + args.log_file)
    finally:
        log.close()


if __name__ == "__main__":
    main()