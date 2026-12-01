from __future__ import annotations

import re
from typing import Iterable, Optional

_COMMENT_RE = re.compile(r"(--[^\n]*$)|(/\*.*?\*/)", re.MULTILINE | re.DOTALL)
_BLOCKED_TOKENS_RE = re.compile(
    r"\b(insert|update|delete|drop|truncate|alter|create|attach|detach|copy|pragma|call|grant|revoke|merge|export|import|install|load|transaction|commit|rollback|vacuum)\b",
    re.IGNORECASE,
)
_READ_FUNCTION_RE = re.compile(r"\bread_[a-z0-9_]+\s*\(", re.IGNORECASE)
_SELECT_OR_WITH_RE = re.compile(r"^\s*(select|with|describe|desc)\b", re.IGNORECASE)
_FROM_OR_JOIN_RE = re.compile(r"\b(from|join)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
_CTE_NAME_RE = re.compile(r"(?:with|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s+as\s*\(", re.IGNORECASE)

# A relation reference that is not a plain identifier: a quoted string, a
# path, a function call, a subquery. These are how a file path smuggles past
# a bare-identifier allowlist.
_OBFUSCATED_RELATION_RE = re.compile(
    r"""\b(?:from|join)\s+
        (?:
            ['"`]           # quoted literal or identifier
          | read_[a-z0-9_]+\s*\(   # table function
          | \(                   # subquery
        )""",
    re.IGNORECASE | re.VERBOSE,
)


def _strip_comments(sql: str) -> str:
    return _COMMENT_RE.sub("", sql or "").strip()


def _referenced_relations(statement: str) -> Optional[set[str]]:
    """Every relation the statement reads, parsed properly.

    Returns `None` when the statement cannot be parsed -- the caller then
    fails closed rather than assuming the query was clean.

    A regex over `FROM <identifier>` cannot see a quoted path
    (`FROM '/tmp/x.csv'`), which is exactly the shape used to read a file
    that is not in the allowlist. Parsing the statement finds the relation
    whatever it is quoted as.
    """
    try:
        import sqlglot
        from sqlglot import exp
    except Exception:  # pragma: no cover - sqlglot is a hard dependency
        return None

    try:
        tree = sqlglot.parse_one(statement, read="duckdb")
    except Exception:
        return None
    if tree is None:
        return None

    names: set[str] = set()
    for table in tree.find_all(exp.Table):
        name = table.name
        if name:
            names.add(str(name))
    return names


def normalize_safe_select_sql(
    sql: str,
    *,
    allowed_table_names: Iterable[str],
    row_limit: int,
) -> str:
    stripped = _strip_comments(sql)
    if not stripped:
        raise ValueError("SQL query is empty.")

    statements = [part.strip() for part in stripped.split(";") if part.strip()]
    if len(statements) != 1:
        raise ValueError("Only one SQL statement is allowed.")

    statement = statements[0]
    if not _SELECT_OR_WITH_RE.match(statement):
        raise ValueError("Only SELECT queries are allowed for file sources.")
    if _BLOCKED_TOKENS_RE.search(statement):
        raise ValueError("Unsafe SQL was rejected for file sources.")
    if _READ_FUNCTION_RE.search(statement):
        raise ValueError("DuckDB file-reading functions are blocked in this execution path.")

    # A relation that is not a plain identifier is a file path or a
    # table-valued function in disguise. DuckDB resolves `FROM
    # '/tmp/x.csv'` as a table, so a bare-identifier allowlist did not
    # cover it and the file was read anyway.
    if _OBFUSCATED_RELATION_RE.search(statement):
        raise ValueError(
            "Query references a path or expression instead of a registered table."
        )

    allowed = {str(name) for name in allowed_table_names}
    cte_names = {match.group(1) for match in _CTE_NAME_RE.finditer(statement)}
    referenced = _referenced_relations(statement)
    if referenced is None:
        # Unparseable: fail closed rather than wave it through.
        raise ValueError("Query could not be parsed to verify its tables.")
    # The regex still catches bare identifiers the parser may skip (e.g. a
    # CTE body), so both are unioned.
    referenced |= {match.group(2) for match in _FROM_OR_JOIN_RE.finditer(statement)}
    invalid = [
        name
        for name in referenced
        if name not in allowed and name not in cte_names
    ]
    if invalid:
        raise ValueError(f"Query references unavailable tables: {', '.join(sorted(invalid))}.")

    if re.match(r"^\s*(describe|desc)\b", statement, re.IGNORECASE):
        return statement

    if re.search(r"\blimit\s+\d+\b", statement, re.IGNORECASE):
        return statement
    return f"{statement.rstrip()} LIMIT {int(row_limit)}"
