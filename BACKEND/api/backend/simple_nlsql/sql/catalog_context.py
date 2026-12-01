"""Build planner context from a published MetaKB catalog snapshot (SQL engines)."""

from __future__ import annotations

import re

from metakb.query.types import (
    CatalogTable,
    PublishedCatalogSnapshot,
    qualify_table_name,
)

_QUERY_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "and",
        "or",
        "we",
        "our",
        "do",
        "does",
        "did",
        "how",
        "what",
        "which",
        "who",
        "when",
        "where",
        "many",
        "much",
        "have",
        "has",
        "had",
        "there",
        "this",
        "that",
        "database",
        "table",
        "tables",
    }
)


def _question_tokens(question: str) -> set[str]:
    raw = re.findall(r"[a-z0-9_]+", str(question or "").lower())
    return {t for t in raw if len(t) > 2 and t not in _QUERY_STOPWORDS}


def _table_match_keys(table: CatalogTable) -> set[str]:
    keys: set[str] = set()
    for candidate in (
        str(table.name or ""),
        str(table.qualified_name or ""),
        qualify_table_name(table.schema_name, table.name),
    ):
        cleaned = str(candidate).strip().lower()
        if cleaned:
            keys.add(cleaned)
            keys.add(cleaned.rsplit(".", 1)[-1])
    return keys


def _score_table_for_question(table: CatalogTable, tokens: set[str]) -> int:
    if not tokens:
        return 0
    keys = _table_match_keys(table)
    score = 0
    for token in tokens:
        for key in keys:
            if token == key or token == key.rsplit(".", 1)[-1]:
                score += 5
            elif token in key or key in token:
                score += 2
        for field in table.fields:
            fname = str(field.name or "").lower()
            if token in fname:
                score += 1
    return score


def _table_identity_keys(table: CatalogTable) -> set[str]:
    return _table_match_keys(table)


def select_tables_for_prompt(
    snapshot: PublishedCatalogSnapshot | None,
    question: str,
    *,
    max_tables: int = 45,
) -> tuple[CatalogTable, ...]:
    """Pick catalog tables for the LLM prompt (question-aware, FK-expanded)."""
    if snapshot is None or not snapshot.tables:
        return ()
    tables = list(snapshot.tables)
    if len(tables) <= max_tables:
        return tuple(tables)

    tokens = _question_tokens(question)
    ranked = sorted(
        tables,
        key=lambda table: _score_table_for_question(table, tokens),
        reverse=True,
    )
    selected: list[CatalogTable] = []
    selected_keys: set[str] = set()

    selected_ids: set[int] = set()

    def _add(table: CatalogTable) -> None:
        if len(selected) >= max_tables or table.table_id in selected_ids:
            return
        selected.append(table)
        selected_ids.add(table.table_id)
        selected_keys.update(_table_identity_keys(table))

    for table in ranked:
        if _score_table_for_question(table, tokens) <= 0:
            break
        _add(table)

    name_to_table: dict[str, CatalogTable] = {}
    for table in tables:
        for key in _table_identity_keys(table):
            name_to_table[key] = table
            name_to_table[key.rsplit(".", 1)[-1]] = table

    for rel in snapshot.relationships or ():
        endpoints = (
            str(rel.source_table or "").strip().lower(),
            str(rel.target_table or "").strip().lower(),
        )
        touches = any(
            ep in selected_keys or ep.rsplit(".", 1)[-1] in selected_keys
            for ep in endpoints
            if ep
        )
        if not touches:
            continue
        for ep in endpoints:
            if not ep:
                continue
            neighbor = name_to_table.get(ep) or name_to_table.get(ep.rsplit(".", 1)[-1])
            if neighbor is not None:
                _add(neighbor)

    for table in ranked:
        _add(table)

    return tuple(selected[:max_tables])


def catalog_table_names(snapshot: PublishedCatalogSnapshot | None) -> set[str]:
    if snapshot is None:
        return set()
    names: set[str] = set()
    for table in snapshot.tables:
        qualified = str(table.qualified_name or "").strip()
        bare = str(table.name or "").strip()
        if qualified:
            names.add(qualified)
        if bare:
            names.add(bare)
    return names


def catalog_table_names_for_guardrails(snapshot: PublishedCatalogSnapshot | None) -> list[str]:
    """Table identifiers for sql_guardrails (bare + qualified)."""
    if snapshot is None:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for table in snapshot.tables:
        for candidate in (
            str(table.qualified_name or "").strip(),
            str(table.name or "").strip(),
            qualify_table_name(table.schema_name, table.name),
        ):
            key = candidate.lower()
            if candidate and key not in seen:
                seen.add(key)
                out.append(candidate)
    return out


def build_column_context(snapshot: PublishedCatalogSnapshot | None) -> dict[str, list[str]]:
    if snapshot is None:
        return {}
    ctx: dict[str, list[str]] = {}
    for table in snapshot.tables:
        cols = [str(field.name) for field in table.fields if str(field.name or "").strip()]
        if not cols:
            continue
        for key in (
            str(table.qualified_name or "").strip(),
            str(table.name or "").strip(),
            qualify_table_name(table.schema_name, table.name),
        ):
            if key:
                ctx[key] = cols
    return ctx


def _fields_for_prompt(table: CatalogTable, *, max_fields: int) -> tuple:
    """Prefer PK/FK columns so joins and type lookups stay visible in the prompt."""
    prioritized: list = []
    rest: list = []
    for field in table.fields:
        if field.database_is_pk or field.fk_target_table:
            prioritized.append(field)
        else:
            rest.append(field)
    cap = max(max_fields, len(prioritized))
    chosen = prioritized + rest[: max(0, cap - len(prioritized))]
    return tuple(chosen[:cap])


def format_catalog_for_prompt(
    snapshot: PublishedCatalogSnapshot | None,
    *,
    tables: tuple[CatalogTable, ...] | list[CatalogTable] | None = None,
    max_tables: int = 45,
    max_fields_per_table: int = 60,
    max_relationships: int = 40,
) -> str:
    if snapshot is None or not snapshot.tables:
        return "No published catalog tables are available."

    if tables is None:
        tables_to_show = snapshot.tables[:max_tables]
        omitted = max(0, len(snapshot.tables) - max_tables)
    else:
        tables_to_show = tuple(tables)[:max_tables]
        omitted = max(0, len(snapshot.tables) - len(tables_to_show))

    show_keys: set[str] = set()
    for table in tables_to_show:
        show_keys.update(_table_identity_keys(table))

    lines: list[str] = []
    for table in tables_to_show:
        label = table.qualified_name or qualify_table_name(table.schema_name, table.name)
        fields = _fields_for_prompt(table, max_fields=max_fields_per_table)
        field_bits = []
        for field in fields:
            extra = ""
            if field.fk_target_table:
                target = field.fk_target_field or "id"
                extra = f" → {field.fk_target_table}.{target}"
            field_bits.append(
                f"{field.name} ({field.base_type or field.database_type or 'unknown'}){extra}"
            )
        lines.append(f"Table: {label}")
        if field_bits:
            lines.append("  Columns: " + ", ".join(field_bits))
        else:
            lines.append("  Columns: (none indexed)")
    if omitted:
        lines.append(f"... and {omitted} more tables in catalog (use listed tables and FKs)")

    if snapshot.relationships:
        lines.append("")
        lines.append("Foreign keys (source → target):")
        rel_count = 0
        for rel in snapshot.relationships:
            if rel_count >= max_relationships:
                break
            src = str(rel.source_table or "").strip().lower()
            tgt = str(rel.target_table or "").strip().lower()
            if not (
                src in show_keys
                or tgt in show_keys
                or src.rsplit(".", 1)[-1] in show_keys
                or tgt.rsplit(".", 1)[-1] in show_keys
            ):
                continue
            rel_count += 1
            pair = rel.pairs[0] if rel.pairs else None
            if pair:
                lines.append(
                    f"  {rel.source_table}.{pair.source_field} → "
                    f"{rel.target_table}.{pair.target_field}"
                )
            else:
                lines.append(f"  {rel.source_table} → {rel.target_table}")
    return "\n".join(lines)


def effective_tables_from_snapshot(
    snapshot: PublishedCatalogSnapshot | None,
    effective_tables: list[str],
) -> list[str]:
    if effective_tables:
        return effective_tables
    if snapshot is None:
        return []
    return [
        str(table.qualified_name or table.name)
        for table in snapshot.tables
        if str(table.name or "").strip()
    ]
