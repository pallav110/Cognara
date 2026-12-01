"""Completeness trace helper — log slot coverage, do not block SQL (Phase 2)."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Iterable, Optional

from nlsql.commitment.slots import build_requirement_slots, infer_aggregation_operator

from simple_nlsql.schema_explorer.contracts import (
    EvidenceNotebook,
    RelationshipCandidate,
    SlotCoverageEntry,
    SlotCoverageStatus,
)
from simple_nlsql.schema_explorer.inbound_tokens import inbound_search_tokens

_METRIC_COLUMN_HINTS = frozenset({"total", "amount", "quantity", "qty", "count", "revenue", "sales"})
_MONETARY_COLUMN_HINTS = frozenset(
    {
        "price",
        "amount",
        "total",
        "payment",
        "revenue",
        "sales",
        "value",
        "cost",
        "fee",
        "charge",
        "subtotal",
        "gross",
        "net",
        "balance",
        "proceeds",
        "billing",
        "invoice",
    }
)
_NON_MEASURE_NUMERIC_RE = re.compile(
    r"(?:^|_)(?:zip|postal|latitude|longitude|lat|lng|lenght|length|width|height|"
    r"weight|photos|prefix|suffix|geocode|fips|ordinal|sequence|version|"
    r"priority|status_code|area_code|extension)(?:_|$)",
    re.IGNORECASE,
)
_METRIC_TABLE_STEMS = (
    "order",
    "payment",
    "invoice",
    "sale",
    "transaction",
    "billing",
    "receipt",
    "line",
)
_DATE_TYPE_TOKENS = ("date", "timestamp", "datetime", "time")
_RANKING_WORDS = (
    "top ",
    "most ",
    "best ",
    "highest",
    "lowest",
    "greatest",
    "least ",
)
_METRIC_DISCOVERY_WORDS = (
    "top",
    "most",
    "sold",
    "revenue",
    "sales",
    "money",
    "best",
    "highest",
)
# English profit/margin nouns — trigger unread-metric-table pressure, not invoice grep (S2).
_PROFIT_METRIC_WORDS = (
    "profit",
    "gross",
    "margin",
)
# Question-specific metric phrases — grep these before generic invoice/total (S2).
_SPECIFIC_METRIC_PHRASE_WORDS = frozenset(_PROFIT_METRIC_WORDS) | frozenset(
    {
        "expected",
        "proforma",
        "shipping",
        "handling",
    }
)
# Aggregate English — excluded from subject nouns and from S2 grep-token list.
_AGGREGATE_TRIGGER_WORDS = frozenset(
    {
        "total",
        "sum",
        "average",
        "avg",
        "amount",
        "count",
        "value",
    }
)
_TEMPORAL_WORDS = (
    "monthly",
    "daily",
    "weekly",
    "yearly",
    "per month",
    "per day",
    "per week",
    "last ",
    "this month",
    "this year",
    "trend",
    "over time",
)
_DENORMALIZED_COLUMN_RE = re.compile(r"^(rank|ttm_|cached_|precomputed_)", re.IGNORECASE)


def _table_read(notebook: EvidenceNotebook, table: str) -> bool:
    return table in notebook.observed_catalog


def _column_read(notebook: EvidenceNotebook, table: str, column: str) -> bool:
    observed = notebook.observed_catalog.get(table)
    if observed is None:
        return False
    return any(col.name == column for col in observed.columns)


def _has_validated_join(notebook: EvidenceNotebook) -> bool:
    return any(edge.status == "validated" for edge in notebook.relationships)


def _infer_path_status(notebook: EvidenceNotebook) -> SlotCoverageStatus:
    read_tables = list(notebook.observed_catalog.keys())
    if len(read_tables) <= 1:
        return "n/a"
    if _has_validated_join(notebook):
        return "filled"
    return "uncovered"


def compute_slot_coverage(
    notebook: EvidenceNotebook,
    *,
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[SlotCoverageEntry]:
    """Log slot coverage for traces; never blocks SQL in POC."""
    entries: list[SlotCoverageEntry] = []

    if structured_intent:
        slot_result = build_requirement_slots(structured_intent)
        for slot in slot_result.slots:
            status: SlotCoverageStatus = "needed"
            reason: str | None = None

            if slot.slot_type in {"entity", "display"}:
                norm = slot.normalized or slot.value
                matched = any(
                    norm in table.lower() or table.lower() in norm
                    for table in notebook.observed_catalog
                )
                status = "filled" if matched else "needed"
                if not matched:
                    reason = "entity_table_not_read"

            elif slot.slot_type == "metric":
                status = "filled" if notebook.observed_catalog else "needed"
                if not notebook.observed_catalog:
                    reason = "no_read_tables_for_metric"

            elif slot.slot_type == "time":
                status = "n/a" if "all time" in slot.value.lower() else "needed"
                if status == "needed" and not notebook.observed_catalog:
                    reason = "time_column_not_read"

            elif slot.slot_type == "path":
                status = _infer_path_status(notebook)
                if status == "uncovered":
                    reason = "no_validated_join_path"

            elif slot.slot_type == "filter":
                status = "filled" if notebook.observed_catalog else "needed"

            entries.append(
                SlotCoverageEntry(
                    slot_type=slot.slot_type,
                    value=slot.value,
                    status=status,
                    reason=reason,
                ),
            )
        return entries

    read_count = len(notebook.observed_catalog)
    entries.append(
        SlotCoverageEntry(
            slot_type="entity",
            value="(inferred)",
            status="filled" if read_count >= 1 else "needed",
            reason=None if read_count >= 1 else "no_read_tables",
        ),
    )
    entries.append(
        SlotCoverageEntry(
            slot_type="path",
            value="(inferred)",
            status=_infer_path_status(notebook),
            reason=None if read_count <= 1 or _has_validated_join(notebook) else "no_validated_join_path",
        ),
    )
    return entries


def can_proceed_to_sql(
    notebook: EvidenceNotebook,
    *,
    structured_intent: Optional[dict[str, Any]] = None,
    canonical_path: Optional[list[RelationshipCandidate]] = None,
    question: str = "",
) -> bool:
    """True when evidence is sufficient for SQL generation."""
    ok, _ = evidence_sufficient(
        notebook,
        structured_intent=structured_intent,
        canonical_path=canonical_path or [],
        question=question,
    )
    return ok


def _question_has_ranking(question: str) -> bool:
    lowered = question.lower()
    return any(word in lowered for word in _RANKING_WORDS)


def _question_needs_metric_discovery(question: str) -> bool:
    lowered = question.lower()
    return any(word in lowered for word in _METRIC_DISCOVERY_WORDS)


def _question_needs_metric_table_read(question: str) -> bool:
    """True when explorer should read unread metric-table hits (not only invoice grep)."""
    lowered = question.lower()
    if _question_needs_metric_discovery(question):
        return True
    return any(word in lowered for word in _PROFIT_METRIC_WORDS)


def _normalize_search_pattern(pattern: str) -> str:
    return (pattern or "").strip().lower()


def _question_grep_tokens(question: str) -> frozenset[str]:
    """Measure/search tokens from the question only — no industry synonym injection."""
    from simple_nlsql.schema_explorer.ranking import _plural_variants

    excluded = _STOP_WORDS | _AGGREGATE_TRIGGER_WORDS | _T5_SKIP_WORDS
    tokens: set[str] = set()
    for word in re.findall(r"[a-zA-Z_]{3,}", (question or "").lower()):
        if word in excluded:
            continue
        tokens.add(word)
        tokens.update(_plural_variants(word))
    return frozenset(tokens)


def metric_grep_done(
    search_patterns: Iterable[str] | None,
    *,
    question: str = "",
) -> bool:
    """True when a prior search_schema pattern included a question-derived measure token."""
    tokens = _question_grep_tokens(question)
    if not tokens:
        return True
    for pattern in search_patterns or []:
        normalized = _normalize_search_pattern(pattern)
        if not normalized:
            continue
        for token in tokens:
            if token in normalized:
                return True
    return False


def _read_table_matches_metric_token(table_name: str, *, question: str = "") -> bool:
    from simple_nlsql.schema_explorer.ranking import _plural_variants

    tokens = _question_grep_tokens(question)
    if not tokens:
        return False
    bare = table_name.lower().strip("`")
    parts = bare.split("_")
    last = parts[-1] if parts else bare
    for token in tokens:
        variants = _plural_variants(token)
        if bare in variants or last in variants:
            return True
        if any(part in variants for part in parts):
            return True
    return False


def _metric_vocab_gap_cleared(
    notebook: EvidenceNotebook,
    search_patterns: Iterable[str] | None,
    *,
    question: str = "",
    inbound_hub_read: bool = False,
) -> bool:
    if inbound_hub_read and (
        _question_has_ranking(question) or _inbound_gap_applies(question)
    ):
        return False
    if metric_grep_done(search_patterns, question=question):
        return True
    return any(
        _read_table_matches_metric_token(table_name, question=question)
        for table_name in notebook.observed_catalog
    )


def _is_count_status_only_question(question: str) -> bool:
    lowered = (question or "").lower()
    if "how many" in lowered:
        return True
    if _question_has_ranking(question):
        return False
    if _has_measure_intent(question) and not re.search(
        r"\b(open|closed|stuck|ready)\b",
        lowered,
    ):
        return False
    status_words = ("open", "closed", "stuck", "ready", "list")
    if any(re.search(rf"\b{word}\b", lowered) for word in status_words):
        if not any(
            re.search(rf"\b{word}\b", lowered)
            for word in ("total", "sum", "average", "avg", "how much")
        ):
            return True
    return False


def _inbound_gap_applies(question: str) -> bool:
    if _is_count_status_only_question(question):
        return False
    return _question_has_ranking(question) or _is_aggregate_question(question)


def _choose_inbound_hub(
    notebook: EvidenceNotebook,
    question: str,
    structured_intent: Optional[dict[str, Any]],
) -> str | None:
    from simple_nlsql.schema_explorer.ranking import is_production_header_table

    read_tables = list(notebook.observed_catalog.keys())
    if not read_tables:
        return None

    subject_reads = [
        table_name
        for table_name in read_tables
        if is_production_header_table(table_name)
        and any(
            _table_matches_entity_token(table_name, noun)
            for noun in subject_nouns(question, structured_intent)
        )
    ]
    if subject_reads:
        return min(subject_reads, key=len)

    candidates = [
        table_name
        for table_name in read_tables
        if not _is_satellite_or_budget_table(table_name)
        and notebook.observed_catalog[table_name].primary_key
    ]
    if not candidates:
        return None
    return min(candidates, key=len)


def _inbound_token_in_patterns(
    tokens: list[str],
    search_patterns: Iterable[str] | None,
) -> bool:
    for pattern in search_patterns or []:
        normalized = _normalize_search_pattern(pattern)
        if not normalized:
            continue
        for token in tokens:
            if token in normalized or normalized == token:
                return True
    return False


def _read_child_references_hub_stem(
    notebook: EvidenceNotebook,
    hub_table: str,
) -> bool:
    from simple_nlsql.schema_explorer.merge import stem_matches_table

    for fact in notebook.dangling_keys:
        if fact.table == hub_table:
            continue
        if fact.table not in notebook.observed_catalog:
            continue
        if stem_matches_table(fact.stem, hub_table):
            return True
    return False


def _measure_child_references_hub(
    notebook: EvidenceNotebook,
    hub_table: str,
) -> bool:
    from simple_nlsql.schema_explorer.merge import stem_matches_table

    for table_name, table in notebook.observed_catalog.items():
        if table_name == hub_table:
            continue
        has_measure = any(
            _is_metric_column(col.name, col.data_type) for col in table.columns
        )
        if not has_measure:
            continue
        for fact in notebook.dangling_keys:
            if fact.table != table_name:
                continue
            if stem_matches_table(fact.stem, hub_table):
                return True
    return False


def _inbound_grep_unread_hits(
    merge_state,
    effective_tables: Iterable[str] | None,
    inbound_tokens: list[str],
) -> list[str]:
    if merge_state is None:
        return []
    read_tables = set(merge_state.observed_catalog.keys())
    effective = set(effective_tables or [])
    hits: list[str] = []
    for observation in merge_state.observations:
        if observation.kind != "search" or not observation.table:
            continue
        if observation.table in read_tables:
            continue
        if effective and observation.table not in effective:
            continue
        hits.append(observation.table)
    return list(dict.fromkeys(hits))


def _unread_production_headers(unread_tables: list[str]) -> list[str]:
    from simple_nlsql.schema_explorer.ranking import is_production_header_table

    return [table_name for table_name in unread_tables if is_production_header_table(table_name)]


def _inbound_gap_cleared(
    notebook: EvidenceNotebook,
    hub_table: str,
    *,
    question: str,
    structured_intent: Optional[dict[str, Any]],
    search_patterns: Iterable[str] | None,
    merge_state=None,
    effective_tables: Iterable[str] | None,
) -> bool:
    if is_named_grain_table(hub_table, question, structured_intent) and not _question_has_ranking(
        question,
    ):
        return True

    if not _question_has_ranking(question) and _has_metric_column(notebook):
        return True

    if _read_child_references_hub_stem(notebook, hub_table):
        return True

    hub = notebook.observed_catalog.get(hub_table)
    if hub is None:
        return False
    inbound_tokens = inbound_search_tokens(hub_table, hub.primary_key)
    if not _inbound_token_in_patterns(inbound_tokens, search_patterns):
        return False

    if _measure_child_references_hub(notebook, hub_table):
        return True

    unread_hits = _inbound_grep_unread_hits(merge_state, effective_tables, inbound_tokens)
    unread_headers = _unread_production_headers(unread_hits)
    return not unread_headers


def hub_inbound_gap(
    notebook: EvidenceNotebook,
    *,
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
    search_patterns: Iterable[str] | None = None,
    merge_state=None,
    effective_tables: Iterable[str] | None = None,
) -> str | None:
    """Remaining-slot law: after a hub read, grep inbound PK stem before header total."""
    if not _inbound_gap_applies(question) or not notebook.observed_catalog:
        return None

    hub_table = _choose_inbound_hub(notebook, question, structured_intent)
    if hub_table is None:
        return None

    if _inbound_gap_cleared(
        notebook,
        hub_table,
        question=question,
        structured_intent=structured_intent,
        search_patterns=search_patterns,
        merge_state=merge_state,
        effective_tables=effective_tables,
    ):
        return None

    hub = notebook.observed_catalog[hub_table]
    inbound_tokens = inbound_search_tokens(hub_table, hub.primary_key)
    best_token = inbound_tokens[0] if inbound_tokens else ""
    pk_str = ", ".join(hub.primary_key) or "(none)"

    if _inbound_token_in_patterns(inbound_tokens, search_patterns):
        unread_hits = _inbound_grep_unread_hits(merge_state, effective_tables, inbound_tokens)
        unread_headers = sorted(_unread_production_headers(unread_hits), key=len)
        if unread_headers:
            preview = ", ".join(unread_headers[:3])
            return (
                f"Hub `{hub_table}` is read (PK `{pk_str}`). Ranking/sum measure often lives on "
                f"tables that reference this hub, not on this header total. "
                f"read one of `{preview}` — do not stop on the hub total."
            )

    return (
        f"Hub `{hub_table}` is read (PK `{pk_str}`). Ranking/sum measure often lives on "
        f"tables that reference this hub, not on this header total. "
        f"`search_schema` `{best_token}` then `read_schema` a hit that carries a measure."
    )


def _metric_vocab_gap_line(question: str) -> str | None:
    tokens = sorted(_question_grep_tokens(question))
    if not tokens:
        return None
    preview = ", ".join(tokens[:6])
    suffix = f" (+{len(tokens) - 6} more)" if len(tokens) > 6 else ""
    return (
        "Question measure words not searched yet. search_schema one of: "
        f"{preview}{suffix} (from your question, not generic industry terms). "
        "Do not stop on the first header total."
    )


def _pending_specific_metric_phrase_words(
    question: str,
    notebook: EvidenceNotebook,
    search_patterns: Iterable[str] | None,
) -> list[str]:
    pending: list[str] = []
    for word in re.findall(r"[a-zA-Z_]{3,}", (question or "").lower()):
        if word not in _SPECIFIC_METRIC_PHRASE_WORDS:
            continue
        if _word_in_read_catalog(word, notebook):
            continue
        if _word_grepped(word, search_patterns):
            continue
        pending.append(word)
    return list(dict.fromkeys(pending))


def _specific_metric_phrase_gap_line(pending: list[str]) -> str | None:
    if not pending:
        return None
    preview = ", ".join(pending[:4])
    return (
        f"Question metric phrase not yet found in read columns or COMMENT: {preview}. "
        "search_schema those words against column names and COMMENT text "
        "(including abbreviated labels), then read_schema any plausible hit."
    )


def _subject_entity_read(
    notebook: EvidenceNotebook,
    question: str,
    structured_intent: Optional[dict[str, Any]],
) -> bool:
    return bool(
        _index_tables_matching_subject(
            list(notebook.observed_catalog.keys()),
            question,
            structured_intent,
        )
    )


def _word_in_read_catalog(word: str, notebook: EvidenceNotebook) -> bool:
    needle = word.lower()
    for table_name, table in notebook.observed_catalog.items():
        if needle in table_name.lower():
            return True
        ddl = table.create_ddl.lower()
        if needle in ddl:
            return True
        for col in table.columns:
            if needle in col.name.lower():
                return True
            if col.comment and needle in col.comment.lower():
                return True
    return False


# Generic English / function words — must not block stop via T5 (§7.1).
_T5_SKIP_WORDS = frozenset(
    {
        "have",
        "has",
        "had",
        "all",
        "per",
        "any",
        "each",
        "than",
        "into",
        "over",
        "ready",
        "stuck",
        "actual",
        "expected",
        "average",
    }
)


def _word_grepped(word: str, search_patterns: Iterable[str] | None) -> bool:
    needle = word.lower()
    for pattern in search_patterns or []:
        normalized = _normalize_search_pattern(pattern)
        if not normalized:
            continue
        if needle in normalized or normalized in needle:
            return True
    return False


def _pending_column_comment_words(
    question: str,
    notebook: EvidenceNotebook,
    search_patterns: Iterable[str] | None,
) -> list[str]:
    excluded = (
        _STOP_WORDS
        | frozenset(_METRIC_DISCOVERY_WORDS)
        | _AGGREGATE_TRIGGER_WORDS
        | _T5_SKIP_WORDS
        | _SPECIFIC_METRIC_PHRASE_WORDS
    )
    pending: list[str] = []
    for word in re.findall(r"[a-zA-Z_]{3,}", (question or "").lower()):
        if word in excluded:
            continue
        if _word_in_read_catalog(word, notebook):
            continue
        if _word_grepped(word, search_patterns):
            continue
        pending.append(word)
    return list(dict.fromkeys(pending))


def _column_comment_grep_gap_line(pending: list[str]) -> str | None:
    if not pending:
        return None
    preview = ", ".join(pending[:4])
    return (
        f"Question words not yet found in searches or read CREATE/comments: {preview}. "
        "search_schema those words against column names and COMMENT text on tables you already read "
        "(including abbreviated labels that appear in comments)."
    )


def _metric_required(question: str, structured_intent: Optional[dict[str, Any]]) -> bool:
    if structured_intent:
        for slot in structured_intent.get("slots") or []:
            if isinstance(slot, dict) and slot.get("slot_type") == "metric":
                return True
        if str(structured_intent.get("metric") or "").strip():
            return True
    if _question_needs_metric_discovery(question) or _is_aggregate_question(question):
        return True
    return _question_has_ranking(question)


def _aggregation_needs_summable_measure(
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> bool:
    """True when evidence must include a summable numeric measure column (SUM/AVG).

    Uses normalized metric slots (Metabase-style), not English wordlists in the question.
    COUNT-style metrics need no measure column — only an entity table.
    """
    operator = infer_aggregation_operator(structured_intent)
    if operator == "count":
        return False
    if operator == "sum":
        return True
    if _is_count_status_only_question(question):
        return False
    if _question_has_ranking(question) or _question_needs_metric_discovery(question):
        return True
    return False


def _is_key_column(name: str) -> bool:
    lowered = (name or "").lower()
    if lowered in {"id", "pk"}:
        return True
    return lowered.endswith(("_id", "-id", "_key", "_fk"))


def _is_summable_measure_column(name: str, data_type: str) -> bool:
    """Metabase-style summable: numeric column that is not a PK/FK/id or location code."""
    from simple_nlsql.schema_explorer.measure_intent import is_score_measure_column

    if _is_key_column(name):
        return False
    if is_score_measure_column(name):
        return True
    lowered = (name or "").lower()
    if _NON_MEASURE_NUMERIC_RE.search(lowered):
        return False
    lowered_type = (data_type or "").lower()
    if any(token in lowered_type for token in ("date", "time", "timestamp", "datetime")):
        return False
    if any(token in lowered_type for token in ("decimal", "numeric", "float", "double", "real", "money")):
        return True
    if any(token in lowered_type for token in ("int", "bigint", "mediumint", "smallint", "integer")):
        if not lowered.endswith(("_no", "_num", "_code")):
            return True
    if lowered in _MONETARY_COLUMN_HINTS:
        return True
    return any(hint in lowered for hint in _MONETARY_COLUMN_HINTS)


def _is_monetary_metric_column(name: str, data_type: str) -> bool:
    """Money-like measure: decimal/float types or column names with monetary semantics."""
    lowered = (name or "").lower()
    if _NON_MEASURE_NUMERIC_RE.search(lowered):
        return False
    for suffix in ("_fk", "_id", "_key"):
        if lowered.endswith(suffix):
            return False
    lowered_type = (data_type or "").lower()
    if any(token in lowered_type for token in ("decimal", "numeric", "float", "double", "real", "money")):
        return True
    if lowered in _MONETARY_COLUMN_HINTS:
        return True
    return any(hint in lowered for hint in _MONETARY_COLUMN_HINTS)


def metric_table_index_score(table_name: str) -> int:
    """Score unread catalog tables that likely hold transactional measures."""
    from simple_nlsql.schema_explorer.table_names import bare_name

    bare = bare_name(table_name)
    if not bare:
        return 0
    parts = bare.split("_")
    best = 0
    for stem in _METRIC_TABLE_STEMS:
        if stem in parts or bare.startswith(stem) or stem in bare:
            if stem in {"order", "payment", "invoice", "sale"}:
                best = max(best, 3)
            else:
                best = max(best, 2)
    return best


def _time_required(question: str, structured_intent: Optional[dict[str, Any]]) -> bool:
    if structured_intent:
        for slot in structured_intent.get("slots") or []:
            if isinstance(slot, dict) and slot.get("slot_type") == "time":
                value = str(slot.get("value") or "").lower()
                if value and "all time" not in value:
                    return True
    lowered = question.lower()
    return any(word in lowered for word in _TEMPORAL_WORDS)


def _is_metric_column(name: str, data_type: str) -> bool:
    lowered = name.lower()
    for suffix in ("_fk", "_id", "_key"):
        if lowered.endswith(suffix):
            return False
    lowered_type = (data_type or "").lower()
    if any(token in lowered_type for token in ("decimal", "numeric", "float", "double", "real")):
        return True
    if any(token in lowered_type for token in ("int", "bigint", "mediumint", "smallint", "integer")):
        if not lowered.endswith(("_no", "_num", "_code")):
            return True
    if lowered in _METRIC_COLUMN_HINTS:
        return True
    return any(hint in lowered for hint in _METRIC_COLUMN_HINTS)


def _is_date_column(name: str, data_type: str) -> bool:
    lowered_name = name.lower()
    lowered_type = data_type.lower()
    if any(token in lowered_type for token in _DATE_TYPE_TOKENS):
        return True
    return any(token in lowered_name for token in ("date", "time", "month", "year"))


def _has_metric_column(notebook: EvidenceNotebook) -> bool:
    for table in notebook.observed_catalog.values():
        for col in table.columns:
            if _is_metric_column(col.name, col.data_type):
                return True
    return False


def _has_summable_measure_column(notebook: EvidenceNotebook) -> bool:
    for table in notebook.observed_catalog.values():
        for col in table.columns:
            if _is_summable_measure_column(col.name, col.data_type):
                return True
    return False


def _has_monetary_metric_column(notebook: EvidenceNotebook) -> bool:
    return _has_summable_measure_column(notebook)


def _has_date_column(notebook: EvidenceNotebook) -> bool:
    for table in notebook.observed_catalog.values():
        for col in table.columns:
            if _is_date_column(col.name, col.data_type):
                return True
    return False


def _denormalized_shortcut_only(
    notebook: EvidenceNotebook,
    question: str,
    *,
    unread_candidates: list | None = None,
) -> bool:
    if not _question_has_ranking(question):
        return False

    lowered_question = question.lower()
    denorm_columns: list[str] = []
    other_metric_columns: list[str] = []
    for table in notebook.observed_catalog.values():
        for col in table.columns:
            if _DENORMALIZED_COLUMN_RE.match(col.name):
                denorm_columns.append(col.name)
            elif _is_metric_column(col.name, col.data_type):
                other_metric_columns.append(col.name)

    if not denorm_columns:
        return False

    for col in denorm_columns:
        normalized = col.lower()
        if normalized in lowered_question or normalized.replace("_", " ") in lowered_question:
            return False

    if unread_candidates and _question_needs_metric_discovery(question):
        return True

    return not other_metric_columns


def _path_required(
    notebook: EvidenceNotebook,
    structured_intent: Optional[dict[str, Any]],
) -> bool:
    read_tables = list(notebook.observed_catalog.keys())
    if len(read_tables) <= 1:
        return False

    if structured_intent:
        entity_slots = [
            slot
            for slot in structured_intent.get("slots") or []
            if isinstance(slot, dict) and slot.get("slot_type") in {"entity", "display"}
        ]
        if len(entity_slots) > 1:
            return True
        for slot in structured_intent.get("slots") or []:
            if isinstance(slot, dict) and slot.get("slot_type") == "path":
                return True

    return len(read_tables) > 1


_LINE_LEVEL_WORDS = frozenset({"sold", "qty", "quantity", "units", "line", "lines"})
_BUDGET_QUESTION_WORDS = frozenset(
    {"budget", "budgeted", "plan", "planned", "forecast", "forecasted", "quota", "target"},
)


def _is_line_level_question(question: str) -> bool:
    lowered = (question or "").lower()
    return any(
        re.search(rf"\b{re.escape(word)}\b", lowered) for word in _LINE_LEVEL_WORDS
    )


def _is_budget_plan_question(question: str) -> bool:
    lowered = (question or "").lower()
    return any(
        re.search(rf"\b{re.escape(word)}\b", lowered) for word in _BUDGET_QUESTION_WORDS
    )


def _is_satellite_or_budget_table(table_name: str) -> bool:
    from simple_nlsql.schema_explorer.ranking import is_budget_named_table, is_satellite_table

    return is_satellite_table(table_name) or is_budget_named_table(table_name)


def _all_read_tables_satellite_or_budget(notebook: EvidenceNotebook) -> bool:
    read_tables = list(notebook.observed_catalog.keys())
    if not read_tables:
        return False
    return all(_is_satellite_or_budget_table(table_name) for table_name in read_tables)


def _has_production_header_read(notebook: EvidenceNotebook) -> bool:
    from simple_nlsql.schema_explorer.ranking import is_production_header_table

    return any(
        is_production_header_table(table_name)
        for table_name in notebook.observed_catalog.keys()
    )


def competing_header_gap(
    notebook: EvidenceNotebook,
    unread: list,
    *,
    question: str,
    effective_tables: Iterable[str] | None = None,
    structured_intent: Optional[dict[str, Any]] = None,
) -> str | None:
    """Nudge to read a production header when only satellite/budget tables are read."""
    if not _is_company_wide_total_question(
        question,
        effective_tables=effective_tables,
        structured_intent=structured_intent,
    ):
        return None
    if _is_budget_plan_question(question):
        return None
    if not notebook.observed_catalog:
        return None
    if _has_production_header_read(notebook):
        return None
    if not _all_read_tables_satellite_or_budget(notebook):
        return None

    from simple_nlsql.schema_explorer.ranking import is_production_header_table

    read_tables = list(notebook.observed_catalog.keys())
    min_read_len = min(len(table_name) for table_name in read_tables)
    search_hit_headers: list[str] = []
    for item in unread:
        if item.reason != "search_hit":
            continue
        if not is_production_header_table(item.table):
            continue
        if len(item.table) < min_read_len:
            search_hit_headers.append(item.table)

    if not search_hit_headers:
        for item in unread:
            if item.reason != "search_hit":
                continue
            if is_production_header_table(item.table):
                search_hit_headers.append(item.table)

    if not search_hit_headers:
        return None

    preview = sorted(search_hit_headers, key=len)[0]
    return (
        "Only a satellite/budget table is read for a company-wide total. "
        f"read_schema one production header from unread hits ({preview}) "
        "before treating this as the measure."
    )


def _has_measure_intent(question: str) -> bool:
    lowered = (question or "").lower()
    if _question_needs_metric_discovery(question) or _question_needs_metric_table_read(question):
        return True
    return any(
        re.search(rf"\b{re.escape(hint)}\b", lowered) for hint in _METRIC_COLUMN_HINTS
    )


def _is_aggregate_question(question: str) -> bool:
    """Plain-English aggregate intent (total/sum/how many) without industry stems."""
    if _question_needs_metric_discovery(question) or _question_needs_metric_table_read(question):
        return True
    lowered = (question or "").lower()
    if "how much" in lowered or "how many" in lowered:
        return True
    return any(
        re.search(rf"\b{re.escape(word)}\b", lowered)
        for word in ("total", "sum", "average", "avg")
    )


def question_table_tokens(
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> frozenset[str]:
    """Question words used to test whether a table was named as the grain."""
    from simple_nlsql.schema_explorer.ranking import _plural_variants

    tokens: set[str] = set(_question_grep_tokens(question))
    for noun in subject_nouns(question, structured_intent):
        tokens.add(noun)
    expanded: set[str] = set()
    for token in tokens:
        expanded.add(token)
        expanded.update(_plural_variants(token))
    return frozenset(expanded)


def is_named_grain_table(
    table_name: str,
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> bool:
    """True when any question token matches the table name (user named this grain)."""
    return any(
        _table_matches_entity_token(table_name, token)
        for token in question_table_tokens(question, structured_intent)
    )


def should_suggest_parent_follow(
    question: str,
    read_table: str,
    *,
    effective_tables: Iterable[str] | None = None,
    notebook: EvidenceNotebook | None = None,
    structured_intent: Optional[dict[str, Any]] = None,
) -> bool:
    """True when a company-wide total question read an unnamed child with a dangling parent."""
    if not _is_aggregate_question(question):
        return False
    if not _is_company_wide_total_question(
        question,
        effective_tables=effective_tables,
        structured_intent=structured_intent,
    ):
        return False
    if _is_line_level_question(question):
        return False
    if is_named_grain_table(read_table, question, structured_intent):
        return False

    if effective_tables:
        subject_matches = _index_tables_matching_subject(
            effective_tables,
            question,
            structured_intent,
        )
        if subject_matches and not any(
            _table_matches_entity_token(read_table, table_name)
            or _table_matches_entity_token(table_name, read_table)
            for table_name in subject_matches
        ):
            read_tables = set((notebook.observed_catalog.keys() if notebook else []))
            if not any(match in read_tables for match in subject_matches):
                return False

    return True


def _is_company_wide_total_question(
    question: str,
    *,
    effective_tables: Iterable[str] | None = None,
    structured_intent: Optional[dict[str, Any]] = None,
) -> bool:
    """Company-wide SUM/AVG-style total: measure words, no entity subject, not billed/line."""
    if not question or not _has_measure_intent(question):
        return False
    if _question_has_ranking(question):
        return False
    if _is_line_level_question(question):
        return False
    if effective_tables and _index_tables_matching_subject(
        effective_tables,
        question,
        structured_intent,
    ):
        return False
    return True


def _collect_dangling_parent_candidates(
    notebook: EvidenceNotebook,
    read_tables: set[str],
    effective_tables: Iterable[str],
) -> tuple[dict[str, int], dict[str, list[str]]]:
    from simple_nlsql.schema_explorer.merge import stem_matches_table

    stem_counts: dict[str, int] = defaultdict(int)
    stem_candidates: dict[str, list[str]] = defaultdict(list)
    validated_columns = {
        (edge.left_table, edge.left_column)
        for edge in notebook.relationships
        if edge.status == "validated"
    }

    for fact in notebook.dangling_keys:
        if fact.table not in read_tables:
            continue
        if (fact.table, fact.column) in validated_columns:
            continue
        if any(stem_matches_table(fact.stem, table_name) for table_name in read_tables):
            continue
        stem_counts[fact.stem] += 1
        for table_name in effective_tables:
            if table_name in read_tables:
                continue
            if stem_matches_table(fact.stem, table_name):
                if table_name not in stem_candidates[fact.stem]:
                    stem_candidates[fact.stem].append(table_name)

    return stem_counts, stem_candidates


def bridge_stem_nudge(
    notebook: EvidenceNotebook,
    *,
    effective_tables: Iterable[str],
    block_reason: str | None = None,
    question: str = "",
    structured_intent: Optional[dict[str, Any]] = None,
) -> str | None:
    """Suggest unread parent tables for unresolved dangling-key stems."""
    read_tables = set(notebook.observed_catalog.keys())
    if not read_tables:
        return None

    stem_counts, stem_candidates = _collect_dangling_parent_candidates(
        notebook,
        read_tables,
        effective_tables,
    )
    if not stem_counts:
        return None

    best_stem = max(stem_counts, key=lambda stem: stem_counts[stem])
    candidates = sorted(stem_candidates.get(best_stem, []))

    if len(read_tables) == 1:
        only_table = next(iter(read_tables))
        if should_suggest_parent_follow(
            question,
            only_table,
            effective_tables=effective_tables,
            notebook=notebook,
            structured_intent=structured_intent,
        ):
            if not candidates:
                return None
            preview = ", ".join(candidates[:2])
            return (
                f"Read table(s) {preview} — dangling {best_stem}_fk on the table you already read "
                "likely points at a parent grain."
            )

    if block_reason != "path slot uncovered" or len(read_tables) <= 1:
        return None

    if not candidates:
        return (
            f"Dangling stem {best_stem!r} appears on {stem_counts[best_stem]} read column(s) "
            "but no matching parent table is read — search for and read an unread table "
            f"whose name matches stem {best_stem!r}."
        )

    preview = ", ".join(candidates[:3])
    return (
        f"Dangling stem {best_stem!r} on read tables is not joined yet — "
        f"read an unread parent candidate: {preview}."
    )


def evidence_sufficient(
    notebook: EvidenceNotebook,
    *,
    structured_intent: dict | None,
    canonical_path: list[RelationshipCandidate],
    question: str = "",
    unread_candidates: list | None = None,
    effective_tables: Iterable[str] | None = None,
) -> tuple[bool, str | None]:
    """Return (ok, block_reason). Schema-agnostic."""
    if not notebook.observed_catalog:
        return False, "no_read_tables"

    if _denormalized_shortcut_only(
        notebook,
        question,
        unread_candidates=unread_candidates,
    ):
        return False, "denormalized rank shortcut unavailable"

    if _metric_required(question, structured_intent):
        if _aggregation_needs_summable_measure(question, structured_intent):
            if not _has_summable_measure_column(notebook):
                return False, "summable measure column not read"
        elif infer_aggregation_operator(structured_intent) != "count" and not _has_metric_column(
            notebook,
        ):
            return False, "metric column not read"

    if _time_required(question, structured_intent) and not _has_date_column(notebook):
        return False, "time column not read"

    if effective_tables and unread_subject_tables(
        notebook,
        effective_tables,
        question=question,
        structured_intent=structured_intent,
    ):
        return False, "entity_table_not_read"

    return True, None


def format_gap_nudge(
    notebook: EvidenceNotebook,
    *,
    question: str,
    structured_intent: dict | None = None,
    fingerprints: Iterable[str] | None = None,
    effective_tables: Iterable[str] | None = None,
    merge_state=None,
    search_terms: list[str] | None = None,
    search_patterns: Iterable[str] | None = None,
) -> list[str]:
    """Return visible gap lines for TRACE/DISCOVER system prompt injection."""
    gaps: list[str] = []
    effective_list = list(effective_tables or [])

    if not notebook.observed_catalog:
        if effective_list:
            subject_matches = _index_tables_matching_subject(effective_list, question, structured_intent)
            if subject_matches:
                preview = ", ".join(subject_matches[:3])
                gaps.append(
                    "No tables read yet — read_schema an index name matching the question subject "
                    f"({preview}) before grepping words from your question."
                )
                return gaps
        gaps.append("No tables read yet — search the index and read an entity-like table.")
        return gaps

    subject_unread = unread_subject_tables(
        notebook,
        effective_list,
        question=question,
        structured_intent=structured_intent,
    )
    if subject_unread:
        preview = ", ".join(subject_unread[:3])
        gaps.append(
            f"Question subject matches unread index table(s): {preview}. "
            "read_schema the entity-like name before treating a metric or satellite read as done."
        )

    specific_metric_pending = _pending_specific_metric_phrase_words(
        question,
        notebook,
        search_patterns,
    )
    specific_metric_gap = _specific_metric_phrase_gap_line(specific_metric_pending)
    if specific_metric_gap:
        gaps.append(specific_metric_gap)

    inbound_hub = _choose_inbound_hub(notebook, question, structured_intent)
    inbound_gap = hub_inbound_gap(
        notebook,
        question=question,
        structured_intent=structured_intent,
        search_patterns=search_patterns,
        merge_state=merge_state,
        effective_tables=effective_list or None,
    )
    if inbound_gap:
        gaps.append(inbound_gap)

    skip_metric_vocab_gap = bool(specific_metric_gap) and _subject_entity_read(
        notebook,
        question,
        structured_intent,
    )
    skip_metric_vocab_for_inbound = bool(
        inbound_hub
        and _inbound_gap_applies(question)
        and inbound_gap
    )
    if (
        _question_needs_metric_discovery(question)
        and not skip_metric_vocab_gap
        and not skip_metric_vocab_for_inbound
        and not _metric_vocab_gap_cleared(
            notebook,
            search_patterns,
            question=question,
            inbound_hub_read=skip_metric_vocab_for_inbound,
        )
    ):
        metric_gap = _metric_vocab_gap_line(question)
        if metric_gap:
            gaps.append(metric_gap)

    column_comment_gap = _column_comment_grep_gap_line(
        _pending_column_comment_words(question, notebook, search_patterns),
    )
    if column_comment_gap:
        gaps.append(column_comment_gap)

    unread: list = []
    if merge_state is not None and effective_tables is not None:
        from simple_nlsql.schema_explorer.unread_candidates import list_unread_candidates

        unread = list_unread_candidates(
            merge_state=merge_state,
            effective_tables=effective_tables,
            question=question,
            search_terms=list(search_terms or []),
        )
        if unread and _question_needs_metric_table_read(question):
            gaps.append(
                "Unread tables still match the entity or metric tokens — read one or explicitly "
                "stop with an assumption. Do not treat a denormalized rank/ttm/cached column "
                "as the metric while these remain."
            )

    _, block_reason = evidence_sufficient(
        notebook,
        structured_intent=structured_intent,
        canonical_path=[],
        question=question,
        unread_candidates=unread or None,
        effective_tables=effective_list or None,
    )
    if block_reason == "metric column not read":
        gaps.append("Ranking/aggregate question but no metric column read on any table.")
    elif block_reason == "time column not read":
        gaps.append("Time window implied but no date/timestamp column read.")
    elif block_reason == "denormalized rank shortcut unavailable":
        gaps.append(
            "Only denormalized rank/cached columns seen — read a fact table with "
            "qty/quantity/total/amount or state an explicit assumption."
        )

    if _question_has_ranking(question) and notebook.observed_catalog:
        qty_tables: list[str] = []
        count_only_tables: list[str] = []
        for table_name, table in notebook.observed_catalog.items():
            has_qty = any(
                col.name.lower() in {"quantity", "qty", "total", "amount"}
                or col.name.lower() in _METRIC_COLUMN_HINTS
                for col in table.columns
                if col.name.lower() not in {"on_hand_count", "rank"}
                and not _DENORMALIZED_COLUMN_RE.match(col.name)
            )
            has_count_only = any(
                "count" in col.name.lower() and col.name.lower() not in {"quantity", "qty"}
                for col in table.columns
            )
            if has_qty:
                qty_tables.append(table_name)
            elif has_count_only:
                count_only_tables.append(table_name)
        if count_only_tables and not qty_tables:
            gaps.append(
                "Ranking question but only stock/cache count columns read — prefer "
                "qty/quantity/total on operational tables if search hit them."
            )

    if effective_tables:
        bridge = bridge_stem_nudge(
            notebook,
            effective_tables=effective_tables,
            block_reason="path slot uncovered",
            question=question,
            structured_intent=structured_intent,
        )
        if bridge:
            gaps.append(bridge)
        elif unread:
            header_gap = competing_header_gap(
                notebook,
                unread,
                question=question,
                effective_tables=effective_list,
                structured_intent=structured_intent,
            )
            if header_gap:
                gaps.append(header_gap)

    read_count = len(notebook.observed_catalog)
    has_join_candidate = any(
        edge.status in {"validated", "untrusted"} for edge in notebook.relationships
    )
    if read_count > 1 and not has_join_candidate:
        gaps.append(
            "Multiple tables read but no validated join — read parent tables "
            "for dangling keys or contrastively reject competing hubs in reasoning."
        )

    if not gaps and block_reason:
        gaps.append(f"Evidence gap: {block_reason}")

    return gaps


_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "top",
        "most",
        "best",
        "how",
        "many",
        "what",
        "show",
        "with",
        "from",
        "that",
        "this",
        "are",
        "was",
        "were",
        "open",
        "give",
    }
)

_SUBJECT_NOUN_EXCLUDED = _STOP_WORDS | frozenset(_METRIC_DISCOVERY_WORDS) | _AGGREGATE_TRIGGER_WORDS


def subject_nouns(
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Question entity nouns for subject-table matching (excludes metric vocabulary)."""
    nouns: list[str] = []
    if structured_intent:
        for slot in structured_intent.get("slots") or []:
            if not isinstance(slot, dict):
                continue
            if slot.get("slot_type") not in {"entity", "display"}:
                continue
            value = str(slot.get("normalized") or slot.get("value") or "").strip().lower()
            if len(value) >= 3 and value not in _SUBJECT_NOUN_EXCLUDED:
                nouns.append(value)

    for word in re.findall(r"[a-zA-Z_]{3,}", (question or "").lower()):
        if word not in _SUBJECT_NOUN_EXCLUDED:
            nouns.append(word)

    return list(dict.fromkeys(nouns))


def _index_tables_matching_subject(
    effective_tables: Iterable[str],
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[str]:
    nouns = subject_nouns(question, structured_intent)
    if not nouns:
        return []
    matches: list[str] = []
    for table_name in effective_tables:
        if any(_table_matches_entity_token(table_name, noun) for noun in nouns):
            matches.append(table_name)
    return matches


def unread_subject_tables(
    notebook: EvidenceNotebook,
    effective_tables: Iterable[str],
    *,
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Unread index tables matching question subject nouns (T1.1 stop gate)."""
    nouns = subject_nouns(question, structured_intent)
    if not nouns:
        return []

    read_tables = set(notebook.observed_catalog.keys())
    if any(
        _table_matches_entity_token(table_name, noun)
        for table_name in read_tables
        for noun in nouns
    ):
        return []

    unread_matches: list[str] = []
    for table_name in effective_tables:
        if table_name in read_tables:
            continue
        if any(_table_matches_entity_token(table_name, noun) for noun in nouns):
            unread_matches.append(table_name)
    return unread_matches


def _entity_tokens(question: str, structured_intent: Optional[dict[str, Any]]) -> list[str]:
    tokens: list[str] = []
    if structured_intent:
        for slot in structured_intent.get("slots") or []:
            if not isinstance(slot, dict):
                continue
            if slot.get("slot_type") not in {"entity", "display", "metric", "dimension"}:
                continue
            value = str(slot.get("normalized") or slot.get("value") or "").strip().lower()
            if len(value) >= 2:
                tokens.append(value)

    for word in re.findall(r"[a-zA-Z_]{3,}", question.lower()):
        if word not in _STOP_WORDS:
            tokens.append(word)

    return list(dict.fromkeys(tokens))


def _table_matches_entity_token(table_name: str, token: str) -> bool:
    table_lower = table_name.lower()
    token = token.lower().strip("_")
    if not token:
        return False
    if token in table_lower or table_lower in token:
        return True
    if table_lower.endswith(f"{token}s") or table_lower.endswith(f"_{token}s"):
        return True
    table_tokens = table_lower.split("_")
    return token in table_tokens or f"{token}s" in table_tokens


def anchor_evidence_ready(
    notebook: EvidenceNotebook,
    *,
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
    model_call_count: int = 0,
    discover_force_trace_after: int = 8,
) -> bool:
    """True when DISCOVER has anchored on relevant tables (or force valve hit)."""
    if model_call_count >= discover_force_trace_after:
        return True

    read_tables = list(notebook.observed_catalog.keys())
    if len(read_tables) >= 2:
        return True
    if not read_tables:
        return False

    entity_tokens = _entity_tokens(question, structured_intent)
    if not entity_tokens:
        return True

    for table_name in read_tables:
        if any(_table_matches_entity_token(table_name, token) for token in entity_tokens):
            return True
    return False


def should_enter_trace_phase(
    *,
    phase: str,
    first_read_done: bool,
    bootstrap_done: bool,
    model_call_count: int,
    discover_force_trace_after: int,
    notebook: EvidenceNotebook,
    question: str,
    structured_intent: Optional[dict[str, Any]] = None,
) -> bool:
    """Gate DISCOVER → TRACE on bootstrap completion and anchor evidence."""
    if phase != "DISCOVER":
        return False
    if not first_read_done:
        return False
    if not (bootstrap_done or model_call_count >= discover_force_trace_after):
        return False
    return anchor_evidence_ready(
        notebook,
        question=question,
        structured_intent=structured_intent,
        model_call_count=model_call_count,
        discover_force_trace_after=discover_force_trace_after,
    )
