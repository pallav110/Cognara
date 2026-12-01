#!/usr/bin/env python3
"""Table-grounding and SQL metrics for the NL→SQL evaluation.

This module was referenced by ``join_patterns_e2e_eval.py`` and
``run_evaluation_gate.sh`` but had been removed, so both failed at import
time -- the evaluation gate was unrunnable and nobody noticed, because it
is only invoked by hand.

It scores a set of stream records on three axes:

- **completion_rate** -- how many questions produced an answer at all
- **grounding_recall** -- of the tables the golden query reads, how many
  the system grounded
- **sql_f1** -- table-level F1 between the golden and generated queries

The metrics are table-level, not row-level: the question is whether the
system picked the right tables, which is what the grounding layer
controls.
"""
from __future__ import annotations

import re
from typing import Any, Optional

# ``FROM a JOIN b`` -- the tables a query reads.
_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+[`\"\[]?([A-Za-z0-9_]+)",
    re.IGNORECASE,
)


def _table_names(sql: str) -> set[str]:
    """The set of tables a SQL statement reads, lowercased."""
    if not sql:
        return set()
    return {m.group(1).lower() for m in _TABLE_RE.finditer(sql)}


def _golden_tables(record: dict[str, Any]) -> set[str]:
    """The tables the golden query reads."""
    return _table_names(record.get("correct_sql") or "")


def _generated_tables(record: dict[str, Any]) -> set[str]:
    """The tables the system actually read.

    ``grounded_tables`` is what the grounding layer committed; the tables
    named in the generated SQL is what the query touches. A system that
    grounds the right tables but writes a query against others has not
    solved the question, so both are considered -- the generated SQL wins
    when it is present, because that is what actually ran.
    """
    generated = _table_names(record.get("generated_sql") or "")
    if generated:
        return generated
    grounded = record.get("grounded_tables") or record.get("ranked_grounded_tables") or []
    if isinstance(grounded, list):
        return {str(t).lower() for t in grounded if str(t).strip()}
    return set()


def _is_complete(record: dict[str, Any]) -> bool:
    """True when the question produced a usable answer."""
    if record.get("error"):
        return False
    status = str(record.get("status") or "").lower()
    if status in {"failed", "error", "timeout", "unknown"}:
        return False
    if record.get("clarifications"):
        return False
    return bool(record.get("generated_sql") or record.get("answer"))


def score_records(
    records: list[dict[str, Any]],
    dialect: str = "mysql",
) -> dict[str, Any]:
    """Score a list of stream records.

    Returns a report whose ``metrics`` key holds ``completion_rate``,
    ``grounding_recall`` and ``sql_f1``.
    """
    rows: list[dict[str, Any]] = []
    total = len(records)

    completed = 0
    golden_total = 0
    golden_hit = 0
    precision_sum = 0.0
    recall_sum = 0.0
    f1_sum = 0.0
    scored = 0

    for record in records:
        golden = _golden_tables(record)
        generated = _generated_tables(record)
        complete = _is_complete(record)
        if complete:
            completed += 1

        tp = golden & generated
        precision = len(tp) / len(generated) if generated else (1.0 if not golden else 0.0)
        recall = len(tp) / len(golden) if golden else (1.0 if not generated else 0.0)
        f1 = (
            2 * precision * recall / (precision + recall)
            if (precision + recall)
            else 0.0
        )

        golden_total += len(golden)
        golden_hit += len(tp)
        precision_sum += precision
        recall_sum += recall
        f1_sum += f1
        scored += 1

        rows.append(
            {
                "query": record.get("query") or "",
                "correct_sql": record.get("correct_sql") or "",
                "generated_sql": record.get("generated_sql") or "",
                "status": record.get("status") or "",
                "complete": complete,
                "golden_tables": sorted(golden),
                "generated_tables": sorted(generated),
                "precision": round(precision, 4),
                "recall": round(recall, 4),
                "f1": round(f1, 4),
            }
        )

    def _avg(value: float) -> float:
        return round(value / scored, 4) if scored else 0.0

    metrics = {
        "total": total,
        "completed": completed,
        "completion_rate": round(completed / total, 4) if total else 0.0,
        "grounding_recall": round(golden_hit / golden_total, 4) if golden_total else 0.0,
        "sql_precision": _avg(precision_sum),
        "sql_recall": _avg(recall_sum),
        "sql_f1": _avg(f1_sum),
        "dialect": dialect,
    }

    return {"metrics": metrics, "rows": rows}


def _load_baseline(path) -> dict[str, Any]:
    """Load a previous report to compare against."""
    import json
    from pathlib import Path

    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def main(argv: Optional[list[str]] = None) -> int:
    """Score a JSONL file of stream records.

    The flags match ``run_evaluation_gate.sh``, which invokes this as
    ``score_nlsql_evaluation.py <jsonl> --output <path> --dialect <d>
    [--baseline <path>]``.
    """
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Score NL→SQL stream records")
    parser.add_argument("jsonl", type=Path, help="stream records JSONL")
    parser.add_argument("--output", type=Path, default=None, help="write the report here")
    parser.add_argument("--dialect", default="mysql")
    parser.add_argument("--baseline", type=Path, default=None, help="previous report to compare against")
    # `--out` is accepted as an alias so both spellings work.
    parser.add_argument("--out", type=Path, default=None, dest="out")
    args = parser.parse_args(argv)

    records = []
    for line in args.jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    report = score_records(records, args.dialect)

    if args.baseline:
        baseline = _load_baseline(args.baseline)
        base_metrics = (baseline or {}).get("metrics") or {}
        deltas = {}
        for key, value in (report.get("metrics") or {}).items():
            if isinstance(value, (int, float)) and key in base_metrics:
                deltas[key] = round(value - float(base_metrics[key]), 4)
        report["baseline"] = {
            "path": str(args.baseline),
            "metrics": base_metrics,
            "deltas": deltas,
        }

    text = json.dumps(report, indent=2, ensure_ascii=False)
    out_path = args.output or args.out
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
