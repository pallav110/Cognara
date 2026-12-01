"""
Agent 2 — Column Intelligence

Sub-steps:
  2A: Deterministic column profiler (no LLM)
  2B: Aggregation + null-handling classifier (no LLM)
  2C: Semantic enrichment via gpt-5.4-mini
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List

from knowledge_base.models.schema_contract import validate_column, make_column_id

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Heuristic keyword sets
# ---------------------------------------------------------------------------

_IDENTIFIER_HINTS = {"id", "key", "code", "emp_no", "uuid", "num", "no"}
_METRIC_NAME_HINTS = {"amount", "total", "price", "qty", "count", "revenue", "cost", "quantity", "value"}
_TEMPORAL_HINTS = {"date", "time", "created", "updated", "modified", "deleted", "timestamp", "at"}

# ---------------------------------------------------------------------------
# Name-based semantic type classification (mirrors Metabase analyze/classifiers/name.clj)
#
# Metabase classifies a column's semantic type deterministically from its NAME
# AND a set of valid BASE TYPES. Each pattern is a tuple:
#     (regex, valid_base_types, semantic_type)
# The semantic type only applies when the column name matches the regex AND
# the column's base type is in the valid set. Field names are lowercased before
# matching. Patterns are tried top-to-bottom, so more specific types (e.g. Date
# before DateTime) must come first.
#
# Base-type sets (mapped from Metabase's Clojure type hierarchy to SQL types):
#   any-type        -> matches ALL base types
#   float-type      -> SQL: float, double, real, decimal, numeric (fp subset)
#   int-type        -> SQL: int, integer, bigint, smallint, tinyint
#   int-or-text     -> union of int-type and text-type
#   text-type       -> SQL: varchar, char, text, longtext, mediumtext, tinytext
#   number-type     -> SQL: any numeric (int + float + decimal)
#   date-type       -> SQL: date
#   time-type       -> SQL: time
#   timestamp-type  -> SQL: timestamp, datetime
# ---------------------------------------------------------------------------
_ANY_BT = None  # sentinel: matches any base type
_FLOAT_BT = {"float", "double", "real", "decimal", "numeric", "money"}
_INT_BT = {"int", "integer", "bigint", "smallint", "tinyint"}
_INT_OR_TEXT_BT = _INT_BT | {"varchar", "char", "text", "longtext", "mediumtext", "tinytext"}
_TEXT_BT = {"varchar", "char", "text", "longtext", "mediumtext", "tinytext", "enum", "set"}
_NUMBER_BT = _INT_BT | _FLOAT_BT
_TIMESTAMP_BT = {"timestamp", "datetime", "timestamptz", "datetime2", "datetimeoffset", "smalldatetime"}
_TIME_BT = {"time", "timetz"}
_DATE_BT = {"date"}

SEMANTIC_TYPE_PATTERNS: List[tuple] = [
    # --- primary key / id (any base type) ---
    (re.compile(r"^id$"), _ANY_BT, "PK"),
    # --- longitude (float) ---
    (re.compile(r"^lon$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^.*_lon$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^.*_lng$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^.*_long$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^.*_longitude$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^lng$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^long$"), _FLOAT_BT, "Longitude"),
    (re.compile(r"^longitude$"), _FLOAT_BT, "Longitude"),
    # --- latitude (float) ---
    (re.compile(r"^lat$"), _FLOAT_BT, "Latitude"),
    (re.compile(r"^.*_lat$"), _FLOAT_BT, "Latitude"),
    (re.compile(r"^latitude$"), _FLOAT_BT, "Latitude"),
    (re.compile(r"^.*_latitude$"), _FLOAT_BT, "Latitude"),
    # --- category / enumeration (text) ---
    (re.compile(r"^.*_type$"), _TEXT_BT, "Category"),
    (re.compile(r"^currency$"), _TEXT_BT, "Category"),
    (re.compile(r"^gender$"), _TEXT_BT, "Category"),
    (re.compile(r"^role$"), _TEXT_BT, "Category"),
    (re.compile(r"^sex$"), _TEXT_BT, "Category"),
    (re.compile(r"^status$"), _TEXT_BT, "Category"),
    (re.compile(r"^type$"), _TEXT_BT, "Category"),
    # --- url (text) ---
    (re.compile(r"^.*_url$"), _TEXT_BT, "URL"),
    (re.compile(r"^url$"), _TEXT_BT, "URL"),
    # --- city / country (text) ---
    (re.compile(r"^city$"), _TEXT_BT, "City"),
    (re.compile(r"^country"), _TEXT_BT, "Country"),
    (re.compile(r"_country$"), _TEXT_BT, "Country"),
    # --- name (text) ---
    (re.compile(r"^first(?:_?)name$"), _TEXT_BT, "Name"),
    (re.compile(r"^full(?:_?)name$"), _TEXT_BT, "Name"),
    (re.compile(r"^last(?:_?)name$"), _TEXT_BT, "Name"),
    (re.compile(r"^name$"), _TEXT_BT, "Name"),
    # --- zip / postal code (int or text) ---
    (re.compile(r"^postal(?:_?)code$"), _INT_OR_TEXT_BT, "ZipCode"),
    (re.compile(r"^zip(?:_?)code$"), _INT_OR_TEXT_BT, "ZipCode"),
    # --- discount (number) ---
    (re.compile(r"discount"), _NUMBER_BT, "Discount"),
    # --- income (number) ---
    (re.compile(r"income"), _NUMBER_BT, "Income"),
    # --- quantity / count (int) ---
    (re.compile(r"quantity"), _INT_BT, "Quantity"),
    (re.compile(r"count$"), _INT_BT, "Quantity"),
    (re.compile(r"number"), _INT_BT, "Quantity"),
    (re.compile(r"^num_"), _INT_BT, "Quantity"),
    # --- join date/time/timestamp ---
    (re.compile(r"join"), _DATE_BT, "JoinDate"),
    (re.compile(r"join"), _TIME_BT, "JoinTime"),
    (re.compile(r"join"), _TIMESTAMP_BT, "JoinTimestamp"),
    # --- creation date/time/timestamp ---
    (re.compile(r"create"), _DATE_BT, "CreationDate"),
    (re.compile(r"create"), _TIME_BT, "CreationTime"),
    (re.compile(r"create"), _TIMESTAMP_BT, "CreationTimestamp"),
    (re.compile(r"start"), _DATE_BT, "CreationDate"),
    (re.compile(r"start"), _TIME_BT, "CreationTime"),
    (re.compile(r"start"), _TIMESTAMP_BT, "CreationTimestamp"),
    # --- cancellation date/time/timestamp ---
    (re.compile(r"cancel"), _DATE_BT, "CancelationDate"),
    (re.compile(r"cancel"), _TIME_BT, "CancelationTime"),
    (re.compile(r"cancel"), _TIMESTAMP_BT, "CancelationTimestamp"),
    # --- deletion date/time/timestamp ---
    (re.compile(r"delet(?:e|i)"), _DATE_BT, "DeletionDate"),
    (re.compile(r"delet(?:e|i)"), _TIME_BT, "DeletionTime"),
    (re.compile(r"delet(?:e|i)"), _TIMESTAMP_BT, "DeletionTimestamp"),
    # --- update date/time/timestamp ---
    (re.compile(r"update"), _DATE_BT, "UpdatedDate"),
    (re.compile(r"update"), _TIME_BT, "UpdatedTime"),
    (re.compile(r"update"), _TIMESTAMP_BT, "UpdatedTimestamp"),
    # --- source / channel ---
    (re.compile(r"source"), _INT_OR_TEXT_BT, "Source"),
    (re.compile(r"channel"), _INT_OR_TEXT_BT, "Source"),
    # --- share / percent (float) ---
    (re.compile(r"share"), _FLOAT_BT, "Share"),
    (re.compile(r"percent"), _FLOAT_BT, "Share"),
    (re.compile(r"rate$"), _FLOAT_BT, "Share"),
    # --- margin / cost / duration (number) ---
    (re.compile(r"margin"), _NUMBER_BT, "GrossMargin"),
    (re.compile(r"cost"), _NUMBER_BT, "Cost"),
    (re.compile(r"duration"), _NUMBER_BT, "Duration"),
    # --- author (int or text) ---
    (re.compile(r"author"), _INT_OR_TEXT_BT, "Author"),
    (re.compile(r"creator"), _INT_OR_TEXT_BT, "Author"),
    (re.compile(r"created(?:_?)by"), _INT_OR_TEXT_BT, "Author"),
    # --- owner (int or text) ---
    (re.compile(r"owner"), _INT_OR_TEXT_BT, "Owner"),
    # --- company / vendor (int or text) ---
    (re.compile(r"company"), _INT_OR_TEXT_BT, "Company"),
    (re.compile(r"vendor"), _INT_OR_TEXT_BT, "Company"),
    # --- subscription (int or text) ---
    (re.compile(r"subscription"), _INT_OR_TEXT_BT, "Subscription"),
    # --- score / rating / stars (number) ---
    (re.compile(r"score"), _NUMBER_BT, "Score"),
    (re.compile(r"rating"), _NUMBER_BT, "Score"),
    (re.compile(r"stars"), _NUMBER_BT, "Score"),
    # --- description / title / comment (text) ---
    (re.compile(r"description"), _TEXT_BT, "Description"),
    (re.compile(r"title"), _TEXT_BT, "Title"),
    (re.compile(r"comment"), _TEXT_BT, "Comment"),
    # --- birthdate (date / timestamp) ---
    (re.compile(r"birthda(?:te|y)"), _DATE_BT, "Birthdate"),
    (re.compile(r"birthda(?:te|y)"), _TIMESTAMP_BT, "Birthdate"),
    (re.compile(r"(?:te|y)(?:_?)of(?:_?)birth"), _DATE_BT, "Birthdate"),
    (re.compile(r"(?:te|y)(?:_?)of(?:_?)birth"), _TIMESTAMP_BT, "Birthdate"),
]


def _base_type_set(base_type: str) -> frozenset:
    """Return the set of pattern base-types the given base type belongs to."""
    _bt = _base_type(base_type)
    if _bt in _FLOAT_BT:
        return _FLOAT_BT
    if _bt in _INT_BT:
        return _INT_BT
    if _bt in _TEXT_BT:
        return _TEXT_BT  # text set includes enum/set
    if _bt in _NUMBER_BT:
        return _NUMBER_BT
    if _bt in _TIMESTAMP_BT:
        return _TIMESTAMP_BT
    if _bt in _TIME_BT:
        return _TIME_BT
    if _bt in _DATE_BT:
        return _DATE_BT
    return frozenset()


def classify_semantic_type_by_name(column_name: str, datatype: str) -> str | None:
    """Classify a column's semantic type deterministically from its name + base type.

    Mirrors Metabase's `semantic-type-for-name-and-base-type` in
    `analyze/classifiers/name.clj`. Returns the semantic type string (e.g.
    'Email', 'CreationTimestamp') or None if no pattern matches.

    NOTE: Metabase's name.clj does NOT classify 'email'/'phone' by name pattern
    (those are handled by the database/sync layer). We keep the classification
    to the exact Metabase pattern set for parity.
    """
    if not column_name:
        return None
    name_lower = column_name.lower()
    actual_set = _base_type_set(datatype)
    for pattern, valid_base_types, semantic_type in SEMANTIC_TYPE_PATTERNS:
        if valid_base_types is not _ANY_BT and not (actual_set & valid_base_types):
            continue
        if pattern.search(name_lower):
            return semantic_type
    return None

_NUMERIC_TYPES = {"int", "integer", "bigint", "smallint", "tinyint", "float", "double", "decimal", "numeric", "real", "money"}
_TEMPORAL_TYPES = {
    "date", "datetime", "timestamp", "timestamptz", "time", "timetz",
    "smalldatetime", "datetime2", "datetimeoffset",
}
_BOOLEAN_TYPES = {"bool", "boolean", "bit"}

_SUM_HINTS = {"amount", "total", "revenue", "price", "cost", "value", "sales", "balance"}
_AVG_HINTS = {"rate", "score", "percentage", "percent", "ratio", "avg", "average"}
_COUNT_HINTS = {"count", "qty", "quantity", "num", "number"}


def _base_type(datatype: str) -> str:
    """Strip length/precision from datatype, e.g. 'varchar(100)' → 'varchar'."""
    return re.split(r"[\s(]", datatype.strip().lower())[0]


def _is_numeric(datatype: str) -> bool:
    return _base_type(datatype) in _NUMERIC_TYPES


def _is_temporal_type(datatype: str) -> bool:
    return _base_type(datatype) in _TEMPORAL_TYPES


def _semantic_roles(column: Dict[str, Any]) -> List[str]:
    """Return deterministic, machine-readable roles without forcing exclusivity."""
    name = str(column.get("column") or "")
    datatype = str(column.get("datatype") or "")
    tokens = set(name.lower().split("_"))
    roles: List[str] = []

    def add(role: str) -> None:
        if role not in roles:
            roles.append(role)

    if column.get("is_primary"):
        add("primary_identifier")
    if column.get("is_foreign"):
        add("foreign_identifier")
    if column.get("is_identifier"):
        add("identifier")
    if column.get("is_temporal"):
        add("temporal")
    if column.get("is_metric"):
        add("numeric_measure")
        add("metric_candidate")
    if column.get("is_categorical"):
        add("categorical")
        add("dimension")
    if _base_type(datatype) in _BOOLEAN_TYPES:
        add("boolean")
    if tokens & {"status", "state"}:
        add("status")
        add("dimension")
    if tokens & {"amount", "price", "cost", "revenue", "sales", "balance"}:
        add("currency")
    if tokens & {"qty", "quantity", "count", "number"}:
        add("quantity")
    if tokens & {"percent", "percentage", "ratio", "rate"}:
        add("percentage")
    if tokens & {"name", "title", "label"}:
        add("name")
        add("dimension")
    if tokens & {"description", "details", "notes", "comment"}:
        add("description")
    if "email" in tokens:
        add("email")
    if tokens & {"phone", "mobile", "telephone"}:
        add("phone")
    if tokens & {"country", "state", "city", "region", "postal", "postcode", "zip"}:
        add("geography")
        add("dimension")
    return roles


def _name_contains_any(name: str, hints: set) -> bool:
    name_lower = name.lower()
    tokens = set(name_lower.split("_"))
    for hint in hints:
        if "_" in hint:
            if hint in name_lower:
                return True
        elif hint in tokens:
            return True
    return False


# ---------------------------------------------------------------------------
# Agent 2A — Deterministic column profiler
# ---------------------------------------------------------------------------

def agent2a_column_profiler(state: dict) -> dict:
    """Build a full column catalog from parsed tables. No LLM."""
    tables = state.get("tables", [])
    if not tables:
        state["error"] = "Agent 2A: no tables in state"
        state["columns"] = []
        return state

    # Build FK column lookup: {table_name: set of column names that are FKs}
    # Reads normalized ForeignKeyEntry shape: {column, ref_table, ref_column}
    fk_lookup: Dict[str, set] = {}
    for table in tables:
        fk_cols: set = set()
        for fk in table.get("foreign_keys", []):
            # Contract shape: singular `column` key
            col_val = fk.get("column")
            if col_val:
                fk_cols.add(col_val.lower())
        fk_lookup[table["table_name"].lower()] = fk_cols

    columns: List[Dict[str, Any]] = []
    for table in tables:
        table_name = table["table_name"]
        pk_set = {c.lower() for c in table.get("primary_key", [])}
        fk_set = fk_lookup.get(table_name.lower(), set())

        for col in table.get("columns", []):
            col_name: str = col["name"]
            datatype: str = col.get("type", "unknown")
            nullable: bool = col.get("nullable", True)
            col_lower = col_name.lower()

            is_primary = col_lower in pk_set
            is_foreign = col_lower in fk_set
            is_identifier = (
                is_primary
                or is_foreign
                or _name_contains_any(col_name, _IDENTIFIER_HINTS)
            )
            is_metric = (
                _is_numeric(datatype)
                and _name_contains_any(col_name, _METRIC_NAME_HINTS)
            )
            is_temporal = (
                _is_temporal_type(datatype)
                or _name_contains_any(col_name, _TEMPORAL_HINTS)
            )

            # Name-based semantic type (deterministic, mirrors Metabase name.clj).
            # Do not overwrite PK/FK — those are determined by DB metadata and take
            # precedence (Metabase also skips name inference when a PK/FK is set).
            semantic_type = None
            if not is_primary and not is_foreign:
                semantic_type = classify_semantic_type_by_name(col_name, datatype)

            columns.append({
                "column_id": make_column_id(table_name, col_name),
                "type": "column",
                "table": table_name,
                "column": col_name,
                "datatype": datatype,
                "nullable": nullable,
                "is_primary": is_primary,
                "is_foreign": is_foreign,
                "is_identifier": is_identifier,
                "is_metric": is_metric,
                "is_temporal": is_temporal,
                "semantic_type": semantic_type,
                "comment": col.get("comment"),
                "confidence": 0.90,          # deterministic parse — high confidence
                "flagged_for_review": False,
                "embedding_text": f"column: {make_column_id(table_name, col_name)} ({datatype})",
            })

    state["columns"] = columns
    logger.debug("Agent 2A profiled %d columns across %d tables", len(columns), len(tables))
    return state

# ---------------------------------------------------------------------------
# Agent 2B — Aggregation + null-handling classifier
# ---------------------------------------------------------------------------

def _classify_aggregation(col: Dict[str, Any]) -> str:
    name = col["column"]
    datatype = col["datatype"]
    numeric = _is_numeric(datatype)

    if numeric and _name_contains_any(name, _SUM_HINTS):
        return "SUM"
    if numeric and _name_contains_any(name, _AVG_HINTS):
        return "AVG"
    if col["is_identifier"] or _name_contains_any(name, _COUNT_HINTS):
        return "COUNT"
    return "NONE"


def _classify_null_handling(col: Dict[str, Any]) -> str:
    if col["is_primary"] or col["is_temporal"]:
        return "STRICT"
    if col["is_metric"]:
        return "COALESCE"
    if col["is_identifier"] or col["is_foreign"]:
        return "IGNORE"
    return "IGNORE"


def agent2b_column_classifier(state: dict) -> dict:
    """Assign aggregation and null-handling behavior. No LLM."""
    columns = state.get("columns", [])
    if not columns:
        return state

    for col in columns:
        col["aggregation"] = _classify_aggregation(col)
        col["null_handling"] = _classify_null_handling(col)

    state["columns"] = columns
    logger.debug("Agent 2B classified aggregation/null handling for %d columns", len(columns))
    return state


# ---------------------------------------------------------------------------
# Agent 2C — LLM-based semantic embedding_text generation
# ---------------------------------------------------------------------------

_BATCH_COLUMN_EMBEDDING_PROMPT = """\
You are creating conservative semantic search text for database columns.

The input contains schema evidence, not proof of business purpose. For each column,
generate 1-2 short sentences that capture only:
- What the physical name most directly indicates the column stores
- A role explicitly supported by the supplied flags (identifier, metric candidate,
  timestamp, status, primary key, or foreign key)
- "Also known as:" with 3-6 common business synonyms or alternative names for what this column represents.

GROUNDING RULES:
- Never invent why the business collects a value or how people use it.
- Never claim the column supports analysis, performance measurement, planning,
  forecasting, optimization, reporting, decision-making, or quality assessment.
- Do not infer a completed business event merely because a date/timestamp exists.
- Do not invent joins, formulas, aggregations, entities, policies, or KPI definitions.
- A physical name may suggest a plain label, but it does not prove business meaning.
- If meaning is uncertain, say only what the name indicates and do not add a use case.
- Treat categorical sample values only as observed examples, never definitions.

Good: "Records the date indicated for delivery to the customer. Also known as: customer delivery date, delivered date."
Bad: "Used to identify completed deliveries and analyze fulfillment performance."

Natural business language only. No SQL, no column paths, no technical symbols.

Return a JSON array with the same order as input. Each element should have:
{{"column_index": <index>, "embedding_text": "<semantic description>"}}

Columns:
{columns_list}

Return ONLY the JSON array, no additional text or explanation."""


_UNSUPPORTED_PURPOSE_TERMS = re.compile(
    r"\b(?:analy[sz](?:e|ed|es|ing)|performance|planning|forecast(?:ing)?|"
    r"optimi[sz](?:e|ed|es|ing|ation)|decision[- ]making|quality assessment|"
    r"reporting|insights?)\b",
    re.IGNORECASE,
)


def _grounded_column_fallback(col: dict) -> str:
    """Describe only evidence visible in the schema; do not invent a use case."""
    label = str(col.get("column") or "value").replace("_", " ").strip()
    roles = []
    if col.get("is_primary"):
        roles.append("primary identifier")
    elif col.get("is_foreign") or col.get("is_identifier"):
        roles.append("identifier")
    if col.get("is_temporal"):
        roles.append("date or time value")
    elif col.get("is_metric"):
        roles.append("numeric value")
    role_text = f" The schema marks it as a {' and '.join(roles)}." if roles else ""
    return f"Stores the value named {label}.{role_text}".strip()


def _column_has_deterministic_semantics(col: dict) -> bool:
    """True when Phase 1 deterministic classification is enough — skip Agent 2C LLM."""
    if col.get("semantic_type"):
        return True
    if col.get("is_primary") or col.get("is_foreign"):
        return True
    if col.get("is_temporal") or col.get("is_metric"):
        return True
    return False


def _deterministic_semantic_embedding(col: dict, state: dict | None = None) -> str:
    """Build conservative embedding text from regex/schema evidence (no LLM)."""
    semantic_type = col.get("semantic_type")
    if semantic_type:
        label = str(col.get("column") or "column").replace("_", " ")
        text = (
            f"Column {label} ({col.get('datatype', 'unknown')}) "
            f"with semantic type {semantic_type}."
        )
    else:
        text = _grounded_column_fallback(col)

    if state is not None:
        is_cat, cat_vals = _get_categorical_info(col, state)
        if is_cat and cat_vals and "Categorical values:" not in text:
            text += f" [Categorical values: {', '.join(cat_vals)}]"
    return text


def _get_categorical_info(col: dict, state: dict) -> tuple[bool, list[str]]:
    """Helper to extract categorical status and values for a column from column or state."""
    cat_vals = col.get("categorical_values")
    if cat_vals:
        return True, list(cat_vals)
    if col.get("is_categorical") and cat_vals is not None:
        return True, list(cat_vals)

    profiles = state.get("categorical_profiles") or {}
    table_name = col.get("table", "")
    col_name = col.get("column", "")

    key_full = f"{table_name}.{col_name}"
    if key_full in profiles and profiles[key_full]:
        return True, list(profiles[key_full])

    col_id = col.get("column_id")
    if col_id and col_id in profiles and profiles[col_id]:
        return True, list(profiles[col_id])

    if col_name in profiles and profiles[col_name]:
        return True, list(profiles[col_name])

    return False, []


async def agent2c_column_enricher(state: dict) -> dict:
    """Generate universal KB records for columns with LLM-generated semantic embedding_text in a single batch call."""
    import hashlib
    from datetime import datetime

    columns = state.get("columns", [])
    _kb = logging.getLogger(f"kb_run.{state.get('company_code', '')}")
    if not columns:
        state["column_annotations"] = []
        return state

    _BATCH_SIZE = 75  # columns per LLM call — keeps prompts well within token limits

    _kb.info("[AGENT 2C] START — %d columns to enrich", len(columns))

    # Initialize LLM for semantic embedding generation
    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        llm = get_llm_lite()
        _kb.info("[AGENT 2C] LLM loaded — processing %d columns in batches of %d", len(columns), _BATCH_SIZE)
        print(f"[AGENT 2C] LLM loaded OK — processing {len(columns)} columns in batches of {_BATCH_SIZE}", flush=True)
    except Exception as e:
        logger.warning("Agent 2C: could not load LLM, using deterministic fallback: %s", e)
        _kb.warning("[AGENT 2C] Could not load LLM, using deterministic fallback: %s", e)
        print(f"[AGENT 2C] ERROR: could not load LLM — {e}", flush=True)
        llm = None

    # Build columns list for batched LLM calls
    embedding_texts = {}
    pre_filled_count = 0
    semantic_prefilled_count = 0
    fallback_used = False

    # Pre-fill from doc_context if available (highest priority — human/SOP hints).
    doc_context = state.get("doc_context")
    if doc_context and hasattr(doc_context, "column_hints"):
        hint_tables = list(doc_context.column_hints.keys())
        total_hints = sum(len(v) for v in doc_context.column_hints.values())
        print(
            f"[AGENT 2C] doc_context available — column hints for {len(hint_tables)} tables "
            f"({total_hints} total column hints): {hint_tables[:5]}"
            f"{'…' if len(hint_tables) > 5 else ''}"
        )
        for idx, col in enumerate(columns):
            hint = doc_context.column_hints.get(col["table"], {}).get(col["column"])
            if hint and hint.get("description"):
                embedding_texts[idx] = hint["description"]
                pre_filled_count += 1
        _kb.info(
            "[AGENT 2C] Doc context pre-filled %d/%d column descriptions",
            pre_filled_count,
            len(columns),
        )
        print(f"[AGENT 2C] Doc context pre-filled {pre_filled_count}/{len(columns)} column descriptions")

    # Phase 1: deterministic name/schema classification — skip LLM for obvious columns.
    for idx, col in enumerate(columns):
        if idx in embedding_texts:
            continue
        if _column_has_deterministic_semantics(col):
            embedding_texts[idx] = _deterministic_semantic_embedding(col, state)
            semantic_prefilled_count += 1
    if semantic_prefilled_count:
        _kb.info(
            "[AGENT 2C] Deterministic semantic classification pre-filled %d/%d columns",
            semantic_prefilled_count,
            len(columns),
        )
        print(
            f"[AGENT 2C] Deterministic semantics pre-filled {semantic_prefilled_count}/"
            f"{len(columns)} columns — skipping LLM for those",
            flush=True,
        )

    if llm:
        # Build list of (original_idx, col) for columns still needing LLM
        columns_for_llm = [(i, col) for i, col in enumerate(columns) if i not in embedding_texts]
        if not columns_for_llm:
            print(
                f"[AGENT 2C] All {len(columns)} columns pre-filled — skipping LLM entirely",
                flush=True,
            )
        else:
            print(f"[AGENT 2C] LLM will run for {len(columns_for_llm)} columns", flush=True)

        batches = [columns_for_llm[j:j + _BATCH_SIZE] for j in range(0, len(columns_for_llm), _BATCH_SIZE)]
        if batches:
            _kb.info(
                "[AGENT 2C] Firing %d LLM batch(es) in parallel for %d columns…",
                len(batches),
                len(columns_for_llm),
            )
            print(f"[AGENT 2C] Firing {len(batches)} LLM batch(es) in parallel …", flush=True)

        from knowledge_base.models.agent_outputs import ColumnEmbeddingBatch

        structured_llm = llm.with_structured_output(
            ColumnEmbeddingBatch,
            method="function_calling",
        )

        async def _call_batch(batch_num: int, batch: list):
            # batch is a list of (original_idx, col) tuples
            col_lines = []
            for local_idx, (original_idx, col) in enumerate(batch):
                is_cat, cat_vals = _get_categorical_info(col, state)
                cat_str = f", Categorical: Yes (Sample Values: {', '.join(cat_vals)})" if (is_cat and cat_vals) else ""
                col_lines.append(
                    f"[{local_idx}] Table: {col['table']}, Column: {col['column']}, "
                    f"Datatype: {col['datatype']}, Nullable: {col.get('nullable', True)}, "
                    f"Primary Key: {col.get('is_primary', False)}, Foreign Key: {col.get('is_foreign', False)}, "
                    f"Identifier: {col.get('is_identifier', False)}, Metric: {col.get('is_metric', False)}, "
                    f"Temporal: {col.get('is_temporal', False)}, Aggregation: {col.get('aggregation', 'NONE')}"
                    f"{cat_str}"
                )
            prompt = _BATCH_COLUMN_EMBEDDING_PROMPT.format(columns_list="\n".join(col_lines))
            try:
                result: ColumnEmbeddingBatch = await structured_llm.ainvoke(prompt)
                hits = {}
                for r in result.results:
                    local_idx = r.column_index
                    text = r.embedding_text.strip().strip('"\'')
                    if text and 0 <= local_idx < len(batch):
                        original_idx, column = batch[local_idx]
                        if _UNSUPPORTED_PURPOSE_TERMS.search(text):
                            _kb.warning(
                                "[AGENT 2C] Rejected unsupported purpose claim for column_index=%d",
                                original_idx,
                            )
                            text = _grounded_column_fallback(column)
                        hits[original_idx] = text
                print(f"[AGENT 2C]   Batch {batch_num}/{len(batches)}: {len(hits)}/{len(batch)} columns enriched", flush=True)
                return hits
            except Exception as e:
                logger.warning("Agent 2C: batch %d/%d failed: %s", batch_num, len(batches), e)
                print(f"[AGENT 2C]   Batch {batch_num}/{len(batches)} FAILED: {e}", flush=True)
                return {}

        if batches:
            tasks = [
                _call_batch(i + 1, batch)
                for i, batch in enumerate(batches)
            ]
            results = await asyncio.gather(*tasks)
            for partial in results:
                embedding_texts.update(partial)

        total_hits = len(embedding_texts)
        llm_hits = total_hits - pre_filled_count - semantic_prefilled_count
        _kb.info(
            "[AGENT 2C] All batches done — %d/%d enriched "
            "(doc_context: %d, deterministic: %d, LLM: %d, missing: %d)",
            total_hits,
            len(columns),
            pre_filled_count,
            semantic_prefilled_count,
            llm_hits,
            len(columns) - total_hits,
        )
        print(
            f"[AGENT 2C] All batches done — {total_hits}/{len(columns)} columns have descriptions "
            f"(from doc: {pre_filled_count}, deterministic: {semantic_prefilled_count}, "
            f"from LLM: {llm_hits}, still missing: {len(columns) - total_hits})",
            flush=True,
        )
        if total_hits == 0:
            print(f"[AGENT 2C] WARNING: 0 descriptions — all columns will use deterministic fallback", flush=True)
    else:
        fallback_used = True
        print(f"[AGENT 2C] LLM unavailable — using deterministic paths for {len(columns)} columns", flush=True)

    # Build KB records
    annotations = []
    record_counts = state.get("record_counts", {})
    col_index = record_counts.get("agent2", 0) + 1
    
    for idx, col in enumerate(columns):
        try:
            table_name = col["table"]
            col_name = col["column"]
            datatype = col["datatype"]
            column_id = col["column_id"]

            is_cat, cat_vals = _get_categorical_info(col, state)
            col["is_categorical"] = is_cat
            col["categorical_values"] = cat_vals
            semantic_roles = _semantic_roles(col)

            # Build tags - only the type of knowledge being built
            tags = ["column"]

            # Get embedding text from batch results or use fallback
            if idx in embedding_texts:
                embedding_text = embedding_texts[idx]
                if is_cat and cat_vals and "Categorical" not in embedding_text:
                    embedding_text += f" [Categorical values: {', '.join(cat_vals)}]"
                col_fallback_used = False
            else:
                # Deterministic fallback for this specific column
                cat_suffix = f" [Categorical values: {', '.join(cat_vals)}]" if (is_cat and cat_vals) else ""
                embedding_text = f"column: {table_name}.{col_name} ({datatype}){cat_suffix}"
                col_fallback_used = True

            # Generate input hash for deduplication
            input_str = f"{table_name}:{col_name}:{datatype}"
            input_hash = hashlib.md5(input_str.encode()).hexdigest()

            # Determine role
            if col.get("is_identifier"):
                role = "identifier"
            elif col.get("is_metric"):
                role = "metric"
            elif col.get("is_temporal"):
                role = "temporal"
            else:
                role = "regular"

            # Build universal KB record
            record = {
                "id": f"a2-{col_index:03d}",
                "type": "column",
                "sourceagent": "agent2",
                "version": 1,
                "structureddata": {
                    "table": table_name,
                    "column": col_name,
                    "datatype": datatype,
                    "role": role,
                    "semantic_roles": semantic_roles,
                    "is_primary": col.get("is_primary", False),
                    "is_foreign": col.get("is_foreign", False),
                    "is_categorical": is_cat,
                    "categorical_values": cat_vals,
                    "aggregation": col.get("aggregation", "NONE"),
                    "nullable": col.get("nullable", True),
                    "nullhandling": col.get("null_handling", "IGNORE"),
                    "annotations": {
                        "semanticlabel": col.get("semantic_type"),
                        "currencylike": False,
                    },
                },
                "embeddingtext": embedding_text,
                "metadata": {
                    "tables": [table_name],
                    "columns": [col_name],
                    "tags": tags,
                },
                "createdat": datetime.utcnow().isoformat() + "Z",
                "error": None,
                "inputhash": input_hash,
                "status": "extracted",
                "confidence": col.get("confidence", 0.90),
                "fallbackused": col_fallback_used or fallback_used,
            }
            
            annotations.append(record)
            col_index += 1

        except Exception as e:
            logger.warning(
                "Agent 2C: failed to process column '%s.%s': %s",
                col.get("table", "?"),
                col.get("column", "?"),
                e,
            )
            # Fallback record
            table_name = col.get("table", "unknown")
            col_name = col.get("column", "unknown")
            datatype = col.get("datatype", "unknown")
            is_cat, cat_vals = _get_categorical_info(col, state)
            col["is_categorical"] = is_cat
            col["categorical_values"] = cat_vals
            semantic_roles = _semantic_roles(col)
            cat_suffix = f" [Categorical values: {', '.join(cat_vals)}]" if (is_cat and cat_vals) else ""
            embedding_text = f"column: {table_name}.{col_name} ({datatype}){cat_suffix}"
            tags = ["column"]

            input_str = f"{table_name}:{col_name}:{datatype}"
            input_hash = hashlib.md5(input_str.encode()).hexdigest()

            if col.get("is_identifier"):
                role = "identifier"
            elif col.get("is_metric"):
                role = "metric"
            elif col.get("is_temporal"):
                role = "temporal"
            else:
                role = "regular"

            record = {
                "id": f"a2-{col_index:03d}",
                "type": "column",
                "sourceagent": "agent2",
                "version": 1,
                "structureddata": {
                    "table": table_name,
                    "column": col_name,
                    "datatype": datatype,
                    "role": role,
                    "semantic_roles": semantic_roles,
                    "is_primary": col.get("is_primary", False),
                    "is_foreign": col.get("is_foreign", False),
                    "is_categorical": is_cat,
                    "categorical_values": cat_vals,
                    "aggregation": col.get("aggregation", "NONE"),
                    "nullable": col.get("nullable", True),
                    "nullhandling": col.get("null_handling", "IGNORE"),
                    "annotations": {
                        "semanticlabel": col.get("semantic_type"),
                        "currencylike": False,
                    },
                },
                "embeddingtext": embedding_text,
                "metadata": {
                    "tables": [table_name],
                    "columns": [col_name],
                    "tags": tags,
                },
                "createdat": datetime.utcnow().isoformat() + "Z",
                "error": str(e),
                "inputhash": input_hash,
                "status": "extracted",
                "confidence": col.get("confidence", 0.90),
                "fallbackused": True,
            }
            
            annotations.append(record)
            col_index += 1

    state["column_annotations"] = annotations

    # ── Print summary of generated embedding texts ──────────────────────────
    llm_count  = sum(1 for a in annotations if not a.get("fallbackused"))
    fallb_count = len(annotations) - llm_count
    _kb.info(
        "[AGENT 2C] COMPLETE — %d column annotations (LLM-enriched: %d, fallback: %d)",
        len(annotations), llm_count, fallb_count,
    )
    print(f"\n[AGENT 2C] ===== COLUMN EMBEDDING TEXT RESULTS ({len(annotations)} columns) =====", flush=True)
    print(f"[AGENT 2C]  LLM-generated: {llm_count}  |  Fallback (deterministic): {fallb_count}", flush=True)
    print(f"[AGENT 2C] {'─'*70}", flush=True)
    current_table = None
    for a in annotations:
        t = a["structureddata"]["table"]
        col = a["structureddata"]["column"]
        text = a.get("embeddingtext", "")
        fb = " [FALLBACK]" if a.get("fallbackused") else ""
        if t != current_table:
            print(f"[AGENT 2C]  Table: {t}", flush=True)
            current_table = t
        print(f"[AGENT 2C]    {col}: {text}{fb}", flush=True)
    print(f"[AGENT 2C] {'─'*70}", flush=True)

    logger.debug("Agent 2C generated %d universal KB records for columns", len(annotations))
    return state


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def agent2_structural(state: dict) -> dict:
    """Run Agent 2A (profiler) → 2B (classifier) without LLM enrichment."""
    state = agent2a_column_profiler(state)
    if state.get("error") and not state.get("columns"):
        return state
    state = agent2b_column_classifier(state)
    return state


async def agent2_enricher(state: dict) -> dict:
    """Run Agent 2C (LLM enrichment using categorical profiles)."""
    return await agent2c_column_enricher(state)


async def agent2_columns(state: dict) -> dict:
    """Run Agent 2A → 2B → categorical profiling → 2C in sequence."""
    state = agent2_structural(state)
    if state.get("error") and not state.get("columns"):
        return state
    from knowledge_base.agents.categorical_profiler import categorical_profiler_node

    state = await categorical_profiler_node(state)
    state = await agent2_enricher(state)
    return state


# ---------------------------------------------------------------------------
# Standalone sub-step wrappers (used by ddl_update sub-paths)
# ---------------------------------------------------------------------------

def run_agent2a(tables: List[Dict[str, Any]], company_code: str = "") -> List[Dict[str, Any]]:
    """Column profiler — direct call without state. Returns raw column dicts."""
    result = agent2a_column_profiler({"tables": tables, "company_code": company_code})
    return result.get("columns", [])


def run_agent2b(columns: List[Dict[str, Any]], tables: List[Dict[str, Any]], company_code: str = "") -> List[Dict[str, Any]]:
    """Aggregation + null-handling classifier — direct call without state."""
    result = agent2b_column_classifier({"columns": columns, "tables": tables, "company_code": company_code})
    return result.get("columns", [])


async def run_agent2c(columns: List[Dict[str, Any]], company_code: str = "") -> List[Dict[str, Any]]:
    """LLM semantic enricher — direct call without state."""
    result = await agent2c_column_enricher({"columns": columns, "company_code": company_code})
    return result.get("column_annotations", [])
