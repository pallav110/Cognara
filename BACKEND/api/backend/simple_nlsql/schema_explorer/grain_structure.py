"""Structural parent/child grain facts from read DDL (no industry vocabulary)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from simple_nlsql.schema_explorer.completeness import is_named_grain_table
from simple_nlsql.schema_explorer.contracts import DanglingKeyFact, ObservedTable
from simple_nlsql.schema_explorer.merge import stem_matches_table


@dataclass(frozen=True)
class ParentChildGrainFact:
    child_table: str
    column: str
    stem: str
    parent_table: str
    child_named: bool

    def render(self) -> str:
        base = (
            f"{self.child_table}.{self.column} → stem {self.stem!r} "
            f"matches read table {self.parent_table}"
        )
        if self.child_named:
            return f"{base} (question named {self.child_table})"
        return base


def collect_parent_child_facts(
    catalog: dict[str, ObservedTable],
    dangling_keys: Iterable[DanglingKeyFact],
    question: str,
    *,
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[ParentChildGrainFact]:
    """Child tables with dangling keys whose stem matches another read table."""
    read_tables = set(catalog.keys())
    facts: list[ParentChildGrainFact] = []
    seen: set[tuple[str, str, str]] = set()

    for dangling in dangling_keys:
        if dangling.table not in read_tables:
            continue
        parents = sorted(
            name
            for name in read_tables
            if name != dangling.table and stem_matches_table(dangling.stem, name)
        )
        if not parents:
            continue
        parent = parents[0]
        key = (dangling.table, dangling.column, parent)
        if key in seen:
            continue
        seen.add(key)
        facts.append(
            ParentChildGrainFact(
                child_table=dangling.table,
                column=dangling.column,
                stem=dangling.stem,
                parent_table=parent,
                child_named=is_named_grain_table(
                    dangling.table,
                    question,
                    structured_intent,
                ),
            )
        )
    return sorted(facts, key=lambda fact: (fact.child_table, fact.column, fact.parent_table))


def format_structural_grain_section(
    catalog: dict[str, ObservedTable],
    dangling_keys: Iterable[DanglingKeyFact],
    question: str,
    *,
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[str]:
    facts = collect_parent_child_facts(
        catalog,
        dangling_keys,
        question,
        structured_intent=structured_intent,
    )
    if not facts:
        return []
    lines = ["## Structural grain facts (from read DDL)"]
    for fact in facts:
        lines.append(f"- {fact.render()}")
    lines.append("")
    return lines
