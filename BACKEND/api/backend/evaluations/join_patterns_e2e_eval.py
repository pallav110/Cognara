#!/usr/bin/env python3
"""End-to-end join + Pattern 1/3 evaluation gate (Maven golden set).

Pipeline (same shape as run_evaluation_gate.sh, plus join + KB trace):
  1. run_stream_evaluation  — /new-nl-sql/stream; default mode **oracle** auto-answers clarifications
  2. score_nlsql_evaluation — table grounding + SQL table metrics
  3. score_join_evaluation    — joins_eval-style join precision/recall/F1
  4. KB trace               — Agent 3B replay + published relationships + Gate 1 vs golden joins

Quick start (host, from api/):
  export NLSQL_EVAL_TOKEN='...'
  export NLSQL_EVAL_CSV='docs/grounding_eval_golden_dataset - Sheet1.csv'
  export NLSQL_EVAL_CONNECTION_ID='446'
  export NLSQL_EVAL_KB_RUN_ID='run_1aa78301183341df'
  bash backend/evaluations/run_join_patterns_evaluation_gate.sh

Or one Python entry (api container):
  PYTHONPATH=backend python backend/evaluations/join_patterns_e2e_eval.py \\
    --csv /tmp/maven_golden.csv --connection-id 446 --run-id run_1aa78301183341df

Resume: re-run the same --run-stamp; completed question numbers are skipped in the JSONL.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import joins_eval as je  # noqa: E402
import run_stream_evaluation as rse  # noqa: E402
import score_join_evaluation as sje  # noqa: E402
import score_nlsql_evaluation as sne  # noqa: E402
from eval_paths import NLSQL_EVAL_RESULTS_DIR, resolve_results_dir  # noqa: E402

Edge = frozenset
DEFAULT_DDL = HERE.parent / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
BASELINE_TXT = HERE / "joins_eval_results.txt"
RESULTS_DIR = NLSQL_EVAL_RESULTS_DIR


def edge_of(lt: str, lc: str, rt: str, rc: str) -> Edge:
    return frozenset({(lt.lower(), lc.lower()), (rt.lower(), rc.lower())})


def fmt(edge: Edge) -> str:
    return je._fmt_join(edge)


def pattern_tag(*texts: Any) -> str:
    blob = " ".join(str(t or "") for t in texts).lower()
    if "direct_key" in blob or "pattern1" in blob:
        return "P1"
    if "shared_pointer" in blob or "pattern3" in blob:
        return "P3"
    return "other"


def golden_edges(rows: list[dict[str, str]]) -> dict[Edge, list[str]]:
    edges: dict[Edge, list[str]] = defaultdict(list)
    for row in rows:
        for edge in je.extract_joins_from_sql(row["correct_sql"]):
            edges[edge].append(row["number"])
    return dict(edges)


def resolve_token(base_url: str) -> str:
    token = os.environ.get("NLSQL_EVAL_TOKEN", "")
    if token:
        return token
    email, password = os.environ.get("NLSQL_EVAL_EMAIL"), os.environ.get("NLSQL_EVAL_PASSWORD")
    if not (email and password):
        raise SystemExit("Set NLSQL_EVAL_TOKEN or NLSQL_EVAL_EMAIL + NLSQL_EVAL_PASSWORD")
    import requests
    resp = requests.post(f"{base_url}/auth/login", json={"email": email, "password": password}, timeout=60)
    resp.raise_for_status()
    return resp.json()["access_token"]


def run_stream_phase(
    args: argparse.Namespace,
    rows: list[dict[str, str]],
    jsonl_path: Path,
) -> list[dict[str, Any]]:
    token = resolve_token(args.base_url)
    done = rse._completed_numbers(jsonl_path)
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("a", encoding="utf-8") as fh:
        for index, row in enumerate(rows, start=1):
            if row["number"] in done:
                continue
            print(f"[stream {index}/{len(rows)}] Q{row['number']}: {row['query'][:80]}", flush=True)
            try:
                result = rse.run_question(
                    args.base_url,
                    token,
                    args.connection_id,
                    row,
                    args.mode,
                    args.timeout,
                    args.max_resumes,
                    sql_only=args.sql_only,
                )
            except Exception as exc:
                result = {
                    **row,
                    "evaluation_mode": args.mode,
                    "status": "runner_error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "grounded_tables": [],
                    "ranked_grounded_tables": [],
                    "generated_sql": "",
                    "join_conditions": [],
                    "elapsed_s": None,
                    "first_event_s": None,
                }
            result.pop("event_timings", None)
            fh.write(json.dumps(result, ensure_ascii=False) + "\n")
            fh.flush()
            clar = len(result.get("clarifications") or [])
            print(
                f"    status={result.get('status')} sql={'yes' if result.get('generated_sql') else 'no'} "
                f"clarifications={clar}",
                flush=True,
            )
    wanted = {row["number"] for row in rows}
    return [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and str(json.loads(line).get("number")) in wanted
    ]


def replay_agent3b(ddl_path: Path) -> dict[str, Any]:
    from knowledge_base.agents.agent1_tables import parse_tables_from_ddl
    from knowledge_base.agents.agent2_columns import agent2a_column_profiler
    from knowledge_base.agents.agent3_relationships import agent3b_heuristic_relation_generator

    tables = parse_tables_from_ddl(ddl_path.read_text(encoding="utf-8"))
    profiled = agent2a_column_profiler({"tables": tables})
    out = agent3b_heuristic_relation_generator({
        "tables": profiled["tables"],
        "columns": profiled["columns"],
        "relationships": [],
    })
    by_edge: dict[Edge, str] = {}
    for cand in out.get("relationship_candidates") or []:
        edge = edge_of(cand["left_table"], cand["left_column"], cand["right_table"], cand["right_column"])
        by_edge.setdefault(edge, cand.get("join_pattern") or "")
    gaps = {
        (str(g.get("table")).lower(), str(g.get("column")).lower()): g.get("reason")
        for g in out.get("p1_resolver_gaps") or []
    }
    return {"edges": by_edge, "gaps": gaps, "counts": Counter(by_edge.values())}


async def load_kb(run_id: str, connection_id: int) -> dict[str, Any]:
    from sqlalchemy import select

    import models
    from config.database import db_manager

    await db_manager.initialize_connection()
    try:
        async with db_manager.SessionLocal() as db:
            R = models.KBKnowledgeRelationship
            rels = (await db.execute(
                select(R).where(R.connection_id == connection_id, R.run_id == run_id)
            )).scalars().all()
            Q = models.KBHitlQueue
            questions = (await db.execute(
                select(Q).where(Q.run_id == run_id, Q.gate == "join_clarification")
            )).scalars().all()
    finally:
        await db_manager.engine.dispose()

    kb: dict[Edge, list[dict[str, Any]]] = defaultdict(list)
    counts: Counter = Counter()
    for r in rels:
        tag = pattern_tag(r.reason, r.evidence_json, r.relationship_semantics_json, r.resolution_json)
        counts[(tag, r.approval_status)] += 1
        kb[edge_of(r.left_table, r.left_column, r.right_table, r.right_column)].append({
            "status": r.approval_status,
            "pattern": tag,
            "relationship_type": r.relationship_type,
            "confidence": round(float(r.confidence_score or 0), 3),
            "reason": (r.reason or "")[:160],
        })

    gate1: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for q in questions:
        try:
            payload = json.loads(q.payload_json or "{}")
            answer = json.loads(q.answer_json or "{}") if q.answer_json else {}
        except json.JSONDecodeError:
            continue
        reality = payload.get("schema_reality") or {}
        left = (str(reality.get("left_table") or "").lower(), str(reality.get("left_column") or "").lower())
        options = []
        for opt in payload.get("options") or []:
            value = opt.get("value") or {}
            if value.get("right_table") and value.get("right_column"):
                options.append(f"{value['right_table']}.{value['right_column']}".lower())
        gate1[left].append({
            "question_type": q.question_type,
            "status": q.status,
            "options": options,
            "chosen": (answer.get("chosen_option_id") or "").lower(),
            "action": answer.get("action"),
        })
    return {"edges": dict(kb), "counts": counts, "gate1": dict(gate1), "total": len(rels)}


def kb_verdict(entries: list[dict[str, Any]]) -> tuple[str, str]:
    if not entries:
        return "missing", ""
    best = next((e for e in entries if e["status"] == "approved"), entries[0])
    return best["status"], best["pattern"]


def parse_baseline(path: Path) -> dict[str, float]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    keys = {
        "avg_grounded_join_recall": r"Avg Grounded Join Recall\s*:\s*([\d.]+)",
        "avg_gen_join_precision": r"Avg Gen SQL Join Precision\s*:\s*([\d.]+)",
        "avg_gen_join_recall": r"Avg Gen SQL Join Recall\s*:\s*([\d.]+)",
        "avg_gen_join_f1": r"Avg Gen SQL Join F1\s*:\s*([\d.]+)",
        "perfect_join_match_rate": r"Perfect Join Match Rate\s*:\s*([\d.]+)%",
    }
    out = {}
    for key, pattern in keys.items():
        m = re.search(pattern, text)
        if m:
            value = float(m.group(1))
            out[key] = value / 100 if key == "perfect_join_match_rate" else value
    return out


def trace_edges(golden, replay, kb, join_report) -> list[dict[str, Any]]:
    traces = []
    live_by_q = {str(d.get("number")): d for d in (join_report or {}).get("details") or []}
    for edge, numbers in sorted(golden.items(), key=lambda kv: -len(kv[1])):
        (t1, c1), (t2, c2) = sorted(edge)
        entry: dict[str, Any] = {"join": fmt(edge), "golden_questions": numbers}
        if replay is not None:
            entry["replay_pattern"] = replay["edges"].get(edge) or None
            entry["replay_p1_gap"] = replay["gaps"].get((t1, c1)) or replay["gaps"].get((t2, c2))
        status, tag = kb_verdict(kb["edges"].get(edge, []))
        entry["kb_status"], entry["kb_pattern"] = status, tag or None
        entry["kb_records"] = kb["edges"].get(edge, [])
        gate = []
        for side, other in (((t1, c1), f"{t2}.{c2}"), ((t2, c2), f"{t1}.{c1}")):
            for q in kb["gate1"].get(side, []):
                gate.append({
                    **q,
                    "column": ".".join(side),
                    "golden_target_offered": other in q["options"],
                    "golden_target_chosen": q["chosen"] == other,
                })
        entry["gate1"] = gate
        if join_report:
            entry["live_perfect"] = sum(live_by_q.get(n, {}).get("perfect_match") for n in numbers)
            entry["live_rows"] = len(numbers)
        traces.append(entry)
    return traces


def render_summary(
    meta: dict[str, Any],
    replay,
    kb,
    table_metrics,
    join_report,
    baseline,
    traces,
) -> str:
    lines = [
        f"# Join pattern E2E eval — {meta['kb_run_id']} (conn {meta['connection_id']})",
        "",
        f"Run stamp `{meta['run_stamp']}` · mode `{meta['mode']}` · golden `{meta['csv']}`",
        "",
    ]
    if replay is not None:
        c = replay["counts"]
        lines += [
            f"**Agent 3B replay:** P1={c.get('direct_key', 0)} P3={c.get('shared_pointer', 0)} "
            f"P1 gaps={len(replay['gaps'])}",
            "",
        ]
    lines += [
        f"**Published KB:** {kb['total']} relationships",
        "",
        "| Pattern | Status | Count |",
        "|---|---|---|",
    ]
    lines += [f"| {tag} | {status} | {n} |" for (tag, status), n in sorted(kb["counts"].items())]
    lines += ["", "## Golden joins (P1/P3 → Gate 1 → KB → live SQL)", "",
              "| Join | Qs | 3B | Gate1 golden offered/chosen | KB | Live perfect |",
              "|---|---|---|---|---|---|"]
    for t in traces:
        gate = t.get("gate1") or []
        gate_txt = (
            f"{sum(g['golden_target_offered'] for g in gate)}/{len(gate)} / "
            f"{sum(g['golden_target_chosen'] for g in gate)}/{len(gate)}"
            if gate else "—"
        )
        replay_txt = t.get("replay_pattern") or (
            f"gap: {t.get('replay_p1_gap')}" if t.get("replay_p1_gap") else "not emitted"
        )
        kb_txt = f"{t.get('kb_status')}" + (f" ({t['kb_pattern']})" if t.get("kb_pattern") else "")
        live = f"{t.get('live_perfect', '—')}/{t.get('live_rows', '—')}"
        lines.append(
            f"| `{t['join']}` | {len(t['golden_questions'])} | {replay_txt} | {gate_txt} | {kb_txt} | {live} |"
        )
    if join_report:
        lines += ["", "## Live join metrics vs joins_eval_results.txt baseline", "",
                  "| Metric | Baseline (Aug) | This run |", "|---|---|---|"]
        mapping = {
            "avg_grounded_join_recall": "avg_grounded_join_recall",
            "avg_gen_join_precision": "avg_gen_join_precision",
            "avg_gen_join_recall": "avg_gen_join_recall",
            "avg_gen_join_f1": "avg_gen_join_f1",
            "perfect_join_match_rate": "perfect_join_match_rate",
        }
        for label, key in mapping.items():
            lines.append(f"| {label} | {baseline.get(key, '—')} | {join_report.get(key, '—')} |")
        lines += ["", f"Stream status counts: {join_report.get('status_counts')}", ""]
    if table_metrics:
        lines += [
            "## Table metrics (score_nlsql_evaluation)",
            "",
            f"- completion_rate: {table_metrics.get('completion_rate')}",
            f"- sql_f1: {table_metrics.get('sql_f1')}",
            f"- grounding_recall: {table_metrics.get('grounding_recall')}",
            "",
        ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--run-id", required=True, help="Published KB pipeline run_id (P1/P3 trace)")
    parser.add_argument("--connection-id", required=True, type=int)
    parser.add_argument("--ddl", type=Path, default=DEFAULT_DDL)
    parser.add_argument("--base-url", default=os.environ.get("NLSQL_BASE_URL", "http://127.0.0.1:8002"))
    parser.add_argument(
        "--mode",
        choices=("autonomous", "oracle"),
        default=os.environ.get("NLSQL_EVAL_MODE", "oracle"),
        help="oracle auto-answers clarifications using golden SQL (default, for join/SQL scoring)",
    )
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-resumes", type=int, default=8)
    parser.add_argument("--sql-only", action="store_true")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help=f"Defaults to {NLSQL_EVAL_RESULTS_DIR} (repo evaluation_evidence/nlsql_runs)",
    )
    parser.add_argument(
        "--run-stamp",
        default=os.environ.get("NLSQL_EVAL_RUN_ID") or "",
        help="Artifact prefix (default: UTC timestamp)",
    )
    parser.add_argument("--skip-stream", action="store_true")
    parser.add_argument("--skip-replay", action="store_true")
    parser.add_argument("--dialect", default="mysql")
    args = parser.parse_args()
    args.output_dir = resolve_results_dir(args.output_dir)

    run_stamp = args.run_stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = args.output_dir / f"{run_stamp}.jsonl"
    table_report_path = args.output_dir / f"{run_stamp}.json"
    join_json_path = args.output_dir / f"{run_stamp}_joins.json"
    join_text_path = args.output_dir / f"{run_stamp}_joins_eval.txt"
    p1p3_dir = args.output_dir / f"{run_stamp}_p1p3"

    rows = rse.load_golden(args.csv)
    rows = rows[args.start - 1 : (args.end or len(rows))]
    golden = golden_edges(rows)
    print(f"{len(rows)} questions · {len(golden)} golden joins · stamp={run_stamp}", flush=True)

    stream_records: list[dict[str, Any]] = []
    if not args.skip_stream:
        print(f"Step 1/4: stream eval -> {jsonl_path} (mode={args.mode})", flush=True)
        stream_records = run_stream_phase(args, rows, jsonl_path)
    elif jsonl_path.exists():
        stream_records = sje.load_jsonl(jsonl_path)

    table_metrics: dict[str, Any] = {}
    if stream_records:
        print(f"Step 2/4: table score -> {table_report_path}", flush=True)
        table_report = sne.score_records(stream_records, args.dialect)
        table_report_path.write_text(json.dumps(table_report, indent=2) + "\n", encoding="utf-8")
        table_metrics = table_report.get("metrics") or {}

        print(f"Step 3/4: join score -> {join_json_path}", flush=True)
        join_rows, join_metrics = sje.score_join_records(stream_records)
        join_report = sje.build_json_report(stream_records, join_rows, join_metrics)
        join_json_path.write_text(json.dumps(join_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        join_text_path.write_text(sje.render_joins_eval_text(join_rows, join_metrics), encoding="utf-8")
    else:
        join_report = json.loads(join_json_path.read_text(encoding="utf-8")) if join_json_path.exists() else {}

    print("Step 4/4: P1/P3 KB trace", flush=True)
    replay = None if args.skip_replay else replay_agent3b(args.ddl)
    kb = asyncio.run(load_kb(args.run_id, args.connection_id))
    baseline = parse_baseline(BASELINE_TXT)
    traces = trace_edges(golden, replay, kb, join_report)
    meta = {
        "run_stamp": run_stamp,
        "kb_run_id": args.run_id,
        "connection_id": args.connection_id,
        "csv": str(args.csv),
        "mode": args.mode,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "artifacts": {
            "jsonl": str(jsonl_path),
            "table_report": str(table_report_path),
            "join_json": str(join_json_path),
            "join_text": str(join_text_path),
        },
    }
    p1p3_dir.mkdir(parents=True, exist_ok=True)
    (p1p3_dir / "report.json").write_text(
        json.dumps({
            "meta": meta,
            "replay_counts": dict(replay["counts"]) if replay else None,
            "kb_counts": {f"{t}/{s}": n for (t, s), n in kb["counts"].items()},
            "golden_join_traces": traces,
            "join_live_summary": {k: v for k, v in join_report.items() if k != "details"},
            "table_metrics": table_metrics,
            "baseline": baseline,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    summary = render_summary(meta, replay, kb, table_metrics, join_report, baseline, traces)
    (p1p3_dir / "summary.md").write_text(summary, encoding="utf-8")
    print(summary)
    print(f"Artifacts under {args.output_dir} (P1/P3 trace: {p1p3_dir}/summary.md)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
