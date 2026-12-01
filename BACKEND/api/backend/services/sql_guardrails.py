"""
SQL safety helpers based on runtime company document context.
No hardcoded table lists are stored here.
"""
from __future__ import annotations

import logging
import re
from typing import Iterable, List, Optional, Set

import sqlglot
from sqlglot import exp

from services.shadow_flags import column_validator_ast_veto_mode, log_shadow_event, sql_hash

_log = logging.getLogger(__name__)

_SQLGLOT_DIALECT_MAP = {
    "postgresql": "postgres",
    "mssql": "tsql",
}

_INLINE_DEPRECATION_KEYWORDS = (
    "do not use",
    "don't use",
    "avoid",
    "exclude",
    "deprecated",
    "inactive",
    "unused",
)
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BLOCKED_IDENTIFIER_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "be",
    "comment",
    "deprecated",
    "do",
    "from",
    "ignored",
    "inactive",
    "is",
    "must",
    "not",
    "of",
    "or",
    "table",
    "tables",
    "the",
    "to",
    "unused",
    "use",
}


def _normalize_table_name(name: str) -> str:
    cleaned = (name or "").strip().strip("`").strip('"').strip("'")
    # Strip schema prefix (e.g., "mavenerp.invoices" → "invoices")
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1]
    return cleaned.lower()


def _extract_identifier_list(text: str) -> Set[str]:
    candidates: Set[str] = set()
    for raw_part in re.split(r"[,;/]", text or ""):
        token = raw_part.strip()
        if not token:
            continue
        token = re.sub(r"^[\-\*\u2022\(\)\[\]\d\.\s]+", "", token).strip()
        token = token.strip("`'\"").strip(".:)")
        normalized = _normalize_table_name(token)
        if not normalized:
            continue
        if len(normalized) <= 2:
            continue
        if normalized in _BLOCKED_IDENTIFIER_STOPWORDS:
            continue
        if not _IDENTIFIER_PATTERN.fullmatch(token):
            continue
        candidates.add(normalized)
    return candidates


def _extract_inline_blocked_candidates(line: str) -> Set[str]:
    candidates: Set[str] = set()
    lowered = (line or "").lower()
    if not any(keyword in lowered for keyword in _INLINE_DEPRECATION_KEYWORDS):
        return candidates

    for match in re.finditer(r"[`'\"]([A-Za-z_][A-Za-z0-9_]*)[`'\"]", line):
        normalized = _normalize_table_name(match.group(1))
        if normalized and normalized not in _BLOCKED_IDENTIFIER_STOPWORDS and len(normalized) > 2:
            candidates.add(normalized)

    colon_index = line.find(":")
    if colon_index != -1:
        prefix = lowered[:colon_index]
        if any(keyword in prefix for keyword in _INLINE_DEPRECATION_KEYWORDS):
            candidates.update(_extract_identifier_list(line[colon_index + 1 :]))

    for match in re.finditer(
        r"\b(?:do not use|don't use|avoid|exclude)\b(?:\s+table(?:s)?)?\s+([A-Za-z_][A-Za-z0-9_]*)",
        line,
        flags=re.IGNORECASE,
    ):
        normalized = _normalize_table_name(match.group(1))
        if normalized and normalized not in _BLOCKED_IDENTIFIER_STOPWORDS and len(normalized) > 2:
            candidates.add(normalized)

    for match in re.finditer(
        r"\b([A-Za-z_][A-Za-z0-9_]*)\b\s*(?:-|:)?\s*(?:is\s+|are\s+)?(?:deprecated|inactive|unused)\b",
        line,
        flags=re.IGNORECASE,
    ):
        normalized = _normalize_table_name(match.group(1))
        if normalized and normalized not in _BLOCKED_IDENTIFIER_STOPWORDS and len(normalized) > 2:
            candidates.add(normalized)

    return candidates


def extract_deprecated_tables_from_context(context_text: str) -> List[str]:
    """
    Extract deprecated/unused table names from document context text.
    Supports sections like:
    - "Table Exclusion List" ... "END OF EXCLUSION LIST"
    - "deprecated/unused tables"
    """
    if not context_text:
        return []

    text = context_text.replace("\r\n", "\n")
    lower_text = text.lower()
    candidates: Set[str] = set()

    for raw_line in text.splitlines():
        for candidate in _extract_inline_blocked_candidates(raw_line.strip()):
            candidates.add(candidate)

    start_idx = -1
    end_idx = len(text)

    for marker in ["table exclusion list", "deprecated or unused", "deprecated/unused"]:
        idx = lower_text.find(marker)
        if idx != -1:
            start_idx = idx
            break

    if start_idx == -1:
        return sorted(candidates)

    end_marker = "end of exclusion list"
    end_match = re.search(re.escape(end_marker), lower_text[start_idx:])
    if end_match:
        end_idx = start_idx + end_match.start()

    block = text[start_idx:end_idx]

    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith("table exclusion list"):
            continue
        if line.endswith(":"):
            continue
        if line.lower().startswith("instruction for"):
            continue
        if line.lower().startswith("database constraint"):
            continue
        if "," in line or ";" in line:
            candidates.update(_extract_identifier_list(line))
            continue
        if " " in line:
            # Headings/sentences, not table names.
            continue
        if not re.fullmatch(r"[A-Za-z0-9_]+", line):
            continue

        normalized = _normalize_table_name(line)
        if normalized:
            candidates.add(normalized)

    return sorted(candidates)


def filter_blocked_table_names(table_names: Iterable[str], blocked_tables: Iterable[str]) -> List[str]:
    """Return table names after removing blocked/deprecated ones."""
    blocked = {_normalize_table_name(t) for t in (blocked_tables or []) if _normalize_table_name(t)}
    if not blocked:
        return [t for t in (table_names or []) if str(t).strip()]

    filtered: List[str] = []
    seen = set()
    for table_name in table_names or []:
        raw = (table_name or "").strip()
        if not raw:
            continue
        lowered = raw.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        if _normalize_table_name(raw) in blocked:
            continue
        filtered.append(raw)
    return filtered


def find_blocked_tables_in_sql(sql_query: str, blocked_tables: Iterable[str]) -> List[str]:
    """Find blocked table references in SQL FROM/JOIN clauses only."""
    if not sql_query:
        return []

    blocked = sorted({_normalize_table_name(t) for t in (blocked_tables or []) if _normalize_table_name(t)})
    if not blocked:
        return []

    table_ref_pattern = re.compile(
        r'\b(?:FROM|JOIN)\b\s+(?:`|"|\')?([A-Za-z0-9_.]+)(?:`|"|\')?(?:\.(?:`|"|\')?([A-Za-z0-9_]+)(?:`|"|\')?)?',
        re.IGNORECASE,
    )
    referenced_tables = {
        _normalize_table_name(match[1] if match[1] else match[0])
        for match in table_ref_pattern.findall(sql_query)
        if match[0] or match[1]
    }
    matches: List[str] = []
    for table_name in blocked:
        if table_name in referenced_tables:
            matches.append(table_name)
    return matches


def _strip_sql_noise(sql: str) -> str:
    """
    Strip string literals and comments before keyword scanning.
    Prevents false positives from values like 'Drop Ship Only' or
    comments like -- DELETE this later matching destructive-keyword checks.
    """
    # Block comments /* ... */
    sql = re.sub(r'/\*.*?\*/', '', sql, flags=re.DOTALL)
    # Line comments -- ...
    sql = re.sub(r'--[^\n]*', '', sql)
    # Single-quoted string literals, handles '' escape inside: 'O''Brien'
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return sql


_DESTRUCTIVE_KEYWORD_RE = re.compile(
    r'\b(DROP|DELETE|TRUNCATE|ALTER|INSERT|UPDATE|CREATE|GRANT|REVOKE)\b',
    re.IGNORECASE,
)

_FORBIDDEN_READ_FUNCTIONS = frozenset({
    "benchmark",
    "dblink",
    "dblink_connect",
    "dblink_exec",
    "load_file",
    "pg_read_binary_file",
    "pg_read_file",
    "pg_sleep",
    "sleep",
    "sys_eval",
    "sys_exec",
})


def _sqlglot_dialect(dialect: str) -> str:
    return _SQLGLOT_DIALECT_MAP.get((dialect or "").lower(), (dialect or "postgresql").lower())


def validate_read_only_sql(sql_query: str, dialect: str = "postgresql") -> dict:
    """Fail-closed AST validation for analytical SQL.

    A query must parse as exactly one query expression and may not contain
    locking reads, file access, delay functions, DDL/DML, or command nodes.
    """
    try:
        statements = sqlglot.parse(sql_query, read=_sqlglot_dialect(dialect))
    except Exception as exc:
        return {
            "valid": False,
            "error": f"Query could not be safely parsed: {exc}",
            "suggestion": "Generate one read-only SELECT query using the source database dialect.",
        }

    if len(statements) != 1 or statements[0] is None:
        return {
            "valid": False,
            "error": "Only one SQL statement is allowed",
            "suggestion": "Remove additional statements and return one read-only SELECT query.",
        }

    parsed = statements[0]
    if not isinstance(parsed, exp.Query):
        return {
            "valid": False,
            "error": "Query is not a read-only query expression",
            "suggestion": "Only SELECT or WITH queries are supported.",
        }

    forbidden_node_types = tuple(
        node_type
        for node_type in (
            getattr(exp, "Command", None),
            getattr(exp, "Copy", None),
            getattr(exp, "Delete", None),
            getattr(exp, "Insert", None),
            getattr(exp, "Into", None),
            getattr(exp, "Lock", None),
            getattr(exp, "Merge", None),
            getattr(exp, "Update", None),
        )
        if node_type is not None
    )
    forbidden_node = next(
        (node for node in parsed.walk() if isinstance(node, forbidden_node_types)),
        None,
    )
    if forbidden_node is not None:
        return {
            "valid": False,
            "error": f"Query contains a forbidden read-side operation: {type(forbidden_node).__name__}",
            "suggestion": "Remove file output, row locking, commands, and all side effects.",
        }

    for function in parsed.find_all(exp.Func):
        function_name = (getattr(function, "sql_name", lambda: "")() or "").lower()
        if isinstance(function, exp.Anonymous):
            function_name = (function.name or function_name).lower()
        if function_name in _FORBIDDEN_READ_FUNCTIONS:
            return {
                "valid": False,
                "error": f"Query calls a forbidden function: {function_name}",
                "suggestion": "Use only functions required to calculate the requested analytical result.",
            }

    return {"valid": True, "ast": parsed}


def _predicate_signature(expression: exp.Expression, dialect: str) -> str:
    normalized = expression.copy()
    for column in normalized.find_all(exp.Column):
        column.set("table", None)
        column.set("db", None)
        column.set("catalog", None)
    return normalized.sql(dialect=_sqlglot_dialect(dialect), normalize=True, pretty=False)


def _is_conjunctive_where_predicate(expression: exp.Expression) -> bool:
    """Return True only when a predicate is an unconditional WHERE conjunct."""
    parent = expression.parent
    while parent is not None:
        if isinstance(parent, exp.Where):
            return True
        if isinstance(parent, (exp.And, exp.Paren)):
            parent = parent.parent
            continue
        return False
    return False


def _nearest_select(expression: exp.Expression) -> exp.Select | None:
    parent = expression.parent
    while parent is not None:
        if isinstance(parent, exp.Select):
            return parent
        parent = parent.parent
    return None


def _direct_select_tables(select_expr: exp.Select, cte_names: set[str]) -> set[str]:
    sources: list[exp.Expression] = []
    from_expr = select_expr.args.get("from_") or select_expr.args.get("from")
    if from_expr is not None:
        if from_expr.this is not None:
            sources.append(from_expr.this)
        sources.extend(from_expr.expressions or [])
    sources.extend(
        join.this
        for join in (select_expr.args.get("joins") or [])
        if join.this is not None
    )
    return {
        _normalize_table_name(source.name)
        for source in sources
        if isinstance(source, exp.Table)
        and source.name
        and source.name.lower() not in cte_names
    }


def validate_mandatory_filters(
    sql_query: str,
    mandatory_filters: list,
    dialect: str = "postgresql",
) -> List[str]:
    """Verify each applicable mandatory predicate exists structurally in SQL."""
    if not mandatory_filters:
        return []

    read_check = validate_read_only_sql(sql_query, dialect=dialect)
    query_ast = read_check.get("ast")
    if query_ast is None:
        return [read_check.get("error", "SQL could not be parsed for mandatory-filter validation")]

    query_tables = {_normalize_table_name(table.name) for table in query_ast.find_all(exp.Table)}
    cte_names = {cte.alias_or_name.lower() for cte in query_ast.find_all(exp.CTE)}
    selects = list(query_ast.find_all(exp.Select))
    if isinstance(query_ast, exp.Select) and query_ast not in selects:
        selects.insert(0, query_ast)
    select_tables = {
        id(select_expr): _direct_select_tables(select_expr, cte_names)
        for select_expr in selects
    }
    select_predicates: dict[int, dict[str, list[exp.Expression]]] = {}
    all_predicates: dict[str, list[exp.Expression]] = {}
    for select_expr in selects:
        where_expr = select_expr.args.get("where")
        if where_expr is None:
            continue
        signatures: dict[str, list[exp.Expression]] = {}
        for node in where_expr.walk():
            if not isinstance(node, exp.Condition):
                continue
            if _nearest_select(node) is not select_expr:
                continue
            signature = _predicate_signature(node, dialect)
            signatures.setdefault(signature, []).append(node)
            all_predicates.setdefault(signature, []).append(node)
        select_predicates[id(select_expr)] = signatures
    errors: List[str] = []

    for item in mandatory_filters:
        fragment = str(item.get("sql_fragment") or item.get("filter_sql") or "").strip()
        if not fragment or fragment.startswith("--"):
            continue

        applicable_tables = {
            _normalize_table_name(table_name)
            for table_name in (
                item.get("primary_table"),
                item.get("filter_table"),
                item.get("join_table"),
                item.get("table"),
            )
            if table_name
        }
        if applicable_tables and query_tables.isdisjoint(applicable_tables):
            continue

        try:
            filter_ast = sqlglot.parse_one(fragment, read=_sqlglot_dialect(dialect))
        except Exception as exc:
            errors.append(f"Invalid mandatory filter `{fragment}`: {exc}")
            continue

        signature = _predicate_signature(filter_ast, dialect)
        applicable_selects = [
            select_expr
            for select_expr in selects
            if applicable_tables
            and not select_tables[id(select_expr)].isdisjoint(applicable_tables)
        ]
        if applicable_selects:
            enforced = all(
                any(
                    _is_conjunctive_where_predicate(node)
                    for node in select_predicates.get(id(select_expr), {}).get(signature, [])
                )
                for select_expr in applicable_selects
            )
        else:
            enforced = any(
                _is_conjunctive_where_predicate(node)
                for node in all_predicates.get(signature, [])
            )
        if not enforced:
            errors.append(f"Missing mandatory filter: `{fragment}`")

    return errors


def _extract_referenced_tables_ast(sql_query: str, dialect: str) -> Optional[List[str]]:
    """
    Parse the query with sqlglot and return real table names (schema-stripped,
    CTE/derived-table aliases excluded). Returns None if parsing fails, so the
    caller can fall back to the regex-based extractor.
    """
    sqlglot_dialect = _SQLGLOT_DIALECT_MAP.get(dialect, dialect)
    try:
        parsed = sqlglot.parse_one(sql_query, read=sqlglot_dialect)
    except Exception:
        return None

    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE)}
    referenced_tables = []
    for table in parsed.find_all(exp.Table):
        name = table.name
        if not name or name.lower() in cte_names:
            continue
        referenced_tables.append(name)
    return referenced_tables


def validate_sql_query(sql_query: str, available_tables: List[str], dialect: str = "postgresql") -> dict:
    """
    Validate a generated SQL query before execution.
    Returns {"valid": True} or {"valid": False, "error": "description", "suggestion": "fix hint"}.
    """
    if not sql_query or not sql_query.strip():
        return {"valid": False, "error": "Empty SQL query", "suggestion": "The AI failed to generate a query. Please try rephrasing your question."}

    # Strip literals and comments before scanning — prevents values like
    # 'Drop Ship Only' or '-- DELETE' from triggering destructive-keyword checks.
    sql_scan = _strip_sql_noise(sql_query.strip())

    # Block destructive operations — word-boundary regex avoids trailing-space dependency
    match = _DESTRUCTIVE_KEYWORD_RE.search(sql_scan)
    if match:
        return {
            "valid": False,
            "error": f"Query contains a destructive operation: {match.group(1).upper()}",
            "suggestion": "Only SELECT queries are allowed. Please rephrase your question as a data retrieval request."
        }

    sql_upper = sql_scan.upper()

    # Must be a SELECT query
    stripped = sql_upper.lstrip()
    if not stripped.startswith("SELECT") and not stripped.startswith("WITH"):
        return {
            "valid": False,
            "error": "Query is not a SELECT statement",
            "suggestion": "Only SELECT queries are supported. Please ask a question that retrieves data."
        }

    read_check = validate_read_only_sql(sql_query, dialect=dialect)
    if not read_check.get("valid"):
        return {
            "valid": False,
            "error": read_check.get("error", "Query failed read-only validation"),
            "suggestion": read_check.get("suggestion", "Return one read-only SELECT query."),
        }

    # Check for referenced tables against available tables
    if available_tables:
        normalized_available = {_normalize_table_name(t) for t in available_tables}

        referenced_tables = _extract_referenced_tables_ast(sql_query, dialect)
        if referenced_tables is None:
            # sqlglot couldn't parse the query (e.g. unsupported dialect syntax) —
            # fall back to the regex scan. CTE names defined in WITH clauses are
            # virtual tables, not real DB tables.
            cte_pattern = re.compile(r'(?:WITH|,)\s+"?(\w+)"?\s+AS\s*\(', re.IGNORECASE)
            cte_names = {n.lower() for n in cte_pattern.findall(sql_query)}
            normalized_available = normalized_available | cte_names
            table_ref_pattern = re.compile(
                r'\b(?:FROM|JOIN)\b\s+(?:`|"|\')?([A-Za-z0-9_.]+)(?:`|"|\')?(?:\.(?:`|"|\')?([A-Za-z0-9_]+)(?:`|"|\')?)?',
                re.IGNORECASE
            )
            referenced_tables = [
                match[1] if match[1] else match[0]
                for match in table_ref_pattern.findall(sql_query)
            ]

        unknown_tables = []
        for ref_table in referenced_tables:
            if _normalize_table_name(ref_table) not in normalized_available:
                # Skip common SQL keywords that might be falsely matched
                if ref_table.upper() in ("SELECT", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "LATERAL"):
                    continue
                unknown_tables.append(ref_table)
        if unknown_tables:
            return {
                "valid": False,
                "error": f"Query references unknown table(s): {', '.join(unknown_tables)}",
                "suggestion": f"Available tables are: {', '.join(sorted(available_tables)[:20])}. Please check the table name and try again."
            }

    return {"valid": True}


def validate_sql_table_scope(
    sql_query: str,
    authorized_tables: Iterable[str],
    dialect: str = "postgresql",
) -> list[str]:
    """Reject physical tables outside the committed query-time schema slice."""
    authorized = {
        _normalize_table_name(table)
        for table in authorized_tables
        if _normalize_table_name(table)
    }
    referenced = _extract_referenced_tables_ast(sql_query, dialect)
    if referenced is None:
        return ["Unable to parse SQL for committed table-scope validation"]
    unauthorized = sorted({
        table
        for table in referenced
        if _normalize_table_name(table) not in authorized
    })
    if not unauthorized:
        return []
    allowed = ", ".join(sorted(authorized)) or "none"
    return [
        "Query references table(s) outside the committed query scope: "
        f"{', '.join(unauthorized)}. Authorized tables: {allowed}"
    ]


_SQL_BUILTIN_IDENTIFIERS = frozenset({
    'true', 'false', 'null', 'case', 'when', 'then', 'else', 'end',
    'count', 'sum', 'avg', 'max', 'min', 'distinct', 'cast', 'extract',
    'date', 'interval', 'timestamp', 'not', 'in', 'like', 'between',
    'is', 'as', 'desc', 'asc', 'limit', 'offset', 'group', 'order', 'by',
    'all', 'union', 'intersect', 'except', 'over', 'partition',
    'rows', 'range', 'unbounded', 'preceding', 'following', 'current',
    'coalesce', 'lower', 'upper', 'substring', 'length', 'round', 'floor',
    'ceil', 'abs', 'now', 'curdate', 'date_format', 'year', 'month', 'day',
    'inner', 'left', 'right', 'full', 'cross', 'join', 'using',
    # Predicates after AND/OR/WHERE — heuristic otherwise treats as columns.
    'exists', 'any', 'some', 'select', 'from', 'where', 'having', 'with',
    # Common MySQL/Postgres functions misread as columns after AND/OR/WHERE.
    'date_add', 'date_sub', 'datediff', 'timestampdiff', 'timediff',
    'str_to_date', 'convert', 'ifnull', 'nullif', 'greatest', 'least',
    'concat', 'trim', 'replace', 'if', 'dense_rank', 'row_number', 'rank',
    'lag', 'lead', 'ntile', 'first_value', 'last_value', 'percent_rank',
})


def _legacy_validate_sql_columns(sql_query: str, column_context: dict) -> List[str]:
    """Regex-based column validation (legacy candidate generator)."""
    if not column_context:
        return []

    schema = {
        _normalize_table_name(t): {_normalize_table_name(c) for c in cols}
        for t, cols in (column_context or {}).items()
        if t and cols
    }
    if not schema:
        return []

    scrubbed = _strip_sql_noise(sql_query)
    scrubbed_upper = scrubbed.upper()
    unknown: List[str] = []

    derived_cols: set[str] = set()
    as_pattern = re.compile(r'\bAS\s+([A-Za-z_][A-Za-z0-9_]*)\b', re.IGNORECASE)
    for match in as_pattern.finditer(scrubbed):
        col = _normalize_table_name(match.group(1))
        if col and len(col) > 2:
            derived_cols.add(col)

    qual_pattern = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)', re.IGNORECASE)
    qual_refs: dict[str, set[str]] = {}
    for match in qual_pattern.finditer(scrubbed):
        table, col = match.groups()
        table_norm = _normalize_table_name(table)
        col_norm = _normalize_table_name(col)
        if table_norm not in qual_refs:
            qual_refs[table_norm] = set()
        qual_refs[table_norm].add(col_norm)

    for table_norm, cols in qual_refs.items():
        if table_norm not in schema:
            continue
        for col in cols:
            if col not in schema[table_norm]:
                unknown.append(f"{table_norm}.{col}")

    unqual_pattern = re.compile(
        r'\b(?:SELECT|WHERE|HAVING|ON|AND|OR)\b\s+([A-Za-z_][A-Za-z0-9_]*)',
        re.IGNORECASE
    )
    sql_keywords = _SQL_BUILTIN_IDENTIFIERS
    unqual_refs: set[str] = set()
    for match in unqual_pattern.finditer(scrubbed_upper):
        col_raw = match.group(1)
        col_norm = _normalize_table_name(col_raw)
        end_pos = match.end(1)
        if end_pos < len(scrubbed_upper) and scrubbed_upper[end_pos:end_pos+1] == '.':
            continue
        if col_norm and col_norm not in sql_keywords and len(col_norm) > 2:
            unqual_refs.add(col_norm)

    all_table_names = {_normalize_table_name(t) for t in schema.keys()}
    for col in unqual_refs:
        found = (col in derived_cols or
                 col in all_table_names or
                 any(col in cols_set for cols_set in schema.values()))
        if not found:
            unknown.append(col)

    return sorted(set(unknown))


def _ast_column_refs(sql_query: str, dialect: str) -> Optional[set[str]]:
    """Return column ref strings from the SQL AST, or None on parse failure."""
    cleaned = (sql_query or "").strip()
    if not cleaned:
        return set()

    try:
        parsed = sqlglot.parse_one(cleaned, read=_sqlglot_dialect(dialect))
    except Exception as exc:
        _log.debug("column_validator_ast_parse_failed: %s", exc)
        return None

    refs: set[str] = set()
    for column in parsed.find_all(exp.Column):
        col_name = _normalize_table_name(column.name or "")
        if not col_name:
            continue
        table_part = column.table
        if table_part:
            table_norm = _normalize_table_name(str(table_part))
            refs.add(f"{table_norm}.{col_name}")
        else:
            refs.add(col_name)
    return refs


def _apply_ast_column_veto(
    legacy_unknown: List[str],
    sql_query: str,
    dialect: Optional[str],
) -> List[str]:
    """Drop regex false positives that are not real column references in the AST."""
    if not legacy_unknown:
        return []
    if not dialect:
        return legacy_unknown

    ast_refs = _ast_column_refs(sql_query, dialect)
    if ast_refs is None:
        return legacy_unknown

    return sorted(set(legacy_unknown) & ast_refs)


def validate_sql_columns(
    sql_query: str,
    column_context: dict,
    dialect: Optional[str] = None,
) -> List[str]:
    """
    Cross-check SQL column references against available schema.

    Args:
        sql_query: SQL string to validate
        column_context: {table_name: [col1, col2, ...]} from KB adapter
        dialect: Optional SQL dialect for AST veto pass (fail-open when omitted)

    Returns:
        List of unknown column references (qualified or unqualified).
        Empty list if all columns found or column_context empty.
    """
    legacy_unknown = _legacy_validate_sql_columns(sql_query, column_context)
    mode = column_validator_ast_veto_mode()
    if mode == "off":
        return legacy_unknown

    vetoed = _apply_ast_column_veto(legacy_unknown, sql_query, dialect)
    if mode == "shadow":
        if set(vetoed) != set(legacy_unknown):
            log_shadow_event(
                "column_validator_diff",
                sql_hash=sql_hash(sql_query),
                legacy=list(legacy_unknown),
                vetoed=list(vetoed),
            )
        return legacy_unknown

    return vetoed


def _approved_edge_set(approved_join_paths: list[dict]) -> set[frozenset[str]]:
    """Build undirected table-pair set from in-state join_paths records."""
    edges: set[frozenset[str]] = set()
    for path in approved_join_paths or []:
        from_t = _normalize_table_name(path.get("from_table") or path.get("left_table") or "")
        to_t = _normalize_table_name(path.get("to_table") or path.get("right_table") or "")
        if from_t and to_t and from_t != to_t:
            edges.add(frozenset({from_t, to_t}))
    return edges


def _canonical_column_predicate(
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
) -> tuple[tuple[str, str], tuple[str, str]]:
    left = (_normalize_table_name(left_table), _normalize_table_name(left_column))
    right = (_normalize_table_name(right_table), _normalize_table_name(right_column))
    return tuple(sorted((left, right)))


def _approved_column_predicates(approved_join_paths: list[dict]) -> dict[frozenset[str], set[tuple]]:
    """Map undirected table-pair -> required column equality predicates."""
    required: dict[frozenset[str], set[tuple]] = {}
    for path in approved_join_paths or []:
        left_table = path.get("from_table") or path.get("left_table") or ""
        right_table = path.get("to_table") or path.get("right_table") or ""
        pairs = path.get("pairs") or []
        if not pairs:
            left_col = path.get("left_column") or ""
            right_col = path.get("right_column") or ""
            if left_col and right_col:
                pairs = [[left_col, right_col]]
        if not left_table or not right_table or not pairs:
            continue
        edge = frozenset(
            {_normalize_table_name(left_table), _normalize_table_name(right_table)}
        )
        bucket = required.setdefault(edge, set())
        for pair in pairs:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            left_col, right_col = str(pair[0] or ""), str(pair[1] or "")
            if not left_col or not right_col:
                continue
            bucket.add(
                _canonical_column_predicate(left_table, left_col, right_table, right_col)
            )
    return required


def _extract_join_column_predicates(
    parsed: exp.Expression,
) -> dict[frozenset[str], set[tuple]]:
    """Extract normalized column equality predicates per undirected table-pair."""
    cte_names, cte_lineage = _cte_lineage_map(parsed)
    predicates: dict[frozenset[str], set[tuple]] = {}

    def _lineage(node: exp.Expression | None) -> set[str]:
        return _physical_lineage(node, cte_names, cte_lineage)

    selects = list(parsed.find_all(exp.Select))
    if isinstance(parsed, exp.Select) and parsed not in selects:
        selects.insert(0, parsed)

    for select in selects:
        from_ = select.args.get("from_") or select.args.get("from")
        if not from_:
            continue

        joins = select.args.get("joins") or []
        scope_tables = [from_.this] + [join.this for join in joins]
        alias_map: dict[str, set[str]] = {}
        for table_expr in scope_tables:
            lin = _lineage(table_expr)
            if table_expr.alias_or_name:
                alias_map[_normalize_table_name(table_expr.alias_or_name)] = lin
            if isinstance(table_expr, exp.Table) and table_expr.name:
                alias_map[_normalize_table_name(table_expr.name)] = lin
            for physical in lin:
                alias_map.setdefault(physical, lin)

        def _resolve_table(ref: str | None) -> str | None:
            if not ref:
                return None
            lineage = alias_map.get(_normalize_table_name(ref), set())
            if len(lineage) == 1:
                return next(iter(lineage))
            normalized = _normalize_table_name(ref)
            return normalized or None

        def _resolve_column(node: exp.Column) -> tuple[str, str] | None:
            table_ref = _resolve_table(node.table)
            column = _normalize_table_name(node.name or "")
            if table_ref and column:
                return table_ref, column
            return None

        def _collect_eq(node: exp.Expression, bucket: set[tuple]) -> None:
            if isinstance(node, exp.And):
                _collect_eq(node.left, bucket)
                _collect_eq(node.right, bucket)
                return
            if isinstance(node, exp.EQ):
                left = node.left
                right = node.right
                if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                    left_ref = _resolve_column(left)
                    right_ref = _resolve_column(right)
                    if left_ref and right_ref and left_ref != right_ref:
                        bucket.add(_canonical_column_predicate(*left_ref, *right_ref))

        for join in joins:
            right_lineage = _lineage(join.this)
            if not right_lineage:
                continue
            on = join.args.get("on")
            if not on:
                continue
            edge_preds: set[tuple] = set()
            _collect_eq(on, edge_preds)
            if not edge_preds:
                continue
            for predicate in edge_preds:
                tables = {predicate[0][0], predicate[1][0]}
                if len(tables) != 2:
                    continue
                edge = frozenset(tables)
                bucket = predicates.setdefault(edge, set())
                bucket.add(predicate)

    return predicates


def _cte_lineage_map(parsed: exp.Expression) -> tuple[set[str], dict[str, set[str]]]:
    """Map each CTE alias to the physical tables scanned inside it."""
    cte_names = {
        (cte.alias_or_name or "").lower()
        for cte in parsed.find_all(exp.CTE)
        if cte.alias_or_name
    }
    cte_lineage: dict[str, set[str]] = {}
    for cte in parsed.find_all(exp.CTE):
        alias = (cte.alias_or_name or "").lower()
        if not alias:
            continue
        lineage: set[str] = set()
        for table in cte.this.find_all(exp.Table):
            table_name = (table.name or "").lower()
            if not table_name:
                continue
            if table_name in cte_names:
                lineage.update(cte_lineage.get(table_name, set()))
            else:
                lineage.add(_normalize_table_name(table.name))
        cte_lineage[alias] = lineage
    return cte_names, cte_lineage


def _physical_lineage(
    node: exp.Expression | None,
    cte_names: set[str],
    cte_lineage: dict[str, set[str]],
) -> set[str]:
    """Physical tables behind a FROM/JOIN source. CTE aliases are expanded."""
    if node is None:
        return set()
    if isinstance(node, exp.Table):
        raw_name = (node.name or "").lower()
        if raw_name in cte_names:
            return set(cte_lineage.get(raw_name, set()))
        if node.name:
            return {_normalize_table_name(node.name)}
        return set()
    if isinstance(node, exp.Subquery):
        lineage: set[str] = set()
        for table in node.find_all(exp.Table):
            table_name = (table.name or "").lower()
            if not table_name:
                continue
            if table_name in cte_names:
                lineage.update(cte_lineage.get(table_name, set()))
            else:
                lineage.add(_normalize_table_name(table.name))
        return lineage
    if isinstance(node, exp.Alias):
        return _physical_lineage(node.this, cte_names, cte_lineage)
    return set()


def _join_has_predicate(join: exp.Join) -> bool:
    if join.args.get("on") or join.args.get("using"):
        kind = str(getattr(join, "kind", None) or join.args.get("kind") or "")
        return kind.upper() != "CROSS"
    return False


def _extract_join_topology(
    parsed: exp.Expression,
) -> tuple[set[frozenset[str]], list[tuple[set[str], str]]]:
    """Collect physical JOIN pairs and derived-source ON claims.

    CTE / subquery aliases are never treated as physical tables. CROSS JOIN
    (or JOIN with no ON/USING) against a multi-table CTE is not a relationship
    claim — the inner physical joins are validated separately.
    """
    cte_names, cte_lineage = _cte_lineage_map(parsed)
    edges: set[frozenset[str]] = set()
    derived_claims: list[tuple[set[str], str]] = []

    def _lineage(node: exp.Expression | None) -> set[str]:
        return _physical_lineage(node, cte_names, cte_lineage)

    selects = list(parsed.find_all(exp.Select))
    if isinstance(parsed, exp.Select) and parsed not in selects:
        selects.insert(0, parsed)

    for select in selects:
        from_ = select.args.get("from_") or select.args.get("from")
        if not from_:
            continue

        joins = select.args.get("joins") or []
        scope_tables = [from_.this] + [join.this for join in joins]
        alias_map: dict[str, set[str]] = {}
        for table_expr in scope_tables:
            lin = _lineage(table_expr)
            if table_expr.alias_or_name:
                alias_map[_normalize_table_name(table_expr.alias_or_name)] = lin
            if isinstance(table_expr, exp.Table) and table_expr.name:
                alias_map[_normalize_table_name(table_expr.name)] = lin
            for physical in lin:
                alias_map.setdefault(physical, lin)

        def _resolve_ref(ref: str | None) -> set[str]:
            if not ref:
                return set()
            return set(alias_map.get(_normalize_table_name(ref), set()))

        prev_lineage = _lineage(from_.this)
        for join in joins:
            right_lineage = _lineage(join.this)
            if not right_lineage:
                continue

            on = join.args.get("on")
            using = join.args.get("using")
            has_predicate = _join_has_predicate(join)
            linked: set[str] = set()
            if on:
                for col in on.find_all(exp.Column):
                    linked.update(_resolve_ref(col.table) - right_lineage)
                if not linked:
                    linked = set(prev_lineage)
            elif using:
                linked = set(prev_lineage)
            elif prev_lineage:
                linked = set(prev_lineage)

            left_set = linked or set(prev_lineage)
            if len(left_set) == 1 and len(right_lineage) == 1:
                left = next(iter(left_set))
                right = next(iter(right_lineage))
                if left != right:
                    edges.add(frozenset({left, right}))
            elif has_predicate:
                if len(right_lineage) == 1:
                    derived_claims.append((set(left_set), next(iter(right_lineage))))
                elif len(left_set) == 1:
                    derived_claims.append((set(right_lineage), next(iter(left_set))))

            prev_lineage = right_lineage

    return edges, derived_claims


def _extract_sql_join_edges(parsed: exp.Expression) -> set[frozenset[str]]:
    """Collect undirected physical table-pair edges from explicit JOIN nodes.

    Each JOIN contributes edges only from tables referenced in its ON/USING
    clause — never a clique against every previously joined table. Otherwise
    valid chains like ``customers ⋈ orders ⋈ order_payments`` invent a
    phantom ``customers ↔ order_payments`` edge and false-fail the guardrail.
    """
    edges, _claims = _extract_join_topology(parsed)
    return edges


def _derived_claim_allowlist_edges(
    derived_claims: list[tuple[set[str], str]],
) -> set[frozenset[str]]:
    """Edges ``validate_sql_joins`` needs for CTE/subquery ON-joins.

    A join onto a multi-table CTE is not a physical pair. The guardrail
    accepts it when the new table shares an approved edge with *any* table
    in the CTE lineage. Stamping those lineage edges is required when the
    allowlist is rebuilt from the SQL itself (feedback early-exit).
    """
    edges: set[frozenset[str]] = set()
    for lineage, physical in derived_claims:
        physical_norm = _normalize_table_name(physical)
        if not physical_norm:
            continue
        for table in lineage:
            table_norm = _normalize_table_name(table)
            if table_norm and table_norm != physical_norm:
                edges.add(frozenset({physical_norm, table_norm}))
    return edges


def extract_join_paths_from_sql(sql: str, dialect: str = "postgresql") -> list[dict[str, str]]:
    """JOIN pairs from SQL that make ``validate_sql_joins`` accept this query.

    Includes explicit physical JOIN edges and CTE/subquery lineage edges
    needed for derived-source ON-joins. Aliases resolve to base tables.
    """
    if not sql or not sql.strip():
        return []
    sqlglot_dialect = _SQLGLOT_DIALECT_MAP.get((dialect or "").lower(), dialect)
    try:
        parsed = sqlglot.parse_one(sql, read=sqlglot_dialect)
    except Exception:
        return []
    if parsed is None:
        return []
    sql_edges, derived_claims = _extract_join_topology(parsed)
    edges = set(sql_edges)
    edges.update(_derived_claim_allowlist_edges(derived_claims))
    paths: list[dict[str, str]] = []
    for edge in sorted(edges, key=lambda e: tuple(sorted(e))):
        left, right = sorted(edge)
        paths.append({
            "from_table": left,
            "to_table": right,
            "left_table": left,
            "right_table": right,
        })
    return paths


def extract_physical_tables_from_sql(sql: str, dialect: str = "postgresql") -> list[str]:
    """Base table names referenced by SQL, excluding CTE aliases."""
    if not sql or not sql.strip():
        return []
    sqlglot_dialect = _SQLGLOT_DIALECT_MAP.get((dialect or "").lower(), dialect)
    try:
        parsed = sqlglot.parse_one(sql, read=sqlglot_dialect)
    except Exception:
        return []
    if parsed is None:
        return []
    cte_names, _lineage = _cte_lineage_map(parsed)
    tables: list[str] = []
    seen: set[str] = set()
    for table in parsed.find_all(exp.Table):
        name = _normalize_table_name(table.name or "")
        if not name or name in cte_names or name in seen:
            continue
        seen.add(name)
        tables.append(name)
    return tables


def validate_sql_joins(
    sql: str,
    approved_join_paths: list[dict],
    dialect: str = "postgresql",
    grounded_tables: list[str] | None = None,
    allow_connected_grounded: bool = False,
) -> list[str]:
    """Validate explicit SQL JOIN edges against in-state approved join paths.

    When ``approved_join_paths`` is empty, every explicit physical JOIN edge is
    treated as unapproved. Callers must gate invocation (e.g. skip for
    single-table queries).

    Only physical table pairs are enforced. CTE aliases, multi-table CTE
    CROSS JOINs, and other derived-source combinations are not reported as
    unapproved relationships. An ON-join from a CTE/subquery onto a new
    physical table still requires that table to share an approved edge with
    at least one table inside the derived source.

    Every explicit physical JOIN must match an exact approved edge. The legacy
    ``allow_connected_grounded`` argument is retained for caller compatibility
    but no longer weakens exact-edge enforcement.
    """
    if not sql or not sql.strip():
        return []

    sqlglot_dialect = _SQLGLOT_DIALECT_MAP.get((dialect or "").lower(), dialect)
    try:
        parsed = sqlglot.parse_one(sql, read=sqlglot_dialect)
    except Exception:
        return ["Unable to parse SQL for join topology validation"]

    if parsed is None:
        return ["Unable to parse SQL for join topology validation"]

    sql_edges, derived_claims = _extract_join_topology(parsed)
    if not sql_edges and not derived_claims:
        return []

    approved_edges = _approved_edge_set(approved_join_paths)
    required_column_preds = _approved_column_predicates(approved_join_paths)
    sql_column_preds = _extract_join_column_predicates(parsed)
    errors: list[str] = []
    for edge in sorted(sql_edges, key=lambda e: sorted(e)):
        if edge not in approved_edges:
            a, b = sorted(edge)
            errors.append(f"Unapproved join: {a} ↔ {b} (not in approved join paths)")
            continue
        required = required_column_preds.get(edge)
        if not required:
            continue
        actual = sql_column_preds.get(edge, set())
        if not required.issubset(actual):
            missing = sorted(
                f"{left[0]}.{left[1]} = {right[0]}.{right[1]}"
                for left, right in sorted(required - actual)
            )
            a, b = sorted(edge)
            errors.append(
                f"Join predicate mismatch for {a} ↔ {b}: "
                f"expected {', '.join(missing)}"
            )

    for lineage, physical in derived_claims:
        physical_norm = _normalize_table_name(physical)
        lineage_norm = {_normalize_table_name(t) for t in lineage if t}
        if not physical_norm or physical_norm in lineage_norm:
            continue
        if any(frozenset({table, physical_norm}) in approved_edges for table in lineage_norm):
            continue
        partner = sorted(lineage_norm)[0] if lineage_norm else "derived source"
        errors.append(
            f"Unapproved join: {sorted([physical_norm, partner])[0]} ↔ "
            f"{sorted([physical_norm, partner])[1]} (not in approved join paths)"
        )
    return errors


def get_sql_prompt_guardrails_block(blocked_tables: Iterable[str] | None = None) -> str:
    """
    Shared prompt block for SQL agents.
    If blocked table names are provided, include them explicitly.
    """
    blocked = sorted({_normalize_table_name(t) for t in (blocked_tables or []) if _normalize_table_name(t)})
    blocked_line = ""
    if blocked:
        blocked_line = (
            "7. Deprecated/unused tables from company documentation MUST be ignored: "
            + ", ".join(f"`{t}`" for t in blocked)
            + "."
        )

    return (
        "SQL TABLE ACCESS POLICY (MANDATORY):\n"
        "1. You may ONLY query tables returned by the table-listing tool in this request.\n"
        "2. If a user asks for a table not in that list, treat it as inactive/deprecated and refuse briefly.\n"
        "3. Never query metadata/system catalogs directly (e.g., `INFORMATION_SCHEMA`, `pg_catalog`, `sqlite_master`).\n"
        "4. Never reference any table unless validated through table-listing + schema tools.\n"
        "5. Unless the user explicitly asks for all rows/full table output, every query MUST include `LIMIT 100`.\n"
        "6. Do NOT use `SELECT *`; always project only required columns. Use `SELECT *` only if the user explicitly asks for all columns/full table output.\n"
        f"{blocked_line}"
    )
