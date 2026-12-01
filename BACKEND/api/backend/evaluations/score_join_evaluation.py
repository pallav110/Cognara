#!/usr/bin/env python3
"""Score NLSQL JSONL stream results for join quality (joins_eval metrics)."""
from __future__ import annotations

import argparse
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import joins_eval as je
from run_stream_evaluation import join_conditions_from_artifact


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        records.append(json.loads(line))
    return records


def _grounded_joins(record: dict[str, Any]) -> set:
    jc = record.get("join_conditions") if isinstance(record.get("join_conditions"), list) else None
    if not jc:
        jc = join_conditions_from_artifact(record)
    out: set = set()
    for edge in jc:
        if not isinstance(edge, dict):
            continue
        parts = [
            edge.get("from_table"), edge.get("from_col"),
            edge.get("to_table"), edge.get("to_col"),
        ]
        if all(parts):
            out.add(frozenset({
                (str(parts[0]).lower(), str(parts[1]).lower()),
                (str(parts[2]).lower(), str(parts[3]).lower()),
            }))
    return out


def score_join_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    for record in records:
        row = {
            "query": record.get("query") or "",
            "correct_sql": record.get("correct_sql") or "",
            "generated_sql": record.get("generated_sql") or "",
            "grounded_joins": _grounded_joins(record),
        }
        rows.append(row)
        metrics.append(je.compute_metrics(row))
    return rows, metrics


def render_joins_eval_text(rows: list[dict[str, Any]], metrics: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        for index, (row, metric) in enumerate(zip(rows, metrics), start=1):
            je.print_row_block(index, row, metric)
        je.print_summary(rows, metrics)
    return buffer.getvalue()


def build_json_report(records: list[dict[str, Any]], rows: list[dict[str, Any]], metrics: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(metrics) or 1
    avg = lambda key: sum(m[key] for m in metrics) / n  # noqa: E731
    return {
        "questions": len(metrics),
        "status_counts": dict(__import__("collections").Counter(r.get("status") for r in records)),
        "avg_grounded_join_recall": avg("grounded_recall"),
        "avg_grounded_join_noise_ratio": avg("grounded_noise_ratio"),
        "avg_gen_join_precision": avg("gen_precision"),
        "avg_gen_join_recall": avg("gen_recall"),
        "avg_gen_join_f1": avg("gen_f1"),
        "perfect_join_match_rate": sum(m["perfect_match"] for m in metrics) / n,
        "details": [
            {
                "number": records[i].get("number"),
                "query": rows[i]["query"],
                "status": records[i].get("status"),
                "perfect_match": metrics[i]["perfect_match"],
                "gen_join_f1": metrics[i]["gen_f1"],
                "missed_joins": [je._fmt_join(j) for j in metrics[i]["gen_false_negatives"]],
                "wrong_joins": [je._fmt_join(j) for j in metrics[i]["gen_false_positives"]],
            }
            for i in range(len(metrics))
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path, help="JSONL from run_stream_evaluation / join gate")
    parser.add_argument("--output-json", type=Path, help="Machine-readable join score report")
    parser.add_argument("--output-text", type=Path, help="Human report in joins_eval.py format")
    args = parser.parse_args()

    records = load_jsonl(args.input)
    rows, metrics = score_join_records(records)
    report = build_json_report(records, rows, metrics)
    text = render_joins_eval_text(rows, metrics)

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_text:
        args.output_text.parent.mkdir(parents=True, exist_ok=True)
        args.output_text.write_text(text, encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "details"}, indent=2))
    if args.output_text:
        print(f"\nJoin text report: {args.output_text}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
