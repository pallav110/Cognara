#!/usr/bin/env python3
"""
Full Golden Dataset Evaluation with TypeSafe Jev (System One)

Evaluates all queries in the golden dataset against all 302 tables (4,389 columns)
from MavenERP DDL, measuring Ground Truth Table Recall, Precision, Top-1 Accuracy,
and Latency using LangChain's TypeSafeClassifier.
"""

import asyncio
import csv
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from langchain_typesafe import Noul, TypeSafeClassifier

# ==============================================================================
# CONFIGURATION
# ==============================================================================
import _setup  # noqa: F401
from paths import DEFAULT_DDL, GOLDEN_DATASET_CSV, JEV_LUNA_RESULTS

API_KEY = os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY")
if not API_KEY:
    raise SystemExit("Set JEV_API_KEY or TYPESAFE_API_KEY (see temp-experiment/README.md).")

DDL_FILE_PATH = DEFAULT_DDL
GOLDEN_CSV_PATH = GOLDEN_DATASET_CSV
OUTPUT_CSV_PATH = JEV_LUNA_RESULTS / "jev_golden_dataset_eval_results.csv"

MODEL_NAME = "jev-latest"
BATCH_SIZE = 50  # Tables per parallel batch
THRESHOLD = 0.50  # Relevance probability threshold


# ==============================================================================
# DDL PARSER
# ==============================================================================
def load_tables_from_ddl(ddl_path: Path) -> Dict[str, str]:
    """Parses table names and all column names from DDL."""
    content = ddl_path.read_text(encoding="utf-8")
    table_blocks = re.findall(
        r"CREATE TABLE [`\"]?(\w+)[`\"]?\s*\((.*?)\)\s*ENGINE",
        content,
        re.DOTALL | re.IGNORECASE,
    )

    tables: Dict[str, str] = {}
    for name, body in table_blocks:
        if any(b in name.lower() for b in ["_bkp", "_backup", "temp", "dead_view"]):
            continue

        cols = []
        for line in body.strip().split("\n"):
            line = line.strip()
            col_match = re.match(r"[`\"]?(\w+)[`\"]?\s+([a-zA-Z0-9_()]+)", line)
            if col_match:
                c_name = col_match.group(1)
                if c_name.lower() not in ("primary", "key", "constraint", "unique", "fulltext"):
                    cols.append(c_name)

        summary = f"Columns: {', '.join(cols)}" if cols else "Database table"
        tables[name] = summary

    return tables


# ==============================================================================
# SQL TABLE EXTRACTOR
# ==============================================================================
def extract_tables_from_sql(sql: str) -> List[str]:
    """Extracts ground-truth table names from SQL FROM and JOIN clauses."""
    tables = set()
    sql_clean = re.sub(r"--.*", "", sql)
    sql_clean = re.sub(r"'[^']*'", "", sql_clean)

    matches = re.findall(
        r"(?:FROM|JOIN)\s+(?:`?mavenerp`?\.)?`?([a-zA-Z0-9_]+)`?",
        sql_clean,
        re.IGNORECASE,
    )
    for t in matches:
        t_low = t.lower()
        if t_low not in (
            "select", "where", "as", "limit", "group", "order",
            "left", "right", "inner", "outer", "join", "on", "cross"
        ):
            tables.add(t_low)
    return sorted(list(tables))


# ==============================================================================
# ASYNC JEV EVALUATOR
# ==============================================================================
async def score_query_async(
    classifier: TypeSafeClassifier,
    query: str,
    table_items: List[Tuple[str, str]],
    batch_size: int = BATCH_SIZE,
) -> Tuple[Dict[str, float], float, int]:
    """
    Evaluates all tables against a query using parallel batches in Jev.
    Returns: (scores_dict, latency_ms, total_tokens)
    """
    start_time = time.perf_counter()
    tasks = []

    for i in range(0, len(table_items), batch_size):
        chunk = dict(table_items[i : i + batch_size])
        questions = {
            f"need__{tbl}": Noul(
                instructions=f"Is table '{tbl}' ({desc}) needed to answer query: '{query}'?",
                criteria={
                    "true": f"Table '{tbl}' contains data, metrics, or relationships needed for '{query}'",
                    "false": f"Table '{tbl}' is not relevant to '{query}'",
                },
            )
            for tbl, desc in chunk.items()
        }
        req = {
            "state": {"business_query": query, "candidate_tables": chunk},
            "questions": questions,
        }
        tasks.append(classifier.ainvoke(req))

    responses = await asyncio.gather(*tasks)
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    all_scores: Dict[str, float] = {}
    total_tokens = 0

    for i, resp in enumerate(responses):
        chunk = dict(table_items[i * batch_size : (i + 1) * batch_size])
        for tbl in chunk:
            q_id = f"need__{tbl}"
            if q_id in resp.nouls:
                all_scores[tbl] = resp.nouls[q_id].noul
        if resp.usage:
            total_tokens += getattr(resp.usage, "input_tokens", 0) + getattr(
                resp.usage, "output_tokens", 0
            )

    return all_scores, elapsed_ms, total_tokens


# ==============================================================================
# BENCHMARK RUNNER
# ==============================================================================
async def run_benchmark():
    print("=" * 80)
    print("TypeSafe Jev (System One) - Full Golden Dataset Grounding Evaluation")
    print("=" * 80)

    # 1. Load DDL
    print(f"Loading DDL from: {DDL_FILE_PATH}")
    tables = load_tables_from_ddl(DDL_FILE_PATH)
    table_items = list(tables.items())
    total_cols = sum(
        len(v.replace("Columns: ", "").split(", "))
        for v in tables.values()
        if "Columns:" in v
    )
    print(f"Loaded {len(tables)} core tables with all {total_cols} columns.\n")

    # 2. Load Golden CSV
    print(f"Loading Golden Dataset from: {GOLDEN_CSV_PATH}")
    with open(GOLDEN_CSV_PATH, mode="r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        all_rows = list(reader)

    valid_rows = [
        r for r in all_rows
        if r.get("user query", "").strip() and r.get("correct SQL", "").strip()
    ]
    print(f"Found {len(valid_rows)} valid queries with ground-truth SQL.\n")

    # 3. Initialize Classifier
    classifier = TypeSafeClassifier(api_key=API_KEY, model=MODEL_NAME, timeout=60.0)

    # Output CSV setup
    output_fields = [
        "query_id",
        "user_query",
        "ground_truth_tables",
        "gt_table_count",
        "jev_top1_table",
        "jev_top1_score",
        "jev_selected_tables",
        "jev_selected_count",
        "jev_top5_ranked",
        "top1_match",
        "recall_at_threshold",
        "precision_at_threshold",
        "recall_at_top5",
        "perfect_match",
        "latency_ms",
        "total_tokens",
    ]

    out_file = open(OUTPUT_CSV_PATH, mode="w", newline="", encoding="utf-8")
    writer = csv.DictWriter(out_file, fieldnames=output_fields)
    writer.writeheader()

    # Aggregate metric trackers
    total_queries = len(valid_rows)
    top1_hits = 0
    top5_recalls = []
    threshold_recalls = []
    threshold_precisions = []
    perfect_matches = 0
    total_latencies = []

    print(f"Starting evaluation of {total_queries} queries (Threshold = {THRESHOLD})...\n")

    # Process queries sequentially with a slight sleep between queries for smooth rate control
    for idx, row in enumerate(valid_rows, 1):
        query = row["user query"].strip()
        sql = row["correct SQL"].strip()
        gt_tables = extract_tables_from_sql(sql)

        try:
            scores, latency_ms, tokens = await score_query_async(
                classifier, query, table_items
            )
            total_latencies.append(latency_ms)

            # Sort tables
            ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
            top1_table, top1_score = ranked[0]
            top5_tables = [t for t, _ in ranked[:5]]
            selected_tables = [t for t, s in ranked if s >= THRESHOLD]

            # Top-1 Accuracy: Top-1 predicted table is in ground truth
            is_top1_match = 1 if top1_table in gt_tables else 0
            if is_top1_match:
                top1_hits += 1

            # Recall @ Threshold
            gt_set = set(gt_tables)
            sel_set = set(selected_tables)
            overlap_sel = gt_set.intersection(sel_set)
            rec_thresh = len(overlap_sel) / len(gt_set) if gt_set else 1.0
            threshold_recalls.append(rec_thresh)

            # Precision @ Threshold
            prec_thresh = len(overlap_sel) / len(sel_set) if sel_set else 0.0
            threshold_precisions.append(prec_thresh)

            # Recall @ Top 5
            overlap_top5 = gt_set.intersection(set(top5_tables))
            rec_top5 = len(overlap_top5) / len(gt_set) if gt_set else 1.0
            top5_recalls.append(rec_top5)

            # Perfect match: selected exactly equals ground truth
            is_perfect = 1 if gt_set == sel_set else 0
            if is_perfect:
                perfect_matches += 1

            # Save row
            writer.writerow({
                "query_id": idx,
                "user_query": query,
                "ground_truth_tables": json_dumps(gt_tables),
                "gt_table_count": len(gt_tables),
                "jev_top1_table": top1_table,
                "jev_top1_score": round(top1_score, 4),
                "jev_selected_tables": json_dumps(selected_tables),
                "jev_selected_count": len(selected_tables),
                "jev_top5_ranked": json_dumps(top5_tables),
                "top1_match": is_top1_match,
                "recall_at_threshold": round(rec_thresh, 4),
                "precision_at_threshold": round(prec_thresh, 4),
                "recall_at_top5": round(rec_top5, 4),
                "perfect_match": is_perfect,
                "latency_ms": round(latency_ms, 1),
                "total_tokens": tokens,
            })
            out_file.flush()

            # Progress log
            status_icon = "✓" if rec_thresh >= 0.8 else "△" if rec_thresh > 0 else "✗"
            print(
                f"[{idx:02d}/{total_queries}] {status_icon} '{query[:42]:<42}' | "
                f"GT: {str(gt_tables):<25} | Jev Top: {top1_table:<18} ({top1_score:.2f}) | "
                f"Rec@0.5: {rec_thresh*100:5.1f}% | Latency: {latency_ms:5.0f}ms"
            )

        except Exception as exc:
            print(f"[{idx:02d}/{total_queries}] [ERROR] '{query[:40]}': {exc}")

        # Small delay to ensure smooth token rate throughput
        await asyncio.sleep(0.1)

    out_file.close()

    # ==============================================================================
    # SUMMARY REPORT
    # ==============================================================================
    n = len(threshold_recalls) or 1
    avg_rec_thresh = sum(threshold_recalls) / n * 100
    avg_prec_thresh = sum(threshold_precisions) / n * 100
    avg_rec_top5 = sum(top5_recalls) / n * 100
    top1_acc = (top1_hits / n) * 100
    avg_lat = sum(total_latencies) / len(total_latencies) if total_latencies else 0

    print("\n" + "=" * 80)
    print("FULL GOLDEN DATASET BENCHMARK RESULTS")
    print("=" * 80)
    print(f"Total Queries Evaluated          : {n}")
    print(f"Total Candidate Tables (Full DB) : {len(tables)} (4,389 columns)")
    print(f"Average Latency per Query        : {avg_lat:.1f} ms")
    print("-" * 80)
    print(f"Top-1 Table Accuracy             : {top1_acc:.2f}%  ({top1_hits}/{n})")
    print(f"Ground Truth Recall @ Top-5      : {avg_rec_top5:.2f}%")
    print(f"Ground Truth Recall (Score>=0.50): {avg_rec_thresh:.2f}%")
    print(f"Precision (Score>=0.50)          : {avg_prec_thresh:.2f}%")
    print(f"Exact Full-Join Set Matches      : {perfect_matches}/{n} ({perfect_matches/n*100:.1f}%)")
    print("=" * 80)
    print(f"Detailed row-by-row results exported to:\n  {OUTPUT_CSV_PATH}\n")


def json_dumps(obj: Any) -> str:
    import json
    return json.dumps(obj)


if __name__ == "__main__":
    asyncio.run(run_benchmark())
