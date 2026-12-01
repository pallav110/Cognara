#!/usr/bin/env python3
"""
Simple Jev Table Selector using LangChain (langchain-typesafe)

Evaluates database tables from MavenERP DDL against business queries
using TypeSafe AI's Jev System One model.

Reference: https://www.langchain.com/blog/building-a-harness-with-jev
"""

import os
import re
import time
from pathlib import Path
from typing import Dict, List, Tuple

from langchain_typesafe import Noul, TypeSafeClassifier

import _setup  # noqa: F401
from paths import DEFAULT_DDL

# ==============================================================================
# CONFIGURATION
# ==============================================================================
API_KEY = os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY")
if not API_KEY:
    raise SystemExit("Set JEV_API_KEY or TYPESAFE_API_KEY (see temp-experiment/README.md).")

DDL_FILE_PATH = DEFAULT_DDL

# 5 Target Business Queries requested
BUSINESS_QUERIES = [
    "Show the top 10 invoices by total invoiced amount.",
    "How many employee-type organizations do we have?",
    "Who is the top client in the database?",
    "What is the total number of team leads?",
    "top 5 most sold products",
]


# ==============================================================================
# DDL PARSER
# ==============================================================================
def load_tables_from_ddl(ddl_path: Path) -> Dict[str, str]:
    """
    Parses table names and column summaries from mavenerp.txt DDL file.
    Excludes backup/temporary tables to keep candidate selection clean.
    """
    if not ddl_path.exists():
        raise FileNotFoundError(f"DDL file not found at {ddl_path}")

    content = ddl_path.read_text(encoding="utf-8")
    table_blocks = re.findall(
        r"CREATE TABLE [`\"]?(\w+)[`\"]?\s*\((.*?)\)\s*ENGINE",
        content,
        re.DOTALL | re.IGNORECASE,
    )

    tables: Dict[str, str] = {}
    for name, body in table_blocks:
        # Filter out backup, temporary, and dead-view tables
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
# JEV TABLE SELECTOR (LANGCHAIN)
# ==============================================================================
def score_tables_with_jev(
    classifier: TypeSafeClassifier,
    query: str,
    tables: Dict[str, str],
    batch_size: int = 50,
    threshold: float = 0.50,
) -> Tuple[List[Tuple[str, float]], float, Dict[str, int]]:
    """
    Scores tables in parallel batches using TypeSafeClassifier from LangChain.
    Returns: (ranked_scores, elapsed_ms, total_tokens)
    """
    table_items = list(tables.items())
    all_scores: Dict[str, float] = {}
    total_input_tokens = 0
    total_output_tokens = 0

    start_time = time.perf_counter()

    # Process in parallel batches of 50 tables
    for i in range(0, len(table_items), batch_size):
        chunk = dict(table_items[i : i + batch_size])

        # Formulate parallel Noul questions for this batch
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

        # Invoke Jev via LangChain TypeSafeClassifier
        response = classifier.invoke(
            {
                "state": {"business_query": query, "candidate_tables": chunk},
                "questions": questions,
            }
        )

        # Collect calibrated Noul probabilities
        for tbl in chunk:
            q_id = f"need__{tbl}"
            if q_id in response.nouls:
                all_scores[tbl] = response.nouls[q_id].noul

        if response.usage:
            total_input_tokens += getattr(response.usage, "input_tokens", 0)
            total_output_tokens += getattr(response.usage, "output_tokens", 0)

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    ranked = sorted(all_scores.items(), key=lambda x: x[1], reverse=True)
    usage = {"input_tokens": total_input_tokens, "output_tokens": total_output_tokens}

    return ranked, elapsed_ms, usage


# ==============================================================================
# MAIN EXECUTION
# ==============================================================================
def main():
    print("=" * 80)
    print("LangChain + TypeSafe Jev: Database Table Selector")
    print("=" * 80)

    # 1. Load tables from DDL
    print(f"Loading tables from: {DDL_FILE_PATH}")
    tables = load_tables_from_ddl(DDL_FILE_PATH)
    total_cols = sum(len(v.replace("Columns: ", "").split(", ")) for v in tables.values() if "Columns:" in v)
    print(f"Successfully loaded {len(tables)} core tables with ALL {total_cols} columns from MavenERP DDL.\n")

    # 2. Check API Key
    import sys
    cli_key = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else None
    active_key = (cli_key or API_KEY).strip()
    if not active_key or active_key == "YOUR_JEV_API_KEY_HERE":
        print("[WARNING] JEV API Key is not set.")
        print("You can either:")
        print("  1. Edit 'JEV_API_KEY = \"...\"' at line 20 in jev_table_selector.py")
        print("  2. Pass it directly: python3 jev_table_selector.py <YOUR_API_KEY>")
        print("  3. Set env var: export TYPESAFE_API_KEY=\"ts_live_...\"\n")
        print("Exiting. Set your API key and re-run!")
        return

    # 3. Initialize LangChain TypeSafeClassifier
    classifier = TypeSafeClassifier(api_key=active_key, model="jev-latest", timeout=60.0)

    # 4. Evaluate each business query
    for idx, query in enumerate(BUSINESS_QUERIES, 1):
        print("=" * 80)
        print(f"QUERY {idx}: \"{query}\"")
        print("-" * 80)

        try:
            ranked, elapsed_ms, usage = score_tables_with_jev(
                classifier=classifier,
                query=query,
                tables=tables,
                batch_size=50,
                threshold=0.50,
            )

            # Filter relevant tables
            chosen = [(tbl, score) for tbl, score in ranked if score >= 0.50]

            print(f"Latency: {elapsed_ms:.1f}ms | Tokens: {usage}")
            if chosen:
                print(f"Chosen Tables ({len(chosen)}): {[t for t, _ in chosen]}\n")
                print("Top Ranked Candidates:")
                for tbl, score in ranked[:10]:
                    status = "[SELECTED]" if score >= 0.50 else "[SKIPPED] "
                    bar = "#" * int(score * 20)
                    print(f"  {status} {tbl:<32} {score:.4f} | {bar}")
            else:
                print("No tables scored >= 0.50. Highest 5 candidates:")
                for tbl, score in ranked[:5]:
                    print(f"  {tbl:<32} {score:.4f}")

        except Exception as exc:
            print(f"[ERROR] Evaluation failed for query '{query}': {exc}")

        print("=" * 80 + "\n")


if __name__ == "__main__":
    main()
