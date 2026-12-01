"""
KB DDL Cleaner — strips empty and irrelevant tables from a raw DDL string
before sending it to the KB pipeline agents.

Two rules are applied (in order):
  1. Name-based — backup copies, temp/staging tables, personal dev tables,
                  framework tables (OAuth, queue_jobs, etc.)
  2. Empty tables — CREATE TABLE body has 0 column definitions after
                    stripping KEY / INDEX / CONSTRAINT lines.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

# ---------------------------------------------------------------------------
# Name-based skip rules  (derived from mavenerp.txt analysis)
# ---------------------------------------------------------------------------

_EXACT_SKIP = frozenset({
    "tablename",                    # literal placeholder in mavenerp
    "oauth_access_tokens",
    "oauth_refresh_tokens",
    "oauth_authorization_codes",
    "oauth_clients",
    "oauth_jwt",
    "oauth_public_keys",
    "oauth_scopes",
    "oauth_users",
    "password_resets",
    "queue_jobs",
    "failed_jobs",
})

_PREFIX_SKIP = (
    "backup_",
    "temp_",
    "tmp_",
    "ravi_",        # personal dev tables (ravi_art_work, ravi_testing)
    "fix_prod_",    # one-off fix table
)

_SUFFIX_SKIP = (
    "_backup",
    "_temp",
    "_tmp",
    "_bk",          # short backup suffix (oauth_access_tokens_bk, product_tax_categories_bk)
)

_CONTAINS_SKIP = (
    "_bkp",         # covers _bkp suffix, _bkp_, _bkp2, _bkpNNNN variants
    "bkp_",         # backup_ prefix variant
)


def _name_skip_reason(name: str) -> str | None:
    """Return a reason string if the table should be removed by name, else None."""
    lower = name.lower()
    if lower in _EXACT_SKIP:
        return "framework/placeholder table"
    for p in _PREFIX_SKIP:
        if lower.startswith(p):
            return f"name prefix '{p}'"
    for s in _SUFFIX_SKIP:
        if lower.endswith(s):
            return f"name suffix '{s}'"
    for c in _CONTAINS_SKIP:
        if c in lower:
            return f"name contains '{c}'"
    return None


# ---------------------------------------------------------------------------
# Column-count detection
# ---------------------------------------------------------------------------

_NON_COLUMN_RE = re.compile(
    r"^\s*(?:"
    r"PRIMARY\s+KEY|UNIQUE\s+(?:KEY|INDEX)|KEY|INDEX|"
    r"FULLTEXT\s+(?:KEY|INDEX)|CONSTRAINT|SPATIAL|CHECK"
    r")\b",
    re.IGNORECASE,
)


def _count_columns(body: str) -> int:
    """Count column-definition lines inside a CREATE TABLE (...) body."""
    count = 0
    for line in body.splitlines():
        stripped = line.strip().rstrip(",")
        if not stripped or stripped.startswith("--"):
            continue
        if _NON_COLUMN_RE.match(stripped):
            continue
        # Column definitions start with `name` or an identifier
        first = stripped[0] if stripped else ""
        if first == "`" or first.isalpha() or first == "_":
            count += 1
    return count


# ---------------------------------------------------------------------------
# DDL block parser
# ---------------------------------------------------------------------------

_CREATE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:`?(\w+)`?\s*\.\s*)?`?(\w+)`?\s*\(",
    re.IGNORECASE
)


def _parse_blocks(ddl: str) -> Tuple[str, List[Tuple[str, str, str]]]:
    """
    Split raw DDL into (header, blocks).

    header : text before the first CREATE TABLE statement
    blocks : list of (table_name, full_block_text, body_between_parens)
             full_block_text starts from where the previous block ended
             so comment headers (-- Table N: ...) are naturally included.
    """
    matches = list(_CREATE_RE.finditer(ddl))
    if not matches:
        return ddl, []

    header = ddl[: matches[0].start()]
    blocks: List[Tuple[str, str, str]] = []
    prev_end = matches[0].start()

    for i, m in enumerate(matches):
        schema_name = m.group(1)
        table_name = m.group(2)

        # Walk forward from the opening ( to find the matching )
        paren_start = m.end() - 1
        depth = 0
        pos = paren_start
        body_end = -1
        while pos < len(ddl):
            ch = ddl[pos]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    body_end = pos
                    break
            pos += 1

        if body_end == -1:
            body_end = len(ddl) - 1

        # Include the trailing ENGINE=... ; clause
        semi = ddl.find(";", body_end)
        stmt_end = (semi + 1) if semi != -1 else body_end + 1

        full_block = ddl[prev_end:stmt_end]
        
        # Strip schema prefix if present
        if schema_name:
            start_in_block = m.start() - prev_end
            end_in_block = m.end() - prev_end
            new_create = f"CREATE TABLE `{table_name}` ("
            full_block = full_block[:start_in_block] + new_create + full_block[end_in_block:]

        body = ddl[paren_start + 1 : body_end]
        blocks.append((table_name, full_block, body))
        prev_end = stmt_end

    return header, blocks



# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def clean_ddl(ddl: str) -> Dict[str, Any]:
    """
    Remove empty and irrelevant tables from a raw DDL string.

    Returns a dict with:
      cleaned_ddl    : str  — DDL with removed tables stripped out
      removed_tables : list — [{"table": name, "reason": reason}, ...]
      kept_count     : int
      removed_count  : int
    """
    header, blocks = _parse_blocks(ddl)

    kept: List[str] = []
    removed: List[Dict[str, str]] = []

    for table_name, full_block, body in blocks:
        reason = _name_skip_reason(table_name)
        if reason:
            removed.append({"table": table_name, "reason": reason})
            continue

        if _count_columns(body) == 0:
            removed.append({"table": table_name, "reason": "empty table (0 columns)"})
            continue

        kept.append(full_block)

    return {
        "cleaned_ddl": header + "".join(kept),
        "removed_tables": removed,
        "kept_count": len(kept),
        "removed_count": len(removed),
    }
