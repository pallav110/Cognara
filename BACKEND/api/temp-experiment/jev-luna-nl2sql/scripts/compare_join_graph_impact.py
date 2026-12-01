#!/usr/bin/env python3
"""Offline comparison: fixture vs compiler join graph support for golden queries."""

from __future__ import annotations

import argparse
import re
from collections import defaultdict
from pathlib import Path

import pandas as pd

import _setup  # noqa: F401
from paths import DEFAULT_JOINS_COMPILER, DEFAULT_JOINS_FIXTURE, GOLDEN_DATASET_CSV


def load_join_adj(path: Path) -> dict[str, set[str]]:
    """Table -> set of neighbor tables with at least one join edge."""
    adj: dict[str, set[str]] = defaultdict(set)
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        left, right = line.split("=", 1)
        t1 = left.strip().split(".")[0]
        t2 = right.strip().split(".")[0]
        if t1 and t2 and t1 != t2:
            adj[t1].add(t2)
            adj[t2].add(t1)
    return dict(adj)


def extract_tables(sql: str) -> set[str]:
    sql_clean = re.sub(r"--.*", "", sql)
    sql_clean = re.sub(r"'[^']*'", "", sql_clean)
    matches = re.findall(
        r"(?:FROM|JOIN)\s+(?:`?mavenerp`?\.)?`?([a-zA-Z0-9_]+)`?",
        sql_clean,
        re.IGNORECASE,
    )
    skip = {
        "select", "where", "as", "limit", "group", "order",
        "left", "right", "inner", "outer", "join", "on", "cross",
    }
    return {t.lower() for t in matches if t.lower() not in skip}


def pair_connected(adj: dict[str, set[str]], a: str, b: str) -> tuple[bool, str]:
    if a == b:
        return True, "same"
    if b in adj.get(a, set()):
        return True, "direct"
    for mid in adj.get(a, set()):
        if b in adj.get(mid, set()):
            return True, f"bridge:{mid}"
    return False, "missing"


def score_graph(adj: dict[str, set[str]], gt_tables: set[str]) -> dict:
    tables = sorted(gt_tables)
    if len(tables) <= 1:
        return {"all_pairs_connected": True, "missing_pairs": [], "mode": "single"}

    missing: list[str] = []
    modes: list[str] = []
    for i, a in enumerate(tables):
        for b in tables[i + 1 :]:
            ok, mode = pair_connected(adj, a, b)
            modes.append(mode)
            if not ok:
                missing.append(f"{a}<->{b}")

    return {
        "all_pairs_connected": not missing,
        "missing_pairs": missing,
        "modes": modes,
    }


def summarize(label: str, joins_path: Path, rows: list[dict]) -> None:
    adj = load_join_adj(joins_path)
    edge_count = sum(len(v) for v in adj.values()) // 2
    connected = 0
    missing_examples: list[str] = []

    for row in rows:
        gt = extract_tables(row["correct SQL"])
        result = score_graph(adj, gt)
        if result["all_pairs_connected"]:
            connected += 1
        elif len(missing_examples) < 8:
            missing_examples.append(
                f"  - '{row['user query'][:50]}' missing {result['missing_pairs']}"
            )

    n = len(rows)
    print(f"\n=== {label} ({joins_path.name}) ===")
    print(f"Join edges (undirected): ~{edge_count}")
    print(f"Tables with neighbors: {len(adj)}")
    print(f"Queries with all GT table pairs connected (direct or 1-hop): {connected}/{n} ({connected/n*100:.1f}%)")
    if missing_examples:
        print("Sample queries still missing join paths:")
        for line in missing_examples:
            print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", type=Path, default=GOLDEN_DATASET_CSV)
    args = parser.parse_args()

    if not args.golden.is_file():
        raise SystemExit(f"Golden CSV not found: {args.golden}")

    df = pd.read_csv(args.golden)
    rows = df[df["user query"].notna() & df["correct SQL"].notna()].to_dict("records")
    print(f"Golden queries: {len(rows)}")

    summarize("Fixture joins (old baseline input)", DEFAULT_JOINS_FIXTURE, rows)
    summarize("Compiler joins (new noun-phrase pass)", DEFAULT_JOINS_COMPILER, rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
