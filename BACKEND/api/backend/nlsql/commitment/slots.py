"""Deterministic requirement-slot builder.

Used by grounding with already-extracted intent / hints / glossary /
mandatory-filter objects — no LLM, no live DB.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from nlsql.commitment.lexicon import MEASURE_TOKENS
from nlsql.commitment.types import RequirementSlot, SlotHardness, SlotSource, SlotType

# Copied from grounding_node.py — do not import the node.
# Bare column at the start of "col = value" / "col IS NULL" / IN / BETWEEN / comparisons.
_FILTER_COL_RE = re.compile(
    r'^([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|is\b|between\b|in\b|>|<|!=)',
    re.I,
)

# Same generic tokens grounding drops from key_entities. They are not concepts.
_STOP_ENTITIES: frozenset[str] = frozenset({
    "database", "data", "records", "information", "count",
    "total", "number", "list", "result", "value", "entry",
    "entries", "item", "items", "row", "rows", "table", "tables",
    "metric", "metrics", "report", "reports", "summary",
})
# Multi-token key_entities that name a column/field of another entity.
_ATTRIBUTE_ENTITY_TOKENS: frozenset[str] = frozenset({
    "date", "dates", "datetime", "time", "timestamp",
    "day", "days", "week", "weeks", "month", "months",
    "year", "years", "hour", "hours",
})

_COUNT_STAR_RE = re.compile(r'^count\s*\(\s*\*\s*\)$', re.I)
_METRIC_SPLIT_RE = re.compile(
    r"(?:\s+(?:and|vs\.?|versus|&|but)\s+|,\s*)",
    re.I,
)
_FILTER_RHS_SPLIT_RE = re.compile(
    r"\s*(?:=|!=|<>|>=|<=|>|<|in\b|is\b|between\b)\s*",
    re.I,
)
_COUNT_METRIC_CUES: frozenset[str] = frozenset({
    "total", "count", "number", "many",
})
# Aggregation words. When one of these precedes a noun, the noun qualifies
# the measure ("average review score") instead of naming its subject
# ("total order spending").
_AGGREGATION_WORDS: frozenset[str] = frozenset({
    "average", "avg", "mean", "median", "min", "max", "total", "sum",
    "highest", "lowest", "distinct",
})
# Words that extend a measure name and belong to the requirement: "units
# sold" is one requirement, not "units".
_MEASURE_QUALIFIER_WORDS: frozenset[str] = frozenset({
    "sold", "rate", "ratio", "share", "percentage", "percent", "count",
    "amount", "value", "price", "cost", "duration", "time", "score",
    "rating", "volume", "quantity", "qty", "units",
})
# Words that start a *derivation* of the measure rather than qualifying it.
# "spending based on order totals" names the measure "spending"; the rest
# describes how to compute it.
_MEASURE_DERIVATION_MARKERS: frozenset[str] = frozenset({
    "based", "derived", "from", "using", "computed", "calculated",
    "including", "where", "per",
})
# Words that describe *how* a measure is aggregated rather than naming a
# subject. "average review score" keeps "average" and "review" because they
# change which column satisfies the requirement; "total order spending"
# drops "order" because "order" is the subject and "spending" is the measure.
_MEASURE_QUALIFIER_STOP: frozenset[str] = frozenset({
    "average", "avg", "mean", "median", "min", "max", "sum", "total",
    "sold", "revenue", "value", "values",
})
_OWNED_DIMENSION_TOKENS = frozenset({
    "city", "state", "country", "region", "territory", "postal", "postcode", "zip",
})
_DISPLAY_CUES = (
    "display label", "english", "localized", "localised", "readable label",
    "translated", "translation",
)


@dataclass
class SlotBuildResult:
    slots: list[RequirementSlot] = field(default_factory=list)
    hard_precommit_names: list[str] = field(default_factory=list)


def build_plan_constraints(
    structured_intent: dict[str, Any] | None = None,
    intent_classification: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Plan constraints are not coverage slots — they do not add tables."""
    si = structured_intent or {}
    ic = intent_classification or {}
    return {
        "output_preference": str(si.get("output_preference") or ""),
        "comparison_intent": str(si.get("comparison_intent") or ""),
        "query_shape": str(si.get("query_shape") or ic.get("query_shape") or ""),
        "complexity": str(si.get("complexity") or ic.get("complexity") or ""),
        "user_goal": str(si.get("user_goal") or ""),
    }


def build_requirement_slots(
    structured_intent: dict[str, Any] | None = None,
    *,
    hints: dict[str, Any] | None = None,
    glossary_hits: list[dict[str, Any]] | None = None,
    mandatory_filters: list[dict[str, Any]] | None = None,
) -> SlotBuildResult:
    """Rebuild the full slot list from the current turn. Prior tables are not slots."""
    si = structured_intent or {}
    hints = hints or {}
    glossary_hits = glossary_hits or []
    mandatory_filters = mandatory_filters or []

    slots: list[RequirementSlot] = []
    entity_norms = _entity_norms(si.get("key_entities") or [])
    filter_rhs_skip = _filter_rhs_skip_tokens(si.get("filters") or [])
    metric_raw = _as_nonempty_str(si.get("metric"))
    inferred_entity_norms: list[str] = []
    for phrase in _metric_phrases(metric_raw):
        embedded = _embedded_count_entity(phrase, extra_skip=filter_rhs_skip)
        if embedded:
            _append_unique(inferred_entity_norms, embedded)
    metric_entity_norms = list(entity_norms)
    for norm in inferred_entity_norms:
        _append_unique(metric_entity_norms, norm)

    for phrase in _metric_phrases(metric_raw):
        _add_slot(slots, RequirementSlot(
            slot_type="metric",
            value=phrase,
            normalized=_normalize_metric(
                phrase,
                metric_entity_norms,
                extra_skip=filter_rhs_skip,
            ),
            hardness="hard",
            source="structured_intent",
            source_ref=phrase,
        ))
    metric_norms = {s.normalized for s in slots if s.slot_type == "metric"}

    entity_sources: list[tuple[str, SlotSource]] = [
        (text, "structured_intent")
        for text in (si.get("key_entities") or [])
    ]
    for norm in inferred_entity_norms:
        entity_sources.append((norm.replace("_", " "), "structured_intent"))

    seen_entity_norms: set[str] = set()
    for entity, entity_source in entity_sources:
        text = _as_nonempty_str(entity)
        if not text or text.lower() in _STOP_ENTITIES:
            continue
        norm = _normalize_token(text)
        if norm in seen_entity_norms:
            continue
        seen_entity_norms.add(norm)
        # Measures already represented as metric slots are not tables.
        if norm in metric_norms:
            continue
        # Status/process words already in a filter value are not tables.
        # "jobs ready for invoicing" must not create entity:invoicing beside
        # filter:job_status = ready_for_invoicing. LHS tokens are ignored so
        # job_status does not swallow entity:jobs.
        if _entity_subsumed_by_filter_rhs(norm, filter_rhs_skip):
            continue
        # "delivery dates" / "estimated delivery date" are columns of an
        # already-named entity, not additional tables.
        if _is_attribute_entity_phrase(norm) and _has_table_subject(
            metric_entity_norms,
            metric_norms,
        ):
            continue
        _add_slot(slots, RequirementSlot(
            slot_type="entity",
            value=text,
            normalized=norm,
            hardness="hard",
            source=entity_source,
            source_ref=text,
        ))

    for dim in si.get("dimensions") or []:
        text = _as_nonempty_str(dim)
        if not text:
            continue
        normalized = _normalize_token(text)
        _add_slot(slots, RequirementSlot(
            slot_type="dimension",
            value=text,
            normalized=normalized,
            hardness="hard",
            source="structured_intent",
            source_ref=text,
            owner_entity=_dimension_owner(normalized, entity_norms),
        ))

    display_requirement = _display_requirement(si)
    if display_requirement:
        _add_slot(slots, RequirementSlot(
            slot_type="display",
            value=display_requirement,
            normalized=_normalize_token(display_requirement),
            hardness="hard",
            source="structured_intent",
            source_ref=display_requirement,
        ))

    for raw_filter in si.get("filters") or []:
        text = _as_nonempty_str(raw_filter)
        if not text:
            continue
        _add_slot(slots, _filter_slot(
            text,
            source="structured_intent",
            hardness="hard",
        ))

    time_range = _as_nonempty_str(si.get("time_range"))
    if time_range and not _is_all_time(time_range):
        _add_slot(slots, RequirementSlot(
            slot_type="time",
            value=time_range,
            normalized=_normalize_token(time_range),
            hardness="hard",
            source="structured_intent",
            source_ref=time_range,
        ))

    for raw_filter in hints.get("filter_hints") or []:
        text = _as_nonempty_str(raw_filter)
        if not text:
            continue
        _add_slot(slots, _filter_slot(
            text,
            source="hint",
            hardness="hard",
        ))

    existing_columns = _existing_column_names(slots)
    for col in hints.get("column_hints") or []:
        text = _as_nonempty_str(col)
        if not text:
            continue
        norm = _normalize_token(text)
        if norm in existing_columns:
            continue
        slot_type = _infer_column_slot_type(text)
        _add_slot(slots, RequirementSlot(
            slot_type=slot_type,
            value=text,
            normalized=norm,
            hardness="soft",
            source="hint",
            source_ref=text,
            column_hint=text,
        ))
        existing_columns.add(norm)

    for hit in glossary_hits:
        if not hit.get("schema_linked"):
            continue
        term = _as_nonempty_str(hit.get("term"))
        if not term:
            continue
        term_norm = _normalize_token(term)
        if term_norm and term_norm not in _slot_norms(slots, "entity"):
            _add_slot(slots, RequirementSlot(
                slot_type="entity",
                value=term,
                normalized=term_norm,
                hardness="hard",
                source="glossary",
                source_ref=term,
                table_hint=_as_nonempty_str(hit.get("related_table")),
            ))

    for mf in mandatory_filters:
        sql = _as_nonempty_str(mf.get("sql_fragment"))
        if not sql:
            continue
        primary = _as_nonempty_str(mf.get("primary_table"))
        join_table = _as_nonempty_str(mf.get("join_table"))
        requires_join = bool(mf.get("requires_join"))
        col = parse_filter_column(sql)
        _add_slot(slots, RequirementSlot(
            slot_type="filter",
            value=sql,
            normalized=_normalize_token(col or sql),
            hardness="hard",
            source="mandatory_filter",
            source_ref=sql,
            table_hint=primary,
            column_hint=col,
            sql_fragment=sql,
            requires_join=requires_join,
            join_table=join_table if requires_join else None,
            join_condition=_as_nonempty_str(mf.get("join_condition")) if requires_join else None,
        ))

    precommits: list[str] = []
    for name in hints.get("table_hints") or []:
        text = _as_nonempty_str(name)
        if text:
            _append_unique(precommits, text)
    for hit in glossary_hits:
        if not hit.get("schema_linked"):
            continue
        related = _as_nonempty_str(hit.get("related_table"))
        if related:
            _append_unique(precommits, related)

    return SlotBuildResult(slots=slots, hard_precommit_names=precommits)


def parse_filter_rhs(raw: str) -> Optional[str]:
    """Literal / value side of a filter string, after the comparison operator."""
    text = (raw or "").strip()
    if not text:
        return None
    parts = _FILTER_RHS_SPLIT_RE.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    rhs = parts[1].strip().strip("'\"")
    return rhs or None


def parse_filter_column(raw: str) -> Optional[str]:
    """LHS column from a filter string, using grounding's ``_FILTER_COL_RE``.

    Qualified ``table.col = ...`` drops the table prefix and reuses the same pattern.
    """
    text = (raw or "").strip()
    if not text:
        return None
    m = _FILTER_COL_RE.match(text)
    if m:
        return m.group(1)
    qualified = re.sub(r"^[a-zA-Z_][a-zA-Z0-9_]*\.", "", text, count=1)
    if qualified != text:
        m = _FILTER_COL_RE.match(qualified)
        if m:
            return m.group(1)
    return None


def parse_filter_rhs(raw: str) -> Optional[str]:
    """Return the value side of a simple structured filter expression."""
    text = (raw or "").strip()
    if not text:
        return None
    parts = _FILTER_RHS_SPLIT_RE.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    return parts[1].strip().strip("'\"") or None


def _filter_slot(
    text: str,
    *,
    source: SlotSource,
    hardness: SlotHardness,
    table_hint: Optional[str] = None,
    sql_fragment: Optional[str] = None,
) -> RequirementSlot:
    col = parse_filter_column(text)
    return RequirementSlot(
        slot_type="filter",
        value=text,
        normalized=_normalize_token(col or text),
        hardness=hardness,
        source=source,
        source_ref=text,
        table_hint=table_hint,
        column_hint=col,
        sql_fragment=sql_fragment,
    )


def _infer_column_slot_type(col: str) -> SlotType:
    """Soft column-hint type from the name tokens the design names: _id / date / amount."""
    n = col.lower()
    if n == "id" or n.endswith("_id"):
        return "dimension"
    if "date" in n:
        return "time"
    if "amount" in n:
        return "metric"
    return "dimension"


def _normalize_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def _metric_phrases(metric: Optional[str]) -> list[str]:
    """Split a compound metric into independently coverable phrases."""
    if not metric:
        return []
    parts = [part.strip() for part in _METRIC_SPLIT_RE.split(metric) if part.strip()]
    return parts or [metric]


def _embedded_count_entity(
    metric: str,
    *,
    extra_skip: Iterable[str] = (),
) -> Optional[str]:
    """Return the entity named by a count-style metric when key_entities omitted it.

    ``total orders`` and ``number of orders`` name ``orders`` even when phase1
    only fills ``metric`` and leaves ``key_entities`` empty.
    """
    snake = _normalize_token(metric)
    if not snake:
        return None
    if snake.startswith("count_of_"):
        ent = snake[len("count_of_"):].strip("_")
        return ent or None
    skip = set(_COUNT_METRIC_CUES)
    skip.update(tok for tok in extra_skip if tok)
    tokens = [tok for tok in snake.split("_") if tok]
    if len(tokens) >= 3 and tokens[0] == "number" and tokens[1] == "of":
        ent = "_".join(tokens[2:])
    elif len(tokens) >= 3 and tokens[0] == "how" and tokens[1] == "many":
        ent = "_".join(tokens[2:])
    else:
        remainder = [tok for tok in tokens if tok not in skip]
        if not remainder or any(tok in _COUNT_METRIC_CUES for tok in remainder):
            return None
        if not any(tok in _COUNT_METRIC_CUES for tok in tokens):
            return None
        ent = "_".join(remainder)
    if not ent or _is_measure_concept(ent):
        return None
    # "total order spending" / "total customer revenue" name a SUM measure, not
    # COUNT(order_spending). Any measure token in the remainder blocks embedding.
    if any(_is_measure_token(tok) for tok in ent.split("_") if tok):
        return None
    return ent


def _normalize_metric(
    metric: str,
    entity_norms: list[str],
    extra_skip: Iterable[str] = (),
) -> str:
    stripped = metric.strip()
    if _COUNT_STAR_RE.match(stripped) or stripped.lower() == "count":
        return "count"
    snake = _normalize_token(stripped)
    if snake.startswith("count_of_"):
        return "count"
    # "number of customers", "how many customers", "total number of
    # customers" all name a cardinality. The leading "total" is a count cue
    # here, not a SUM -- only a measure concept ("total revenue") is a sum.
    for prefix in ("number_of_", "how_many_"):
        if snake.startswith(prefix):
            rest = snake[len(prefix):].strip("_")
            if rest and not _is_measure_concept(rest):
                return "count"
    for ent in entity_norms:
        if snake in {
            f"count_{ent}",
            f"{ent}_count",
            f"number_of_{ent}",
            f"how_many_{ent}",
            f"total_{ent}_count",
            f"total_number_of_{ent}",
            f"total_how_many_{ent}",
        }:
            return "count"
        if snake in {f"total_{ent}", f"sum_{ent}", f"{ent}_total", f"{ent}_sum"}:
            # "total jobs" is cardinality. "total revenue" is a measure.
            if _is_measure_concept(ent):
                return ent
            return "count"
    # "total number of customers" / "total how many customers" -- the count
    # phrase wraps the entity, so the exact-match check above cannot see it.
    for wrapper in ("total_number_of_", "total_how_many_"):
        if snake.startswith(wrapper):
            rest = snake[len(wrapper):].strip("_")
            if rest and not _is_measure_concept(rest):
                return "count"
    skip = set(_COUNT_METRIC_CUES)
    skip.update(tok for tok in extra_skip if tok)
    # Whole-entity names are subjects and never qualifiers. Entity
    # *sub-tokens* are not: "review" inside the entity "reviews" is still the
    # qualifier in "average review score", and dropping it would collapse
    # two different requirements onto the same slot.
    subject_forms: set[str] = set()
    for ent in entity_norms:
        skip.add(ent)
        subject_forms.add(ent)
        if ent.endswith("s") and len(ent) > 3:
            subject_forms.add(ent[:-1])
    tokens = [tok for tok in snake.split("_") if tok]
    remainder = [tok for tok in tokens if tok not in skip]
    if remainder and all(_is_measure_token(tok) for tok in remainder):
        return "_".join(remainder)
    # "total order spending" → spending when subject nouns remain beside a measure.
    measure_toks = [tok for tok in remainder if _is_measure_token(tok)]
    if measure_toks:
        # Keep the words that qualify the measure. "units sold" and "units"
        # are different requirements, and "average review score" and "score"
        # are different requirements -- collapsing them onto the bare measure
        # word lets the wrong column satisfy the slot.
        #
        # The metric name ends at a derivation marker ("spending based on
        # order totals" names the measure "spending"), but a qualifier that
        # belongs to the measure itself ("units sold") is kept even though it
        # follows the measure word.
        cut = len(remainder)
        for i, tok in enumerate(remainder):
            if tok in _MEASURE_DERIVATION_MARKERS:
                cut = i
                break
        head = remainder[:cut]
        last_measure = max(
            (i for i, tok in enumerate(head) if _is_measure_token(tok)),
            default=None,
        )
        if last_measure is None:
            return snake
        # Extend past the measure word over any trailing qualifier words.
        end = last_measure + 1
        while end < len(head) and head[end] in _MEASURE_QUALIFIER_WORDS:
            end += 1
        kept = _drop_subject_nouns(head[:end], subject_forms, measure_toks)
        return "_".join(kept)
    if not remainder and any(tok in _COUNT_METRIC_CUES for tok in tokens):
        return "count"
    return snake


def _drop_subject_nouns(
    remainder: list[str],
    subject_forms: set[str],
    measure_toks: list[str],
) -> list[str]:
    """Remove entity subject nouns that sit before the measure word.

    "total order spending" with entity "orders" → ["spending"]: the token
    before the measure names the entity, so it is the subject.

    "average review score" with entity "reviews" → ["average", "review",
    "score"]: "review" qualifies the measure (a *review* score, not a
    *review* of spending), so it is kept. Only a whole-entity form counts
    as a subject.
    """
    first_measure = next(
        (i for i, tok in enumerate(remainder) if tok in measure_toks), None
    )
    if first_measure is None or first_measure == 0:
        return remainder

    # An aggregation word ("average", "total") marks the noun after it as a
    # qualifier of the measure, not the subject of it: "average review score"
    # asks for a score over reviews, it does not ask about "review spending".
    # Without one, a noun directly before the measure is the subject:
    # "total order spending" is spending on orders.
    aggregation_prefix = any(
        remainder[i] in _AGGREGATION_WORDS for i in range(first_measure)
    )

    # Only a run of subject tokens directly before the measure is dropped.
    start = first_measure
    if not aggregation_prefix:
        while start > 0 and remainder[start - 1] in subject_forms:
            start -= 1

    if start == first_measure:
        return remainder
    return remainder[:start] + remainder[first_measure:]


def _is_measure_token(token: str) -> bool:
    return token in MEASURE_TOKENS


def is_measure_concept(normalized: str) -> bool:
    """True when a normalized metric names a measure (revenue, qty), not an entity count."""
    parts = [tok for tok in (normalized or "").split("_") if tok]
    return bool(parts) and all(_is_measure_token(tok) for tok in parts)


def _is_measure_concept(normalized: str) -> bool:
    return is_measure_concept(normalized)


def infer_aggregation_operator(structured_intent: dict[str, Any] | None) -> str:
    """Return ``count``, ``sum``, or ``unknown`` from normalized metric slots.

    Metabase-style: the operator is derived from structured intent and slot
    normalization — not from scanning the raw question for words like ``total``.
    """
    from nlsql.commitment.tagging import is_count_metric

    metric_slots = [
        slot
        for slot in build_requirement_slots(structured_intent or {}).slots
        if slot.slot_type == "metric"
    ]
    if not metric_slots:
        return "unknown"

    if all(is_count_metric(slot) for slot in metric_slots):
        return "count"

    for slot in metric_slots:
        if is_count_metric(slot):
            continue
        norm = (slot.normalized or "").strip().lower()
        if is_measure_concept(norm):
            return "sum"
        tokens = [tok for tok in norm.split("_") if tok]
        if tokens and all(tok in MEASURE_TOKENS for tok in tokens):
            return "sum"
        if any(tok in MEASURE_TOKENS for tok in tokens):
            return "sum"

    return "unknown"


def _is_attribute_entity_phrase(normalized: str) -> bool:
    """True when a multi-token key_entity names a field, not a table."""
    parts = [tok for tok in (normalized or "").split("_") if tok]
    if len(parts) < 2:
        return False
    return any(tok in _ATTRIBUTE_ENTITY_TOKENS for tok in parts)


def _has_table_subject(
    entity_norms: list[str],
    metric_norms: set[str],
) -> bool:
    """True when key_entities already include a business-object table concept."""
    return any(
        not _is_attribute_entity_phrase(norm)
        and not _is_measure_concept(norm)
        and norm not in metric_norms
        for norm in entity_norms
    )


def _filter_rhs_skip_tokens(raw_filters: list[Any]) -> set[str]:
    skip: set[str] = set()
    for raw in raw_filters:
        text = _as_nonempty_str(raw)
        if not text:
            continue
        rhs = parse_filter_rhs(text)
        if not rhs:
            continue
        skip.update(
            tok for tok in re.findall(r"[a-z0-9]+", rhs.lower()) if len(tok) >= 3
        )
    return skip


def _entity_subsumed_by_filter_rhs(norm: str, rhs_tokens: set[str]) -> bool:
    """True when the entity is already expressed as a filter value."""
    if not norm or not rhs_tokens:
        return False
    entity_tokens = {
        tok for tok in re.findall(r"[a-z0-9]+", norm.lower()) if len(tok) >= 3
    }
    entity_tokens.add(norm)
    return bool(entity_tokens & rhs_tokens)


def _is_all_time(time_range: str) -> bool:
    """True when the user asked for the full history, not a bounded window."""
    norm = _normalize_token(time_range)
    if norm in {"all_time", "alltime", "overall", "lifetime", "ever"}:
        return True
    tokens = set(norm.split("_"))
    return "all" in tokens and "time" in tokens


def _entity_norms(key_entities: list[Any]) -> list[str]:
    norms: list[str] = []
    for entity in key_entities:
        text = _as_nonempty_str(entity)
        if not text or text.lower() in _STOP_ENTITIES:
            continue
        _append_unique(norms, _normalize_token(text))
    return norms


def _dimension_owner(normalized: str, entity_norms: list[str]) -> Optional[str]:
    dimension_tokens = _fold_tokens(normalized)
    explicit = [
        entity
        for entity in entity_norms
        if _fold_tokens(entity) & dimension_tokens
    ]
    if len(explicit) == 1:
        return explicit[0]
    if dimension_tokens & _OWNED_DIMENSION_TOKENS and len(entity_norms) == 1:
        return entity_norms[0]
    return None


def _display_requirement(intent: dict[str, Any]) -> Optional[str]:
    text_fields = [
        str(intent.get("intent_summary") or ""),
        str(intent.get("user_goal") or ""),
        *[str(value or "") for value in (intent.get("dimensions") or [])],
    ]
    haystack = " ".join(text_fields).lower()
    if not any(cue in haystack for cue in _DISPLAY_CUES):
        return None
    for dimension in intent.get("dimensions") or []:
        normalized = _normalize_token(str(dimension or ""))
        tokens = [
            token for token in normalized.split("_")
            if token not in {"english", "localized", "localised", "translated", "translation", "display", "readable"}
        ]
        if tokens:
            return "_".join(tokens)
    return "label"


def _fold_tokens(normalized: str) -> set[str]:
    tokens = {token for token in normalized.split("_") if token}
    folded = set(tokens)
    for token in tokens:
        if token.endswith("ies") and len(token) > 4:
            folded.add(token[:-3] + "y")
        elif token.endswith("s") and len(token) > 3:
            folded.add(token[:-1])
    return folded


def _as_nonempty_str(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, str):
        text = str(value).strip()
    else:
        text = value.strip()
    return text or None


def _add_slot(slots: list[RequirementSlot], slot: RequirementSlot) -> None:
    if any(existing.slot_id == slot.slot_id for existing in slots):
        return
    slots.append(slot)


def _append_unique(names: list[str], name: str) -> None:
    if name not in names:
        names.append(name)


def _slot_norms(slots: list[RequirementSlot], slot_type: SlotType) -> set[str]:
    return {s.normalized for s in slots if s.slot_type == slot_type}


def _existing_column_names(slots: list[RequirementSlot]) -> set[str]:
    names: set[str] = set()
    for s in slots:
        if s.column_hint:
            names.add(_normalize_token(s.column_hint))
        if s.slot_type in {"filter", "dimension", "metric", "time"}:
            names.add(s.normalized)
    return names
