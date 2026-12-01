"""
Agent 1 — Table Extraction, Classification, and Enrichment

Sub-steps:
  1A: Deterministic DDL parser — uses sqlglot for robust multi-dialect parsing
  1B: Deterministic table classifier (no LLM)
  1C: Semantic enrichment via gpt-5.4-mini
"""
from __future__ import annotations
import asyncio

import logging
import re
from typing import Any, Dict, List, Optional

import sqlglot
import sqlglot.expressions as exp

from knowledge_base.models.schema_contract import validate_table, validate_foreign_key

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DDL parsing helpers
# ---------------------------------------------------------------------------

_TIMESTAMP_HINTS = {"created", "updated", "timestamp", "date", "modified", "deleted_at"}
_STATUS_HINTS = {"status", "state", "flag"}


def _strip_quotes(name: str) -> str:
    """Remove backticks, double-quotes, brackets from identifiers."""
    return name.strip().strip("`\"[]")


def _base_type_str(dtype_node: Any, dialect: str = "mysql") -> str:
    """Extract a clean datatype string from a sqlglot DataType node."""
    if dtype_node is None:
        return "unknown"
    return dtype_node.sql(dialect=dialect).strip() or "unknown"


def _literal_text(node: Any) -> Optional[str]:
    if node is None:
        return None
    if isinstance(node, str):
        text = node.strip().strip("'\"")
        return text or None
    inner = getattr(node, "this", None)
    if isinstance(inner, str):
        text = inner.strip().strip("'\"")
        return text or None
    if inner is not None and inner is not node:
        return _literal_text(inner)
    return None


def _column_comment(col_def: Any) -> Optional[str]:
    for constraint in getattr(col_def, "constraints", None) or []:
        kind = getattr(constraint, "kind", None)
        if isinstance(kind, exp.CommentColumnConstraint) or type(kind).__name__ == "CommentColumnConstraint":
            return _literal_text(getattr(kind, "this", None))
    return _literal_text(getattr(col_def, "args", {}).get("comment") if hasattr(col_def, "args") else None)


def _table_comment(stmt: Any) -> Optional[str]:
    props = stmt.args.get("properties") if hasattr(stmt, "args") else None
    expressions = getattr(props, "expressions", None) or []
    for prop in expressions:
        if type(prop).__name__ in ("SchemaCommentProperty", "CommentProperty") or isinstance(
            prop, getattr(exp, "SchemaCommentProperty", ())
        ):
            return _literal_text(getattr(prop, "this", None))
    return _literal_text(stmt.args.get("comment") if hasattr(stmt, "args") else None)


def _extract_fk(fk_expr: exp.ForeignKey, foreign_keys: list) -> None:
    """Extract FK columns and reference from a sqlglot ForeignKey expression."""
    fk_cols = [
        _strip_quotes(c.name if hasattr(c, "name") else str(c))
        for c in fk_expr.expressions
    ]
    ref = fk_expr.args.get("reference")
    if ref is None:
        return
    # ref.this is a Schema node: Schema(Table(...), [col identifiers])
    ref_schema = ref.this
    ref_table_node = ref_schema.this if hasattr(ref_schema, "this") else None
    ref_table = _strip_quotes(ref_table_node.name if ref_table_node else "")
    if "." in ref_table:
        ref_table = ref_table.split(".", 1)[1]
    ref_cols = [
        _strip_quotes(c.name if hasattr(c, "name") else str(c))
        for c in (ref_schema.expressions if hasattr(ref_schema, "expressions") else [])
    ]
    for local_col, ref_col in zip(fk_cols, ref_cols):
        if local_col and ref_col and ref_table:
            foreign_keys.append({
                "column": local_col,
                "ref_table": ref_table,
                "ref_column": ref_col,
            })



def detect_ddl_dialect(ddl: str) -> str:
    """
    Detect SQL dialect from DDL content using regex signals.
    Returns 'postgres', 'mysql', or 'generic'.
    """
    pg_score = len(re.findall(
        r'\b(SERIAL|BIGSERIAL|SMALLSERIAL|NEXTVAL)\b|\w+\[\]|::',
        ddl, re.IGNORECASE,
    ))
    mysql_score = len(re.findall(
        r'\bAUTO_INCREMENT\b|\bENGINE\s*=|\bCHARSET\s*=|\bINT\s+UNSIGNED\b|`\w+`',
        ddl, re.IGNORECASE,
    ))
    if pg_score > mysql_score:
        return "postgres"
    if mysql_score > 0:
        return "mysql"
    return "generic"


def parse_ddl(ddl: str) -> List[Dict[str, Any]]:
    """
    Parse a DDL string into a list of table objects using sqlglot.

    Pre-filters the input to extract only CREATE TABLE blocks before parsing,
    making it immune to non-SQL content (headers, comments, export metadata).
    Supports MySQL and PostgreSQL dialects.

    Each block is sanitized before parsing to strip MariaDB/MySQL-specific
    syntax that sqlglot cannot handle (CHECK constraints, UNIQUE KEY index
    declarations). See _sanitize_ddl_block() for details.
    """
    import re as _re

    # Match CREATE TABLE blocks in two formats:
    #   1. Standard SQL: ends with ;
    #   2. LangChain get_table_info() format: no trailing semicolon; ends with
    #      )ENGINE=... or ) alone on a line, followed by \n\n or EOF.
    #
    # Anchoring on \n\s*\) (closing paren at start of line) rather than \n{2,}
    # alone prevents premature truncation when a table has blank lines between
    # column groups.  [^\n;]* then captures optional ENGINE/CHARSET options that
    # appear on the same line as the closing paren.
    create_table_re = _re.compile(
        r"(CREATE\s+TABLE\b.*?\n\s*\)[^\n;]*)(?=\n?;|\n{2,}|\Z)",
        _re.IGNORECASE | _re.DOTALL,
    )
    blocks = create_table_re.findall(ddl)
    if not blocks:
        logger.warning("parse_ddl: no CREATE TABLE blocks found in DDL input")
        return []

    detected_dialect = detect_ddl_dialect(ddl)
    if detected_dialect == "postgres":
        dialects_to_try = ("postgres", None)
    elif detected_dialect == "mysql":
        dialects_to_try = ("mysql", None)
    else:
        dialects_to_try = (None, "mysql")
    logger.debug("parse_ddl: detected dialect=%s", detected_dialect)

    # Normalise: strip trailing whitespace and ensure each block ends with ;
    # so sqlglot can recognise statement boundaries when blocks are joined.
    sanitized_blocks = []
    for block in blocks:
        block = block.rstrip()
        if not block.endswith(";"):
            block += ";"
        sanitized_blocks.append(block)
    clean_ddl = "\n\n".join(sanitized_blocks)

    tables: List[Dict[str, Any]] = []

    for dialect in dialects_to_try:
        render_dialect = dialect or "mysql"
        try:
            statements = sqlglot.parse(clean_ddl, dialect=dialect, error_level=sqlglot.ErrorLevel.WARN)
        except Exception as e:
            logger.debug("sqlglot parse failed with dialect=%s: %s", dialect, e)
            continue

        parsed_tables = []
        for stmt in statements:
            if not isinstance(stmt, exp.Create):
                continue
            if stmt.kind and stmt.kind.upper() != "TABLE":
                continue

            # Table name
            table_expr = stmt.find(exp.Table)
            if table_expr is None:
                continue

            raw_table = _strip_quotes(table_expr.name or "")
            raw_schema = _strip_quotes(table_expr.db or "")
            if not raw_table:
                continue

            full_name = f"{raw_schema}.{raw_table}" if raw_schema else raw_table

            columns: List[Dict[str, Any]] = []
            primary_key: List[str] = []
            foreign_keys: List[Dict[str, Any]] = []

            schema_expr = stmt.find(exp.Schema)
            if schema_expr is None:
                continue

            for expr in schema_expr.expressions:
                # Column definition
                if isinstance(expr, exp.ColumnDef):
                    col_name = _strip_quotes(expr.name or "")
                    if not col_name:
                        continue
                    dtype = _base_type_str(expr.args.get("kind"), render_dialect)
                    nullable = True
                    is_pk = False

                    for constraint in expr.constraints:
                        ctype = constraint.kind
                        if isinstance(ctype, exp.NotNullColumnConstraint):
                            nullable = False
                        elif isinstance(ctype, exp.PrimaryKeyColumnConstraint):
                            is_pk = True
                            nullable = False

                    columns.append({
                        "name": col_name,
                        "type": dtype,
                        "nullable": nullable,
                        "primary_key": is_pk,
                        "comment": _column_comment(expr),
                    })
                    if is_pk:
                        primary_key.append(col_name)

                # Table-level PRIMARY KEY constraint
                elif isinstance(expr, exp.PrimaryKey):
                    for col_expr in expr.expressions:
                        pk_col = _strip_quotes(
                            col_expr.name if hasattr(col_expr, "name") else str(col_expr)
                        )
                        if pk_col and pk_col not in primary_key:
                            primary_key.append(pk_col)

                # Table-level FOREIGN KEY constraint (bare or wrapped in CONSTRAINT)
                elif isinstance(expr, exp.ForeignKey):
                    _extract_fk(expr, foreign_keys)
                elif isinstance(expr, exp.Constraint):
                    for sub in expr.args.get("expressions") or []:
                        if isinstance(sub, exp.ForeignKey):
                            _extract_fk(sub, foreign_keys)

            col_names_lower = [c["name"].lower() for c in columns]
            has_timestamp = any(
                hint in col for col in col_names_lower for hint in _TIMESTAMP_HINTS
            )
            has_status_column = any(
                col == hint or col.endswith(f"_{hint}")
                for col in col_names_lower
                for hint in _STATUS_HINTS
            )

            parsed_tables.append({
                "table_name": raw_table,
                "schema": raw_schema,
                "full_name": full_name,
                "columns": columns,
                "primary_key": primary_key,
                "foreign_keys": foreign_keys,
                "has_timestamp": has_timestamp,
                "has_status_column": has_status_column,
                "comment": _table_comment(stmt),
            })

        if parsed_tables:
            tables = parsed_tables
            logger.debug("parse_ddl: parsed %d tables using dialect=%s (detected=%s)", len(tables), dialect, detected_dialect)
            break  # success — don't try next dialect

    _raw_col_line = re.compile(r'^\s+[`"\[\w]', re.MULTILINE)
    _raw_constraint = re.compile(
        r'^\s+(PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE\s+KEY|KEY\s|INDEX\s|CHECK\s*\(|CONSTRAINT\b)',
        re.IGNORECASE | re.MULTILINE,
    )
    raw_col_count = sum(
        max(0, len(_raw_col_line.findall(b)) - len(_raw_constraint.findall(b)))
        for b in blocks
    )
    parsed_col_count = sum(len(t["columns"]) for t in tables)
    if raw_col_count > 0 and parsed_col_count / raw_col_count < 0.8:
        logger.warning(
            "parse_ddl: column yield %.0f%% (%d/%d) — possible dialect mismatch or unsupported syntax",
            100 * parsed_col_count / raw_col_count,
            parsed_col_count,
            raw_col_count,
        )

    return tables


# ---------------------------------------------------------------------------
# Agent 1A — Deterministic parser
# ---------------------------------------------------------------------------

def parse_tables_from_ddl(ddl: str) -> List[Dict[str, Any]]:
    """Parse DDL into structured table objects. No LLM. No state.

    Standalone entry point used by the detection layer (_diff_schema) and
    ddl_update sub-paths that need parsed tables without running the full
    agent1 pipeline.  Applies the same FK validation that agent1a_table_parser
    does so callers get a clean, validated list.
    """
    if not ddl or not ddl.strip():
        return []
    tables = parse_ddl(ddl)
    for table in tables:
        table["foreign_keys"] = [
            fk for fk in table.get("foreign_keys", [])
            if validate_foreign_key(fk)
        ]
    return tables


def agent1a_table_parser(state: dict) -> dict:
    """Parse raw DDL into structured table objects. No LLM."""
    ddl = state.get("ddl", "")
    tables = parse_tables_from_ddl(ddl)

    if not tables:
        has_create_table = "CREATE TABLE" in ddl.upper() if ddl else False
        if has_create_table:
            logger.warning(
                "Agent 1A: The input DDL contains 'CREATE TABLE' statements, but no tables could be parsed. "
                "This suggests a dialect mismatch, syntax error, or regex parsing failure. "
                "DDL Preview (first 1000 chars): %r", ddl[:1000]
            )
            if state.get("parsed_tables"):
                logger.info("Agent 1A: Falling back to previously parsed tables from state['parsed_tables'] to preserve state.")
                state["tables"] = state["parsed_tables"]
                if "error" in state:
                    del state["error"]
                return state

        state["error"] = "Agent 1A: no DDL provided or no tables could be parsed"
        state["tables"] = []
        return state

    state["tables"] = tables
    logger.debug("Agent 1A parsed %d tables", len(tables))
    return state



# ---------------------------------------------------------------------------
# Agent 1B — Deterministic classifier
# ---------------------------------------------------------------------------

_TRANSACTIONAL_NAMES = {"order", "transaction", "invoice", "sale", "purchase", "payment", "booking"}
_DIMENSIONAL_NAMES = {"dim", "master", "dimension"}
_REFERENCE_NAMES = {"status", "type", "code", "lookup", "ref", "category", "config"}
_BRIDGE_NAMES = {"mapping", "bridge", "xref", "cross", "link", "assoc", "junction", "rel"}
_LOG_EVENT_NAMES = {"log", "event", "history", "audit", "trail", "activity", "changelog"}


def _classify_table(table: Dict[str, Any]) -> str:
    name_lower = table["table_name"].lower()
    fk_count = len(table["foreign_keys"])
    has_ts = table["has_timestamp"]

    # log_event: timestamp-heavy, append-only style names
    if has_ts and any(hint in name_lower for hint in _LOG_EVENT_NAMES):
        return "log_event"

    # bridge: multiple FKs, connector-style name
    if fk_count >= 2 and any(hint in name_lower for hint in _BRIDGE_NAMES):
        return "bridge"
    if fk_count >= 3:
        return "bridge"

    # transactional: has FK or timestamp + transactional name
    if any(hint in name_lower for hint in _TRANSACTIONAL_NAMES):
        return "transactional"
    if fk_count >= 1 and has_ts:
        return "transactional"

    # dimensional: descriptive, low FK, dim/master name
    if any(hint in name_lower for hint in _DIMENSIONAL_NAMES):
        return "dimensional"
    col_count = len(table["columns"])
    if fk_count == 0 and col_count >= 5:
        return "dimensional"

    # reference: small/code tables
    if any(hint in name_lower for hint in _REFERENCE_NAMES):
        return "reference"
    if fk_count == 0 and col_count <= 4:
        return "reference"

    # default fallback
    return "transactional"


def _prefix_or_postfix(token: str) -> re.Pattern:
    """Metabase's `prefix-or-postfix` pattern for table-name entity matching.

    Compiles `(?:^token)|(?:tokens?$)` — matches when `token` is a prefix of
    the table name OR the table name ends with `token`/`token + s`. Mirrors
    `analyze/classifiers/name.clj`.
    """
    return re.compile(rf"(?:^{re.escape(token)})|(?:{re.escape(token)}s?$)")

# Entity-type inference mirrors Metabase's `infer-entity-type-by-name` in
# `analyze/classifiers/name.clj`. Table names are lowercased then matched
# top-to-bottom against (compiled regex, entity_type) pairs. First match wins,
# so more specific tokens (e.g. "companies" before "company") must come first.
ENTITY_TYPE_PATTERNS: List[tuple] = [
    (_prefix_or_postfix("order"), "TransactionTable"),
    (_prefix_or_postfix("transaction"), "TransactionTable"),
    (_prefix_or_postfix("sale"), "TransactionTable"),
    (_prefix_or_postfix("product"), "ProductTable"),
    (_prefix_or_postfix("item"), "ProductTable"),
    (_prefix_or_postfix("sku"), "ProductTable"),
    (_prefix_or_postfix("user"), "UserTable"),
    (_prefix_or_postfix("account"), "UserTable"),
    (_prefix_or_postfix("people"), "UserTable"),
    (_prefix_or_postfix("person"), "UserTable"),
    (_prefix_or_postfix("employee"), "UserTable"),
    (_prefix_or_postfix("event"), "EventTable"),
    (_prefix_or_postfix("checkin"), "EventTable"),
    (_prefix_or_postfix("log"), "EventTable"),
    (_prefix_or_postfix("subscription"), "SubscriptionTable"),
    (_prefix_or_postfix("company"), "CompanyTable"),
    (_prefix_or_postfix("companies"), "CompanyTable"),
    (_prefix_or_postfix("vendor"), "CompanyTable"),
    (_prefix_or_postfix("supplier"), "CompanyTable"),
    (_prefix_or_postfix("payment"), "PaymentTable"),
    (_prefix_or_postfix("invoice"), "PaymentTable"),
    (_prefix_or_postfix("billing"), "PaymentTable"),
]


def infer_entity_type(table_name: str) -> str:
    """Infer a table's business entity type deterministically from its name.

    Metabase parity patterns plus SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 3
    (item/sku, supplier, payment/invoice/billing). Returns 'GenericTable'
    when no pattern matches. No LLM.
    """
    if not table_name:
        return "GenericTable"
    name_lower = table_name.lower()
    for pattern, entity_type in ENTITY_TYPE_PATTERNS:
        if pattern.search(name_lower):
            return entity_type
    return "GenericTable"


# ---------------------------------------------------------------------------
# Cruft / framework table detection (mirrors Metabase sync_metadata/tables.clj)
#
# Metabase's `crufty-table-patterns` marks known framework/internal tables
# (Django, Drupal, Rails, Liquibase, ...) as `:visibility_type :cruft` so they
# are hidden from users but still synced. We keep the same set verbatim: exact
# regexes, case-insensitive `re.search` matching (Clojure `re-find` after
# `u/lower-case-en`). These tables are metadata/framework junk, not business
# data, so we tag them `is_cruft` and keep them out of LLM enrichment.
# ---------------------------------------------------------------------------
CRUFT_TABLE_PATTERNS: List[re.Pattern] = [
    # --- Django ---
    re.compile(r"^auth_group$"),
    re.compile(r"^auth_group_permissions$"),
    re.compile(r"^auth_permission$"),
    re.compile(r"^auth_user$"),
    re.compile(r"^django_admin_log$"),
    re.compile(r"^django_content_type$"),
    re.compile(r"^django_migrations$"),
    re.compile(r"^django_session$"),
    re.compile(r"^django_site$"),
    re.compile(r"^south_migrationhistory$"),
    re.compile(r"^user_groups$"),
    re.compile(r"^user_user_permissions$"),
    # --- Drupal ---
    re.compile(r".*_cache$"),
    re.compile(r".*_revision$"),
    re.compile(r"^advagg_.*"),
    re.compile(r"^apachesolr_.*"),
    re.compile(r"^authmap$"),
    re.compile(r"^autoload_registry.*"),
    re.compile(r"^batch$"),
    re.compile(r"^blocked_ips$"),
    re.compile(r"^cache.*"),
    re.compile(r"^captcha_.*"),
    re.compile(r"^config$"),
    re.compile(r"^field_revision_.*"),
    re.compile(r"^flood$"),
    re.compile(r"^node_revision.*"),
    re.compile(r"^queue$"),
    re.compile(r"^rate_bot_.*"),
    re.compile(r"^registry.*"),
    re.compile(r"^router.*"),
    re.compile(r"^semaphore$"),
    re.compile(r"^sequences$"),
    re.compile(r"^watchdog$"),
    # --- Rails / Active Record ---
    re.compile(r"^schema_migrations$"),
    re.compile(r"^ar_internal_metadata$"),
    # --- Laravel (SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 5) ---
    re.compile(r"^migrations$"),
    re.compile(r"^password_resets$"),
    # --- General migration tooling (SEMANTIC_LAYER_IMPROVEMENT_PLAN Phase 5) ---
    re.compile(r"^alembic_version$"),
    re.compile(r"^flyway_schema_history$"),
    re.compile(r"^knex_migrations$"),
    re.compile(r"^schema_version$"),
    # --- PostGIS ---
    re.compile(r"^spatial_ref_sys$"),
    # --- nginx ---
    re.compile(r"^nginx_access_log$"),
    # --- Liquibase ---
    re.compile(r"^databasechangelog$"),
    re.compile(r"^databasechangeloglock$"),
    # --- Lobos ---
    re.compile(r"^lobos_migrations$"),
    # --- MSSQL ---
    re.compile(r"^syncobj_0x.*"),
]


def is_cruft_table(table_name: str) -> bool:
    """Return True if a table name matches Metabase's cruft/framework patterns.

    Mirrors `crufty-table-patterns` in `metabase/sync/sync_metadata/tables.clj`.
    Returns True for known framework/internal tables (Django, Drupal, Rails,
    Liquibase, etc.). No LLM.
    """
    if not table_name:
        return False
    name_lower = table_name.lower()
    return any(pattern.search(name_lower) for pattern in CRUFT_TABLE_PATTERNS)


def agent1b_table_classifier(state: dict) -> dict:
    """Classify each table deterministically. No LLM."""
    tables = state.get("tables", [])
    if not tables:
        return state

    for table in tables:
        table["table_type"] = _classify_table(table)
        table["entity_type"] = infer_entity_type(table["table_name"])
        table["is_cruft"] = is_cruft_table(table["table_name"])

    state["tables"] = tables
    logger.debug("Agent 1B classified %d tables", len(tables))
    return state


def _derive_row_grain(table: Dict[str, Any]) -> Dict[str, Any]:
    """Describe technical row identity without inventing business semantics."""
    primary_key = [str(value) for value in table.get("primary_key") or [] if value]
    source = str(table.get("pk_source") or ("ddl" if primary_key else "none"))
    if primary_key:
        return {
            "kind": "primary_key",
            "key_columns": primary_key,
            "source": source,
            "confidence": 0.75 if source == "inferred" else 1.0,
        }
    return {
        "kind": "unknown",
        "key_columns": [],
        "source": "none",
        "confidence": 0.0,
    }


# ---------------------------------------------------------------------------
# Agent 1C — LLM semantic enrichment (gpt-5.4-mini)
# ---------------------------------------------------------------------------

_TABLE_EMBEDDING_PROMPT = """\
You are a data analyst creating semantic search text for a database table.

Table: {table_name}
Type: {table_type}
Columns: {col_count}
Primary Key: {pk_cols}
Has Temporal Columns: {has_temporal}
Has Status Columns: {has_status}

Generate semantic search text (2-4 sentences) that captures:
- What this table represents (business meaning)
- Its role in the data model (transactional/dimensional/reference)
- Key characteristics (temporal, status tracking, etc.)
- "Also known as:" with 3-6 common business synonyms or alternative names for what this table represents.

Natural business language only. No SQL, no column paths, no technical symbols.
Return ONLY the semantic text, no quotes, no explanation."""


# ---------------------------------------------------------------------------
# PK Inference Helper
# ---------------------------------------------------------------------------

_PK_INFERENCE_PROMPT = """\
You are a database architect analyzing table structures to identify likely primary keys.

Tables and their columns:
{table_info}

For each table WITHOUT an explicit PRIMARY KEY, identify the most likely primary key column(s).
Think about:
- Columns named 'id', 'code', 'key', 'num', 'no' (common PK patterns)
- Columns marked NOT NULL with DEFAULT 0 or AUTO_INCREMENT (identity patterns)
- Columns that appear to be unique identifiers for the entity
- Columns that would logically identify a single row

Return a JSON object with key "inferred_pks" mapping table names to their inferred primary key columns:
{{
  "inferred_pks": {{
    "table_name": ["column_name"],
    "another_table": ["col1", "col2"]
  }}
}}

If a table truly has no suitable PK candidate, omit it from inferred_pks.
No explanation, no markdown, just the JSON object."""


async def _infer_missing_primary_keys(tables: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    For tables without explicit primary keys, use LLM to infer the most likely PK.
    Marks inferred PKs with pk_source='inferred' and lower confidence.
    """
    import asyncio
    tables_without_pk = [t for t in tables if not t.get("primary_key")]
    
    if not tables_without_pk:
        logger.debug("Agent 1C: All tables have explicit primary keys, skipping inference")
        return tables
    
    logger.info("Agent 1C: Found %d tables without explicit primary keys, attempting LLM inference", len(tables_without_pk))
    
    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        llm = get_llm_lite()
    except Exception as e:
        logger.warning("Agent 1C: Could not load LLM for PK inference: %s", e)
        return tables
    
    table_info_lines = []
    for t in tables_without_pk:
        cols = [f"{c['name']} ({c['type']}, nullable={c['nullable']})" for c in t.get("columns", [])]
        table_info_lines.append(f"  {t['table_name']}: {', '.join(cols)}")
    table_info = "\n".join(table_info_lines)
    
    from knowledge_base.models.agent_outputs import PKInference

    structured_llm = llm.with_structured_output(PKInference, method="function_calling")
    prompt = _PK_INFERENCE_PROMPT.format(table_info=table_info)

    inferred_pks = {}
    try:
        result: PKInference = await structured_llm.ainvoke(prompt)
        inferred_pks = result.inferred_pks
        logger.info("Agent 1C: LLM inferred PKs for %d tables", len(inferred_pks))
    except Exception as e:
        logger.warning("Agent 1C: PK inference failed: %s", e)
    
    for table in tables:
        if table["table_name"] in inferred_pks:
            inferred_pk_cols = inferred_pks[table["table_name"]]
            if isinstance(inferred_pk_cols, list) and len(inferred_pk_cols) > 0:
                table["primary_key"] = inferred_pk_cols
                table["pk_source"] = "inferred"
                logger.info("Agent 1C: Inferred PK for '%s': %s", table["table_name"], inferred_pk_cols)
        else:
            if not table.get("primary_key"):
                table["pk_source"] = "none"
    
    return tables


# Batch size for Agent 1C LLM calls — keeps prompts well within token limits.
# 323 tables in one shot → JSON truncation → JSONDecodeError → pipeline crash.
_AGENT1C_BATCH_SIZE = 50

_AGENT1C_BATCH_PROMPT = """\
You are a database architect creating semantic search text for database tables.

Below are {batch_size} tables with their column names. For each table generate
semantic search text (2-4 sentences) that captures:
- The business entity or concept it represents
- Its role in the data model (transactional/reference/log/bridge)
- Key characteristics (temporal tracking, status management, etc.)
- "Also known as:" with 3-6 common business synonyms or alternative names for what this table represents.

Natural business language only. No SQL, no column paths, no technical symbols.

Return a JSON object with key "descriptions" mapping each table name to its description:
{{
  "descriptions": {{
    "table_name": "description …"
  }}
}}

No explanation, no markdown, just the JSON object.

Tables:
{table_list}"""


async def agent1c_table_enricher(state: dict) -> dict:
    """Generate universal KB records for tables with semantic enrichment via LLM.

    Batches tables in groups of _AGENT1C_BATCH_SIZE to avoid exceeding the
    LLM context window (a single prompt for 323 tables ~400 K chars causes
    JSON truncation and JSONDecodeError on every attempt, then the old code
    raised an exception that silently wiped state["tables"] from LangGraph).

    On any LLM failure the agent falls back to deterministic descriptions so
    the pipeline NEVER loses the table list produced by agents 1A/1B.
    """
    import asyncio
    import hashlib
    from datetime import datetime

    tables = state.get("tables", [])
    if not tables:
        return state

    llm_embeddings: dict = {}

    # ── Try LLM (batched) ────────────────────────────────────────────────────
    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        llm = get_llm_lite()

        # Pre-fill from doc_context if available
        doc_context = state.get("doc_context")
        if doc_context and hasattr(doc_context, "table_descriptions"):
            print(f"[AGENT 1C] doc_context available — {len(doc_context.table_descriptions)} table descriptions, {len(doc_context.relationships)} relationships")
            pre_filled = 0
            for table in tables:
                name = table["table_name"]
                if name in doc_context.table_descriptions:
                    cand = str(doc_context.table_descriptions[name] or "").strip()
                    if cand and cand.lower() != name.lower() and len(cand) >= 10:
                        llm_embeddings[name] = cand
                        pre_filled += 1
            print(f"[AGENT 1C] Doc context pre-filled {pre_filled}/{len(tables)} table descriptions")
            if pre_filled > 0:
                # Show a sample of what was pre-filled
                sample = list(doc_context.table_descriptions.items())[:3]
                for tname, tdesc in sample:
                    print(f"[AGENT 1C]   pre-filled '{tname}': {str(tdesc)[:80]}")
                if len(doc_context.table_descriptions) > 3:
                    print(f"[AGENT 1C]   … and {len(doc_context.table_descriptions) - 3} more")
                tables_for_llm = [t for t in tables if t["table_name"] not in llm_embeddings]
                if tables_for_llm:
                    print(f"[AGENT 1C] LLM will run for remaining {len(tables_for_llm)} tables (skipping {pre_filled} from doc)")
                else:
                    print(f"[AGENT 1C] All {len(tables)} tables pre-filled from doc_context — skipping LLM entirely")
            else:
                tables_for_llm = tables
                print("[AGENT 1C] Doc context had no matching table descriptions — LLM runs for all tables")
        else:
            tables_for_llm = tables
            print(f"[AGENT 1C] No doc_context — LLM runs for all {len(tables)} tables")

        # Never spend LLM calls describing cruft/framework tables — they are
        # tagged for hiding, not business data worth semantic search text.
        cruft_count = sum(1 for t in tables_for_llm if t.get("is_cruft"))
        if cruft_count:
            tables_for_llm = [t for t in tables_for_llm if not t.get("is_cruft")]
            print(f"[AGENT 1C] Skipping {cruft_count} cruft tables from LLM enrichment")

        batches = [
            tables_for_llm[i: i + _AGENT1C_BATCH_SIZE]
            for i in range(0, len(tables_for_llm), _AGENT1C_BATCH_SIZE)
        ]
        logger.info("Agent 1C: firing %d LLM batch(es) for %d tables", len(batches), len(tables_for_llm))

        from knowledge_base.models.agent_outputs import TableDescriptions

        structured_llm_1c = llm.with_structured_output(TableDescriptions, method="function_calling")

        async def _call_batch(batch_num: int, batch: list) -> dict:
            table_list = "\n".join(
                f"  {t['table_name']}: {', '.join(c['name'] for c in t.get('columns', []))}"
                for t in batch
            )
            prompt = _AGENT1C_BATCH_PROMPT.format(
                batch_size=len(batch),
                table_list=table_list,
            )
            try:
                result: TableDescriptions = await structured_llm_1c.ainvoke(prompt)
                descriptions = result.descriptions
                if descriptions:
                    logger.info(
                        "Agent 1C: batch %d/%d — %d/%d tables enriched",
                        batch_num, len(batches), len(descriptions), len(batch),
                    )
                    return descriptions
                logger.warning("Agent 1C: batch %d returned empty descriptions", batch_num)
                return {}
            except Exception as be:
                logger.warning(
                    "Agent 1C: batch %d failed: %s: %s",
                    batch_num, type(be).__name__, str(be)[:120],
                )
                return {}

        tasks = [_call_batch(i + 1, batch) for i, batch in enumerate(batches)]
        results = await asyncio.gather(*tasks)
        for partial in results:
            llm_embeddings.update(partial)

        logger.info(
            "Agent 1C: LLM enrichment complete — %d/%d tables got descriptions",
            len(llm_embeddings), len(tables),
        )

    except Exception as e:
        # LLM unavailable (missing API key, network error, etc.) — not fatal.
        # We fall through to deterministic fallback for all tables.
        logger.warning(
            "Agent 1C: LLM setup failed, using deterministic fallback for all tables: %s", e
        )

    tables = await _infer_missing_primary_keys(tables)

    annotations = []
    record_counts = state.get("record_counts", {})
    table_index = record_counts.get("agent1", 0) + 1

    for table in tables:
        try:
            table_name = table["table_name"]
            full_name = table.get("full_name", table_name)
            col_count = len(table.get("columns", []))
            pk_cols = table.get("primary_key", [])
            pk_str = ", ".join(pk_cols) if pk_cols else "none"
            table_type = table.get("table_type", "unknown")
            has_temporal = table.get("has_timestamp", False)
            has_status = table.get("has_status_column", False)
            fk_list = table.get("foreign_keys", [])
            pk_source = table.get("pk_source", "ddl")
            row_grain = _derive_row_grain(table)
            table["row_grain"] = row_grain

            tags = ["table"]
            is_cruft = bool(table.get("is_cruft"))
            if is_cruft:
                tags.append("cruft")

            semantic_embedding = llm_embeddings.get(table_name, "")
            if not semantic_embedding:
                if is_cruft:
                    # cruft tables are deliberately skipped from LLM enrichment
                    semantic_embedding = f"Framework/internal table {table_name}"
                else:
                    logger.error("Agent 1C: Missing LLM embedding for table '%s'", table_name)
                    semantic_embedding = f"Table {table_name} with {col_count} columns"
            col_names = [c.get("name", "") for c in table.get("columns", [])]
            input_str = f"{table_name}:{table_type}:{col_count}:{pk_str}"
            input_hash = hashlib.md5(input_str.encode()).hexdigest()

            if pk_source == "inferred":
                confidence = 0.75
                review_required = True
            elif pk_source == "none":
                confidence = 0.97
                review_required = False
            else:
                confidence = 0.97
                review_required = False

            record = {
                "id": f"a1-{table_index:03d}",
                "type": "table",
                "sourceagent": "agent1",
                "version": 1,
                "structureddata": {
                    "tablename": table_name,
                    "primarykey": pk_cols,
                    "pk_source": pk_source,
                    "foreignkeys": fk_list,
                    "tabletype": table_type,
                    "entitytype": table.get("entity_type", "GenericTable"),
                    "iscruft": is_cruft,
                    "hasstatuscolumn": has_status,
                    "hastimecolumns": has_temporal,
                    "row_grain": row_grain,
                    "business_purpose": semantic_embedding,
                    "columns": [
                        {
                            "name": c.get("name", ""),
                            "type": c.get("type", "unknown"),
                            "is_primary_key": c.get("name") in pk_cols,
                        }
                        for c in table.get("columns", [])
                    ],
                    "annotations": {
                        "businesspurpose": semantic_embedding,
                        "domain": None,
                    },
                },
                "embeddingtext": "",
                "metadata": {
                    "tables": [table_name],
                    "columns": col_names,
                    "tags": tags,
                },
                "createdat": datetime.utcnow().isoformat() + "Z",
                "error": None,
                "inputhash": input_hash,
                "status": "extracted",
                "confidence": confidence,
                "llm_enriched": not is_cruft,
                "review_required": review_required,
            }

            annotations.append(record)
            table_index += 1

        except Exception as e:
            logger.error("Agent 1C: failed to process table '%s': %s", table.get("table_name", "?"), e)
            continue

    # Enrich non-cruft table records with rich prose and synonyms. Cruft tables
    # keep their deterministic fallback text so no LLM cost is spent on them.
    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text
    enrichable = [a for a in annotations if not a.get("structureddata", {}).get("iscruft")]
    await enrich_records_with_llm_embedding_text(enrichable, "table")

    state["table_annotations"] = annotations
    doc_context = state.get("doc_context")
    pre_filled = len(doc_context.table_descriptions) if doc_context and hasattr(doc_context, "table_descriptions") else 0
    llm_enriched = len(llm_embeddings)
    fallback_count = len(annotations) - llm_enriched
    print(f"[AGENT 1C] Final: {len(annotations)} table annotations — from doc: ~{pre_filled}, from LLM: ~{llm_enriched - pre_filled}, from fallback: {fallback_count}")
    logger.debug("Agent 1C generated %d universal KB records for tables", len(annotations))
    return state


async def agent1_tables(state: dict) -> dict:
    """Run Agent 1A → 1B → 1C in sequence.

    Even if 1C raises an unexpected exception, the `tables` key set by 1A/1B
    is preserved so downstream agents (2, 3, …) are never handed an empty list.
    """
    state = agent1a_table_parser(state)
    if state.get("error") and not state.get("tables"):
        return state
    state = agent1b_table_classifier(state)
    try:
        state = await agent1c_table_enricher(state)
    except Exception as e:
        # 1C only generates KB records + embedding texts — the structural
        # `tables` list produced by 1A is already in state and must survive.
        logger.error(
            "Agent 1C raised an unexpected exception (non-fatal — tables preserved): %s", e
        )
        # Ensure table_annotations is at least an empty list so later agents
        # don't KeyError on it.
        if "table_annotations" not in state:
            state["table_annotations"] = []
    return state
