"""Visible table-index message for the explorer's first HumanMessage (C2)."""

from __future__ import annotations

from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name


def _table_index_contains(table_index: dict, table_name: str) -> bool:
    if table_name in table_index:
        return True
    bare = canonical_table_name(table_name).lower()
    for key, meta in table_index.items():
        if canonical_table_name(key).lower() == bare:
            return True
        if str(meta.get("bare_name") or "").lower() == bare:
            return True
    return False


def format_table_index_message(
    table_names: list[str],
    question: str,
    *,
    table_index: dict | None = None,
) -> str:
    """RBAC-scoped names only. No CREATE text."""
    names = sorted({str(name).strip() for name in table_names if str(name).strip()})
    if table_index is not None:
        names = [name for name in names if _table_index_contains(table_index, name)]

    lines = [
        f"Authorized tables in this snapshot ({len(names)} tables). These are the real names.",
        "Prefixed or euphemistic names are normal (module prefixes, org vs person, etc.).",
        "Do not invent a table that is not in this list. Search and read to learn columns.",
        "",
        "Index:",
    ]
    for index, name in enumerate(names, start=1):
        lines.append(f"  {index}. {name}")
    lines.extend(
        [
            "",
            "User question:",
            question,
        ]
    )
    return "\n".join(lines)
