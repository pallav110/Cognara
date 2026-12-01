#!/usr/bin/env python3
"""Join extraction and scoring primitives.

This module was referenced by ``score_join_evaluation.py`` and
``join_patterns_e2e_eval.py`` but had been removed, so both scripts failed at
import time -- the whole join-evaluation gate was unrunnable and no one
noticed, because the scripts are only invoked by hand.

It provides the primitives those two modules need:

- ``extract_joins_from_sql`` -- the join edges a SQL statement declares
- ``compute_metrics`` -- precision / recall / F1 for one question
- ``_fmt_join``, ``print_row_block``, ``print_summary`` -- reporting

A *join edge* is an unordered pair of ``(table, column)`` endpoints, so
``orders.customer_id = customers.id`` and ``customers.id = orders.customer_id``
are the same edge.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# A join edge, as an unordered pair of (table, column) endpoints.
Edge = frozenset

# ``FROM a JOIN b ON a.x = b.y`` -- the join keyword and its condition.
_JOIN_RE = re.compile(
    r"\b(?:from|join)\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)"
    r"[`\"\]]?(?:\s+(?:as\s+)?[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)"
    r"[`\"\]]?)?",
    re.IGNORECASE,
)

# ``a.x = b.y`` -- the equality that ties two tables together.
_EQ_RE = re.compile(
    r"(?:[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)[`\"\]]?\s*\.\s*[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)"
    r"[`\"\]]?)"
    r"\s*=\s*"
    r"(?:[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)[`\"\]]?\s*\.\s*[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)"
    r"[`\"\]]?)",
    re.IGNORECASE,
)

# A table that appears only as an alias (``FROM orders o``) -- the alias
# resolves to the real table name.
_ALIAS_RE = re.compile(
    r"\b(?:from|join)\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)[`\"\]]?"
    r"(?:\s+(?:as\s+)?[`\"\[]?([A-Za-z_][A-Za-z0-9_$]*)[`\"\]]?)?",
    re.IGNORECASE,
)

# Words that may follow a table name and are not an alias.
_NOT_AN_ALIAS = frozenset(
    {
        "on", "where", "join", "inner", "left", "right", "full", "outer",
        "cross", "group", "order", "by", "having", "limit", "union",
        "set", "using", "natural", "straight_join",
    }
)


def _unquote(name: str) -> str:
    return str(name or "").strip().strip("`\"[]").lower()


def _table_aliases(sql: str) -> dict[str, str]:
    """Map every alias to the table it stands for."""
    aliases: dict[str, str] = {}
    for match in _ALIAS_RE.finditer(sql or ""):
        table = _unquote(match.group(1))
        alias = _unquote(match.group(2)) if match.group(2) else ""
        if not table:
            continue
        aliases[table] = table
        if alias and alias not in _NOT_AN_ALIAS:
            aliases[alias] = table
    return aliases


def extract_joins_from_sql(sql: str) -> set[Edge]:
    """The join edges a SQL statement declares.

    Only equality predicates between two *different* tables count: a
    single-table predicate is a filter, not a join.
    """
    text = str(sql or "")
    if not text.strip():
        return set()
    aliases = _table_aliases(text)
    out: set[Edge] = set()
    for match in _EQ_RE.finditer(text):
        left_table, left_col, right_table, right_col = match.groups()
        left = aliases.get(_unquote(left_table), _unquote(left_table))
        right = aliases.get(_unquote(right_table), _unquote(right_table))
        if not left or not right or not left_col or not right_col:
            continue
        if left == right:
            continue
        out.add(
            frozenset(
                {
                    (left, _unquote(left_col)),
                    (right, _unquote(right_col)),
                }
            )
        )
    return out


def _fmt_join(join: Any) -> str:
    """A readable one-line form of a join edge."""
    if join is None:
        return "-"
    try:
        parts = sorted(
            f"{table}.{col}" for table, col in join
        )
    except TypeError:
        return str(join)
    if len(parts) == 2:
        return f"{parts[0]} = {parts[1]}"
    return " = ".join(parts)


def compute_metrics(row: dict[str, Any]) -> dict[str, Any]:
    """Join precision / recall / F1 for one evaluation row.

    ``row`` carries ``correct_sql`` (the golden query) and ``grounded_joins``
    (the edges the system actually used). The golden edges are extracted
    from ``correct_sql``; the system's are taken from the row.
    """
    golden = extract_joins_from_sql(row.get("correct_sql") or "")
    generated = row.get("grounded_joins") or set()
    if not isinstance(generated, set):
        generated = set(generated)

    true_positives = golden & generated
    false_positives = generated - golden
    false_negatives = golden - generated

    precision = (
        len(true_positives) / len(generated) if generated else (1.0 if not golden else 0.0)
    )
    recall = (
        len(true_positives) / len(golden) if golden else (1.0 if not generated else 0.0)
    )
    f1 = (
        2 * precision * recall / (precision + recall)
        if (precision + recall)
        else 0.0
    )

    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "true_positives": true_positives,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "gen_true_positives": true_positives,
        "gen_false_positives": false_positives,
        "gen_false_negatives": false_negatives,
        "golden_joins": golden,
        "generated_joins": generated,
    }


def print_row_block(index: int, row: dict[str, Any], metric: dict[str, Any]) -> None:
    """Print one question's join scoring."""
    print(f"[{index}] {row.get('query', '')}")
    print(f"    golden   : {[_fmt_join(j) for j in sorted(metric.get('golden_joins') or [], key=str)]}")
    print(f"    generated: {[_fmt_join(j) for j in sorted(metric.get('generated_joins') or [], key=str)]}")
    print(
        f"    P={metric.get('precision')} R={metric.get('recall')} F1={metric.get('f1')}"
    )


def print_summary(rows: Iterable[dict[str, Any]], metrics: list[dict[str, Any]]) -> None:
    """Print the aggregate join scoring."""
    metrics = list(metrics)
    total = len(metrics)
    if not total:
        print("No join metrics.")
        return
    avg_p = sum(m["precision"] for m in metrics) / total
    avg_r = sum(m["recall"] for m in metrics) / total
    avg_f1 = sum(m["f1"] for m in metrics) / total
    print("")
    print(f"Join scoring over {total} question(s)")
    print(f"  precision : {avg_p:.4f}")
    print(f"  recall    : {avg_r:.4f}")
    print(f"  f1        : {avg_f1:.4f}")
