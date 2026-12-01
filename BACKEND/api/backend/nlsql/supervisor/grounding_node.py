"""Grounding node — retrieval, schema commitment, catalog, and join proof.

Qdrant/RRF produces a wide candidate window. Membership is decided by typed
requirement-slot coverage. Join evidence is attached to that set; a missing
or unproved join does not wipe tables. If the solver committed any table,
that set is projected even when leftover slots remain. Catalog only drops
tables that are missing from the live slice and refreshes their columns; it
does not re-evaluate slot coverage. The final ``grounded_tables`` /
``column_context`` / ``join_conditions``
fields are compatibility projections from commitments, an optional live
catalog slice, and join proofs when they exist.
"""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.step_narration import narrate_step

from config.settings import (
    ENABLE_LIKELIHOOD_GROUNDING,
    ENABLE_VALUE_GROUNDING,
    NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
)
from nlsql.state import NLSQLState
from nlsql.agent_core.kb_adapter import KBAdapter, transform_query_for_retrieval
from nlsql.agent_core.tools import get_langchain_db
from nlsql.commitment.candidates import build_candidates, column_hit_from
from nlsql.semantic_layer_consumption import (
    filter_cruft_candidates,
    filter_cruft_kb_rows,
)
from nlsql.commitment.catalog import (
    build_query_schema_catalog,
    discover_fk_neighbors,
    introspect_slice,
)
from nlsql.commitment.catalog_fallback import (
    load_published_catalog_fallback,
    merge_catalog_slices,
)
from nlsql.commitment.identity import alnum_ident, bare_ident, catalog_ident
from nlsql.commitment.join_catalog import (
    JOIN_BRIDGE_SLOT,
    build_join_catalog,
    extract_governed_join_columns,
    governed_payload_is_joinable,
    keep_connected_subject,
    load_governed_graph,
    plan_join_bridge_tables,
)
from nlsql.commitment.metric_binding import bind_metric_definitions
from nlsql.commitment.project import (
    build_compatibility_projections,
    project_rrf_score_breakdown,
)
from nlsql.commitment.advisory import advise_slot_coverage, apply_advisory_coverage
from nlsql.commitment.slots import build_plan_constraints, build_requirement_slots
from nlsql.commitment.solver import SolveResult, solve_commitments
from nlsql.commitment.tagging import (
    committed_has_temporal_column_tag,
    has_business_time_column,
    is_count_metric,
    is_sql_derived_slot,
    is_temporal_grow_slot,
    tag_candidates,
)
from nlsql.commitment.types import (
    ColumnHit,
    JoinProofSet,
    PromotionEvent,
    QuerySchemaCatalog,
    RequirementSlot,
    SchemaCandidate,
    SchemaCommitment,
)
from nlsql.dimension_clarification import dimension_column_hints
from nlsql.grounding_failure import classify_grounding_failure
from nlsql.grounding_routing import build_reground_hints
from nlsql.fallback.grounding_signals import blocking_uncovered_slot_ids
from nlsql.schema_explorer_fallback import schema_explorer_mode
from nlsql.supervisor.grounding_likelihood import select_tables_by_likelihood
from nlsql.group_grounding import (
    _spice_group_federation_enabled,
    approved_join_edges,
    apply_group_post_grounding,
    apply_spice_dual_home_for_uncovered_slots,
    member_connection_ids,
    merge_scored_rows,
    resolve_grounded_bindings,
    grounded_connection_ids_from_bindings,
    tag_kb_rows,
)
from onboard_company.retrieval.company_info_retrieval import match_glossary_terms

_log = logging.getLogger("nlsql.supervisor.grounding_node")


async def _emit(name: str, data: dict) -> None:
    """Safe wrapper — silently skips when no parent LangGraph run context (e.g. debug endpoint)."""
    try:
        await adispatch_custom_event(name, data)
    except RuntimeError:
        pass


# ── Generic terms that add noise when emitted / used as search queries ────────
_STOP_ENTITIES: frozenset[str] = frozenset({
    "database", "data", "records", "information", "count",
    "total", "number", "list", "result", "value", "entry",
    "entries", "item", "items", "row", "rows", "table", "tables",
    "metric", "metrics", "report", "reports", "summary",
})

# ── Extract bare column names from filter_hints (e.g. "status = open" → "status") ──
_FILTER_COL_RE = re.compile(r'^([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|is\b|between\b|in\b|>|<|!=)', re.I)

# ── Extract column + literal value from equality filter_hints (e.g. "city = Bengaluru") ──
_FILTER_EQ_VALUE_RE = re.compile(
    r'^([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*[\'"]?([^\'"]+?)[\'"]?\s*$', re.I
)

# ── Extract column + literal list from IN filter_hints (e.g. "status IN ('open', 'new')") ──
_FILTER_IN_VALUES_RE = re.compile(
    r'^([a-zA-Z_][a-zA-Z0-9_]*)\s+in\s*\(\s*([^)]+)\)\s*$', re.I
)


def _split_in_list(raw: str) -> list[str]:
    """Split an IN(...) literal list on commas, stripping quotes/whitespace per item.

    Values are assumed not to contain commas or parens (true for the entity-style
    literals value grounding targets — city/status/type names, not free text).
    """
    return [v.strip().strip("'\"") for v in raw.split(",") if v.strip()]


# Shortest real column name a substring fallback match may resolve to — guards
# against matching on trivial short names (e.g. "id", "at") that would produce
# nonsense owners for a hint that happens to contain them.
_MIN_FUZZY_COLUMN_LEN: int = 4


def _resolve_filter_column_candidates(
    hint_col: str, column_context: dict[str, list[str]], max_candidates: int = 3,
) -> list[tuple[str, str]]:
    """Map a filter's column name to real columns on already-grounded tables, ranked.

    structured_intent's filters are produced by Phase 1 intent extraction, which runs
    before schema grounding and has no DB access — it can only guess a column name
    (e.g. "proposal_status") rather than know the real one (e.g. "status" on the
    proposals table). An exact-match-only lookup drops every filter whose guessed
    name isn't a literal hit, silently skipping value grounding for exactly the
    queries it's meant to help.

    Returns MULTIPLE plausible (real_column, owner_table) candidates, not just one —
    an exact/substring name match isn't necessarily the right target (e.g. Phase 1
    guessing "payment_installments", a real but numeric/non-categorical column, when
    "payment_type" is what actually holds the categorical value). The caller tries
    candidates in order and keeps the first one that has sampled kb_values data,
    since grounding_node has the real schema and can afford to check.

    Ranked: exact name match, then substring containment, then token overlap
    (e.g. "payment_method" ~ "payment_type" sharing "payment"). Deduped, capped at
    max_candidates. Returns [] if nothing plausible is found.
    """
    hint_lower = hint_col.lower()
    seen: set[tuple[str, str]] = set()
    candidates: list[tuple[str, str]] = []

    def _add(c: str, tbl: str) -> None:
        key = (c, tbl)
        if key not in seen:
            seen.add(key)
            candidates.append(key)

    for tbl, cols in column_context.items():
        for c in cols:
            if c.lower() == hint_lower:
                _add(c, tbl)

    substring_ranked: list[tuple[int, str, str]] = []
    for tbl, cols in column_context.items():
        for c in cols:
            c_lower = c.lower()
            if len(c_lower) < _MIN_FUZZY_COLUMN_LEN:
                continue
            if c_lower in hint_lower or hint_lower in c_lower:
                overlap = min(len(c_lower), len(hint_lower))
                substring_ranked.append((overlap, c, tbl))
    for _, c, tbl in sorted(substring_ranked, key=lambda x: -x[0]):
        _add(c, tbl)

    # Token-overlap fallback: catches guesses like "payment_method" for the real
    # "payment_type" — no substring containment either way, but they share the
    # meaningful token "payment". Stopword-filtered so a shared generic token
    # (e.g. "id", "at") alone can't produce a false match.
    hint_tokens = {t for t in hint_lower.split("_") if len(t) >= 4 and t not in _GENERIC_FILTER_COLS}
    if hint_tokens:
        token_ranked: list[tuple[float, str, str]] = []
        for tbl, cols in column_context.items():
            for c in cols:
                c_lower = c.lower()
                c_tokens = {t for t in c_lower.split("_") if len(t) >= 4 and t not in _GENERIC_FILTER_COLS}
                shared = hint_tokens & c_tokens
                if not shared:
                    continue
                ratio = len(shared) / max(len(hint_tokens), len(c_tokens))
                if ratio >= 0.4:
                    token_ranked.append((ratio, c, tbl))
        for _, c, tbl in sorted(token_ranked, key=lambda x: -x[0]):
            _add(c, tbl)

    return candidates[:max_candidates]


# Similarity floor for accepting a kb_values correction: below this, the "closest"
# stored value is probably unrelated noise rather than a genuine alias/typo match.
_VALUE_MATCH_SCORE_FLOOR: float = 0.55

# Below this token-similarity ratio (difflib SequenceMatcher on normalized strings),
# a correction is rejected even if the embedding score cleared the floor above. Catches
# semantically-similar-but-lexically-unrelated swaps (e.g. "credit" ~ "debit" can score
# deceptively high on embeddings alone) that a pure similarity-search floor would accept.
_VALUE_EDIT_DISTANCE_FLOOR: float = 0.3

# When the top-2 candidate matches for one value are both above the score floor and their
# score gap is smaller than this, treat the match as ambiguous — don't silently pick one.
_VALUE_AMBIGUITY_SCORE_MARGIN: float = 0.05
_GENERIC_FILTER_COLS: frozenset[str] = frozenset({
    "status", "date", "type", "name", "id", "code", "note", "notes",
    "value", "data", "total", "count", "amount", "active", "enabled",
})

# Max tables a single exact column match may own before being treated as too
# ambiguous for exact resolution (falls back to semantic search instead).
_MAX_EXACT_COL_TABLES: int = 5
_PREFETCH_RANKED_TABLES: int = 2

# ── RRF constants ─────────────────────────────────────────────────────────────
# k=60: standard Reciprocal Rank Fusion constant — dampens rank differences in the tail.
_RRF_K: int = 60

# Per-source weights reflect signal quality:
#   table_phrase  — LLM-transformed query in table-description language; best match
#                   for KB table embeddings.
#   column_phrase — same query in column-description language; orthogonal to table
#                   embeddings — catches tables whose description is generic but whose
#                   columns are specific and well-named.
#   column_hint   — explicit column named by user/feedback; highest confidence signal.
_RRF_W_TABLE_PHRASE:  float = 1.5
_RRF_W_COLUMN_PHRASE: float = 1.2
_RRF_W_COLUMN_HINT:   float = 3.0

# _RRF_HARD_FLOOR removed: the absolute score threshold was calibrated against
# table_phrase weight (1.5) but column_hint weight (3.0) caused every column-hint
# result to clear it, bypassing the cap entirely. Hard-include is now determined
# by arm-corroboration (≥2 arms) or top-2 table_phrase — see score-based cap block.

# Hint confirm floor: a table_hint scoring below this is considered unconfirmed by
# semantic search and is demoted below scored semantic results so the cap can trim it.
# Equivalent to rank-5 in the table phrase search.
_RRF_CONFIRM_FLOOR: float = _RRF_W_TABLE_PHRASE / (_RRF_K + 5)  # ≈ 0.023

# Per-arm score-threshold gating: drop Qdrant rows whose cosine similarity is below
# this fraction of the arm's top score before RRF fusion. Prevents weak tail results
# from consuming soft slots. 0.5 is the starting value; tune against test sets.
_SCORE_GATE_RATIO: float = 0.5

# ── Bridge suggestion prompt (additive only — never removes NetworkX results) ─
# ── Regex to extract table names from approved SQL FROM/JOIN clauses ──────────
_SQL_TABLE_RE = re.compile(r'(?:FROM|JOIN)\s+`?([A-Za-z0-9_.]+)`?', re.IGNORECASE)
_CTE_NAME_RE  = re.compile(r'\bWITH\s+`?(\w+)`?\s+AS\s*\(', re.IGNORECASE)


def _real_tables_from_sql(sql: str) -> list[str]:
    """Parse real DB table names from SQL, excluding CTE alias names."""
    cte_names = {m.lower() for m in _CTE_NAME_RE.findall(sql)}
    return [t for t in _SQL_TABLE_RE.findall(sql) if t.lower() not in cte_names]


def _join_to_condition(j) -> dict:
    return {
        "from_table": j.get("left_table", ""),
        "from_col":   j.get("left_column", ""),
        "to_table":   j.get("right_table", ""),
        "to_col":     j.get("right_column", ""),
    }


def _rrf_add(scores: dict[str, float], ranked_tables: list[str], weight: float) -> None:
    """Accumulate RRF scores from one ranked result list into the shared scores dict."""
    for rank, table in enumerate(ranked_tables, start=1):
        scores[table] = scores.get(table, 0.0) + weight / (_RRF_K + rank)


def _score_gate(rows: list[dict], ratio: float = _SCORE_GATE_RATIO) -> list[dict]:
    """Drop rows whose Qdrant similarity score is below ratio * arm_top_score.

    Prevents weak tail results from entering the RRF pool and consuming soft slots.
    Falls through unchanged when scores are absent (exact-name lookups have no score).
    """
    if not rows:
        return rows
    top = max((r.get("score") or 0.0) for r in rows)
    if top <= 0.0:
        return rows
    threshold = top * ratio
    return [r for r in rows if (r.get("score") or 0.0) >= threshold]


def _fuzzy_match(hint: str, available_tables: dict[str, str], threshold: float = 0.85) -> list[str]:
    """Fuzzy match table hint against available tables (case-insensitive).

    Args:
        hint: table name hint from user/feedback
        available_tables: {lowercase_name: actual_name} mapping
        threshold: SequenceMatcher ratio [0-1] to accept match (0.85 catches budget↔budgets, typos)

    Returns:
        List of matching table names (actual case) sorted by match quality (best first).
    """
    if not available_tables:
        return []

    hint_lower = hint.lower()
    matches: list[tuple[float, str]] = []

    for avail_lower, actual_name in available_tables.items():
        ratio = difflib.SequenceMatcher(None, hint_lower, avail_lower).ratio()
        if ratio >= threshold:
            matches.append((ratio, actual_name))

    if not matches:
        return []
    matches.sort(reverse=True, key=lambda x: x[0])
    return [name for _, name in matches]


def _table_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


_COVERAGE_ORIGINS = frozenset({
    "retrieval",
    "table_hint",
    "glossary",
    "query_token",
    "feedback_sql",
    "prior_entity",
})


def _is_coverage_fetch_candidate(
    candidate: SchemaCandidate,
    hard_keys: set[str] | None = None,
) -> bool:
    """True for retrieval/hint tables that can cover slots — not FK-neighbor fillers."""
    if hard_keys and _table_key(candidate.table) in hard_keys:
        return True
    if candidate.rrf_score > 0:
        return True
    return bool(set(candidate.origins or []) & _COVERAGE_ORIGINS)


def _canonical_table(value: Any, lower_map: Mapping[str, str]) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    for candidate in (text, bare_ident(text)):
        if not candidate:
            continue
        hit = lower_map.get(candidate.lower())
        if hit:
            return hit
    want = alnum_ident(text)
    if not want:
        return text
    matches = [
        actual for actual in lower_map.values() if alnum_ident(actual) == want
    ]
    if len(matches) == 1:
        return matches[0]
    return text


class _BootstrapJoinIndex:
    """Direct governed/KB-FK adjacency for the pre-catalog coverage solve.

    Adjacency includes authorizable edges among *available* tables, not only
    retrieval candidates, so a hub table can be a join bridge. Named-column
    governed payloads join the index even without a live catalog slice.
    Name-only governed payloads are ranking hints: they prefer a related
    pair but cannot prove ``join_sql``.
    """

    def __init__(
        self,
        candidates: Sequence[SchemaCandidate],
        governed_graph: Any = None,
        live_fks: Sequence[Mapping[str, Any]] | None = None,
        runtime_edges: Sequence[Mapping[str, Any]] | None = None,
        *,
        available_tables: Sequence[str] | None = None,
        catalog: Any = None,
    ) -> None:
        self._live_by_key = {_table_key(c.table): c.table for c in candidates if c.table}
        self._allowed_keys = {
            _table_key(name) for name in (available_tables or []) if name
        }
        for name in available_tables or []:
            key = _table_key(name)
            if key and key not in self._live_by_key:
                self._live_by_key[key] = str(name)
        self._catalog = catalog
        self._column_types: dict[tuple[str, str], str] = {}
        for candidate in candidates:
            table_key = _table_key(candidate.table)
            for hit in candidate.column_hits:
                col_key = _table_key(hit.column)
                if table_key and col_key:
                    self._column_types[(table_key, col_key)] = hit.datatype
        self._adjacency: dict[str, set[str]] = defaultdict(set)
        self._add_governed(governed_graph)
        self._add_candidate_fks(candidates)
        self._add_live_fks(live_fks or [])
        self._add_live_fks(runtime_edges or [])

    def neighbors(self, table: str) -> list[str]:
        return [
            self._live_by_key.get(key, key)
            for key in sorted(self._adjacency.get(_table_key(table), set()))
        ]

    def connected(self, tables: Sequence[str]) -> bool:
        keys = list(dict.fromkeys(_table_key(table) for table in tables if table))
        if len(keys) <= 1:
            return True
        wanted = set(keys)
        pending = [keys[0]]
        seen: set[str] = set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            pending.extend(
                neighbor
                for neighbor in self._adjacency.get(key, set())
                if neighbor in wanted and neighbor not in seen
            )
        return seen == wanted

    def _add_edge(self, left: Any, right: Any) -> None:
        left_key = _table_key(left)
        right_key = _table_key(right)
        if not left_key or not right_key or left_key == right_key:
            return
        allowed = set(self._live_by_key) | self._allowed_keys
        if left_key not in allowed or right_key not in allowed:
            return
        self._live_by_key.setdefault(left_key, str(left))
        self._live_by_key.setdefault(right_key, str(right))
        self._adjacency[left_key].add(right_key)
        self._adjacency[right_key].add(left_key)

    def _add_governed(self, governed_graph: Any) -> None:
        graph = getattr(governed_graph, "graph", governed_graph)
        if graph is None or not hasattr(graph, "edges"):
            return
        try:
            records = graph.edges(keys=True, data=True)
        except TypeError:
            records = ((u, v, "", data) for u, v, data in graph.edges(data=True))
        for record in records:
            if len(record) == 4:
                left, right, _, data = record
            elif len(record) == 3:
                left, right, data = record
            else:
                continue
            payload = dict(data or {})
            left_name, left_cols, right_name, right_cols = (
                extract_governed_join_columns(payload)
            )
            left_name = left_name or payload.get("left_table") or left
            right_name = right_name or payload.get("right_table") or right
            if not left_cols or not right_cols:
                self._add_edge(left_name, right_name)
                continue
            if not governed_payload_is_joinable(
                payload,
                self._column_data_type,
                left_table=str(left_name or ""),
                right_table=str(right_name or ""),
            ):
                continue
            self._add_edge(left_name, right_name)

    def _column_data_type(self, table: str, column: str) -> str:
        hit = self._column_types.get((_table_key(table), _table_key(column)), "")
        if hit:
            return hit
        if self._catalog is None:
            return ""
        spec = self._catalog.get_column(table, column)
        return str(getattr(spec, "data_type", "") or "") if spec is not None else ""

    def _add_candidate_fks(self, candidates: Sequence[SchemaCandidate]) -> None:
        for candidate in candidates:
            for raw in candidate.foreign_keys:
                if not isinstance(raw, Mapping):
                    continue
                left = (
                    raw.get("left_table")
                    or raw.get("table")
                    or raw.get("source_table")
                    or candidate.table
                )
                right = (
                    raw.get("right_table")
                    or raw.get("ref_table")
                    or raw.get("referenced_table")
                    or raw.get("target_table")
                )
                self._add_edge(left, right)

    def _add_live_fks(self, live_fks: Sequence[Mapping[str, Any]]) -> None:
        for raw in live_fks:
            if not isinstance(raw, Mapping):
                continue
            self._add_edge(raw.get("left_table"), raw.get("right_table"))


def _strip_spice_soft_commitments(
    commitments: list[SchemaCommitment],
    committed_tables: list[str],
    *,
    hard_precommits: Sequence[str],
) -> None:
    """Spice polyglot: keep hard-precommit tables + soft covers for hard slots.

    Soft MySQL adjuncts (user_last_seen, settings, …) grow via local FK/bridge
    hops after the federated hard pair is kept and empty the join — drop those.
    Soft tables that uniquely close a hard slot the hard pair cannot cover
    (e.g. order_items for metric:spending) must stay.
    """
    hard_keys = {catalog_ident(table) for table in hard_precommits if table}
    if len(hard_keys) < 2:
        return
    before = [item.table for item in commitments]
    hard_items = [
        item
        for item in commitments
        if item.hard or catalog_ident(item.table) in hard_keys
    ]
    hard_covers = {
        slot_id for item in hard_items for slot_id in (item.covers_slots or [])
    }
    soft_keep = [
        item
        for item in commitments
        if catalog_ident(item.table) not in hard_keys
        and not item.hard
        and any(
            slot_id not in hard_covers
            for slot_id in (item.covers_slots or [])
        )
    ]
    # Preserve hard-precommit order; append required soft covers.
    ordered: list[SchemaCommitment] = []
    seen: set[str] = set()
    by_key = {catalog_ident(item.table): item for item in hard_items}
    for table in hard_precommits:
        key = catalog_ident(table)
        if not key or key in seen:
            continue
        item = by_key.get(key)
        if item is None:
            item = SchemaCommitment(
                table=table,
                hard=True,
                commit_reason="hard_precommit",
            )
        ordered.append(item)
        seen.add(key)
    for item in soft_keep:
        key = catalog_ident(item.table)
        if not key or key in seen:
            continue
        ordered.append(item)
        seen.add(key)
    commitments[:] = ordered
    committed_tables[:] = [item.table for item in ordered]
    dropped = [
        name
        for name in before
        if catalog_ident(name) not in seen
    ]
    if dropped:
        _log.info(
            "[grounding] spice federation stripped soft tables=%s kept=%s",
            dropped,
            committed_tables,
        )


def _expand_committed_join_bridges(
    *,
    committed_tables: list[str],
    commitments: list[SchemaCommitment],
    promotion_trace: list[PromotionEvent],
    candidates: Sequence[SchemaCandidate],
    join_index: _BootstrapJoinIndex,
    available: Sequence[str],
    table_hints: Sequence[str],
    grounding_resolution: Mapping[str, Any] | None,
    preserve_disconnected_hard: bool = False,
) -> list[str]:
    """Insert bounded bridge tables before final join proof and catalog build.

    A join-failure resume may send ``exclusive`` required tables. Those replace
    the committed slice so leftover disconnected tables cannot keep proof failing.
    """
    del table_hints
    required = [
        str(t).strip()
        for t in ((grounding_resolution or {}).get("required_tables") or [])
        if str(t).strip()
    ]
    exclusive = bool((grounding_resolution or {}).get("exclusive")) and bool(required)
    if exclusive:
        seed = list(dict.fromkeys(required))
    else:
        seed = list(dict.fromkeys(list(committed_tables) + required))
    expanded = plan_join_bridge_tables(
        seed,
        join_index,
        allowed_tables=_join_bridge_allowlist(
            seed=seed,
            candidates=candidates,
            join_index=join_index,
            available=available,
        ),
    )
    if not exclusive:
        expanded = keep_connected_subject(expanded, join_index)
        if preserve_disconnected_hard:
            hard_keys = {
                catalog_ident(item.table) for item in commitments if item.hard
            }
            for table in committed_tables:
                if catalog_ident(table) in hard_keys and table not in expanded:
                    expanded.append(table)
    expanded_keys = {catalog_ident(table) for table in expanded}
    commitments[:] = [
        commitment
        for commitment in commitments
        if catalog_ident(commitment.table) in expanded_keys
    ]
    committed_keys = {catalog_ident(commitment.table) for commitment in commitments}
    candidate_by_key = {_table_key(candidate.table): candidate for candidate in candidates}
    for table in expanded:
        key = catalog_ident(table)
        if key in committed_keys:
            continue
        candidate = candidate_by_key.get(_table_key(table))
        commitments.append(SchemaCommitment(
            table=table,
            commit_reason="grow",
            covers_slots=[JOIN_BRIDGE_SLOT],
            hard=False,
            evidence=(
                [
                    tag
                    for tags in (candidate.cover_evidence or {}).values()
                    for tag in tags
                ]
                if candidate is not None
                else []
            ),
        ))
        promotion_trace.append(PromotionEvent(
            table=table,
            action="grow",
            reason="join_bridge expansion before final proof",
            slots_closed=[JOIN_BRIDGE_SLOT],
        ))
        committed_keys.add(key)
    return expanded


def _join_bridge_allowlist(
    *,
    seed: Sequence[str],
    candidates: Sequence[SchemaCandidate],
    join_index: _BootstrapJoinIndex,
    available: Sequence[str],
) -> list[str]:
    """Coverage candidates plus 1-hop of the committed seed — never the full schema."""
    allowed: list[str] = []
    seen: set[str] = set()

    def _add(name: Any) -> None:
        table = str(name or "").strip()
        key = catalog_ident(table)
        if not table or not key or key in seen:
            return
        seen.add(key)
        allowed.append(table)

    for table in seed:
        _add(table)
    for candidate in candidates:
        if _is_coverage_fetch_candidate(candidate):
            _add(candidate.table)
    for table in seed:
        for neighbor in join_index.neighbors(table):
            _add(neighbor)
    if available:
        live = {catalog_ident(name) for name in available if name}
        return [name for name in allowed if catalog_ident(name) in live]
    return allowed


def _empty_commitment_payload(
    slots: Sequence[RequirementSlot],
    plan_constraints: Mapping[str, Any],
    *,
    status: str,
) -> dict[str, Any]:
    return {
        "requirement_slots": [slot.model_dump() for slot in slots],
        "plan_constraints": dict(plan_constraints),
        "grounding_candidates": [],
        "schema_commitments": [],
        "promotion_trace": [],
        "schema_catalog": None,
        "join_proofs": None,
        "commitment_status": status,
        "mandatory_filters": [],
        "ranked_grounded_tables": [],
        "rrf_score_breakdown": [],
    }


def _merge_candidate_rows(
    *,
    rrf_scores: Mapping[str, float],
    likelihoods: Mapping[str, float],
    arm_hits: Mapping[str, set[str]],
    arm_qdrant_scores: Mapping[str, Mapping[str, float]],
    phrase_tables: Sequence[str],
    table_rows: Sequence[Mapping[str, Any]],
    column_rows: Sequence[Mapping[str, Any]],
    origins: Mapping[str, Sequence[str]],
    extra_tables: Sequence[Mapping[str, Any]],
    lower_map: Mapping[str, str],
) -> list[SchemaCandidate]:
    """Preserve retrieval payload while converting RRF rows into candidates."""
    payload_by_key: dict[str, dict[str, Any]] = {}
    for raw in table_rows:
        if not lower_map or str(raw.get("table") or "").lower() not in lower_map:
            continue
        table = _canonical_table(raw.get("table"), lower_map)
        if not table:
            continue
        key = _table_key(table)
        merged = payload_by_key.setdefault(key, {"table": table, "column_hits": []})
        for field in (
            "business_purpose",
            "table_type",
            "entity_type",
            "is_cruft",
            "has_time_columns",
            "has_status_column",
            "primary_key",
            "foreign_keys",
        ):
            value = raw.get(field)
            if value not in (None, "", [], {}):
                merged[field] = value

    for raw in column_rows:
        if not lower_map or str(raw.get("table") or "").lower() not in lower_map:
            continue
        table = _canonical_table(raw.get("table"), lower_map)
        if not table:
            continue
        key = _table_key(table)
        merged = payload_by_key.setdefault(key, {"table": table, "column_hits": []})
        merged.setdefault("column_hits", []).append(dict(raw))

    phrase_rank = {_table_key(table): rank for rank, table in enumerate(phrase_tables, 1)}
    qdrant_by_key = {
        _table_key(table): dict(scores)
        for table, scores in arm_qdrant_scores.items()
    }
    hits_by_key = {
        _table_key(table): sorted(hits)
        for table, hits in arm_hits.items()
    }
    likelihood_by_key = {
        _table_key(table): score
        for table, score in likelihoods.items()
    }

    rrf_rows: list[dict[str, Any]] = []
    for table in sorted(rrf_scores, key=lambda name: -rrf_scores[name]):
        canonical = _canonical_table(table, lower_map)
        key = _table_key(canonical)
        row = dict(payload_by_key.get(key, {"table": canonical, "column_hits": []}))
        row.update({
            "table": canonical,
            "rrf_score": rrf_scores[table],
            "likelihood": likelihood_by_key.get(key),
            "arm_hits": hits_by_key.get(key, []),
            "phrase_rank": phrase_rank.get(key),
            "qdrant_scores": qdrant_by_key.get(key, {}),
        })
        rrf_rows.append(row)

    merged_extras = list(extra_tables)
    rrf_keys = {_table_key(row.get("table")) for row in rrf_rows}
    for key, payload in payload_by_key.items():
        if key not in rrf_keys:
            merged_extras.append(payload)

    return build_candidates(
        rrf_rows,
        origins=origins,
        extra_tables=merged_extras,
    )


def _merge_column_hits(candidate: SchemaCandidate, rows: Sequence[Any]) -> None:
    by_key = {_table_key(hit.column): hit for hit in candidate.column_hits}
    for row in rows:
        hit = column_hit_from(row)
        if hit is None:
            continue
        key = _table_key(hit.column)
        current = by_key.get(key)
        if current is None:
            by_key[key] = hit
            continue
        by_key[key] = current.model_copy(update={
            "role": current.role or hit.role,
            "datatype": current.datatype or hit.datatype,
            "aggregation": current.aggregation or hit.aggregation,
            "is_primary": current.is_primary or hit.is_primary,
            "is_foreign": current.is_foreign or hit.is_foreign,
            "semantic_label": current.semantic_label or hit.semantic_label,
        })
    candidate.column_hits = list(by_key.values())


def _normalize_mandatory_filters(
    rows: Sequence[Any],
    lower_map: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Make KB filter records state-safe and canonicalize any live table names."""
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in rows:
        if hasattr(raw, "model_dump"):
            item = dict(raw.model_dump())
        elif isinstance(raw, Mapping):
            item = dict(raw)
        else:
            continue
        sql_fragment = str(item.get("sql_fragment") or "").strip()
        if not sql_fragment:
            continue
        for field in ("primary_table", "filter_table", "join_table"):
            value = str(item.get(field) or "").strip()
            if value:
                item[field] = lower_map.get(value.lower(), value)
        key = (
            sql_fragment,
            str(item.get("primary_table") or "").lower(),
            str(item.get("join_table") or "").lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        normalized.append(item)
    return normalized


def _add_mandatory_join_candidates(
    mandatory_filters: Sequence[Mapping[str, Any]],
    candidates: list[SchemaCandidate],
    lower_map: Mapping[str, str],
) -> None:
    """Add validated mandatory join tables to the candidate window before grow."""
    by_key = {_table_key(candidate.table): candidate for candidate in candidates}
    for mandatory_filter in mandatory_filters:
        if not mandatory_filter.get("requires_join"):
            continue
        requested = str(mandatory_filter.get("join_table") or "").strip()
        canonical = lower_map.get(requested.lower()) if requested else None
        if not canonical:
            _log.warning(
                "[grounding] mandatory filter join table %r is not live/RBAC-usable",
                requested,
            )
            continue
        candidate = by_key.get(_table_key(canonical))
        if candidate is None:
            candidate = SchemaCandidate(
                table=canonical,
                origins=["mandatory_join"],
            )
            candidates.append(candidate)
            by_key[_table_key(canonical)] = candidate
        elif "mandatory_join" not in candidate.origins:
            candidate.origins.append("mandatory_join")


def _add_join_neighbor_candidates(
    neighbor_tables: Sequence[str],
    candidates: list[SchemaCandidate],
    lower_map: Mapping[str, str],
) -> None:
    """Add live/governed 1-hop tables so the solver can grow a join path."""
    by_key = {_table_key(candidate.table): candidate for candidate in candidates}
    for raw_name in neighbor_tables:
        requested = str(raw_name or "").strip()
        canonical = lower_map.get(requested.lower()) if requested else None
        if not canonical:
            continue
        key = _table_key(canonical)
        candidate = by_key.get(key)
        if candidate is None:
            candidate = SchemaCandidate(
                table=canonical,
                origins=["fk_neighbor"],
            )
            candidates.append(candidate)
            by_key[key] = candidate
        elif "fk_neighbor" not in candidate.origins:
            candidate.origins.append("fk_neighbor")


def _governed_neighbor_tables(
    governed_graph: Any,
    seed_tables: Sequence[str],
) -> list[str]:
    seed_keys = {_table_key(table) for table in seed_tables if table}
    if not seed_keys:
        return []
    names: list[str] = []
    graph = getattr(governed_graph, "graph", governed_graph)
    if graph is None or not hasattr(graph, "edges"):
        return []
    try:
        records = graph.edges(keys=True, data=True)
    except TypeError:
        try:
            records = ((u, v, "", data) for u, v, data in graph.edges(data=True))
        except Exception:
            return []
    for record in records:
        if len(record) == 4:
            left, right, _, data = record
        elif len(record) == 3:
            left, right, data = record
        else:
            continue
        payload = dict(data or {})
        left_name = str(payload.get("left_table") or left or "")
        right_name = str(payload.get("right_table") or right or "")
        left_key = _table_key(left_name)
        right_key = _table_key(right_name)
        if left_key in seed_keys and right_name:
            names.append(right_name)
        if right_key in seed_keys and left_name:
            names.append(left_name)
    return names


def _bind_filter_slots_to_single_precommit(
    slots: Sequence[RequirementSlot],
    candidates: Sequence[SchemaCandidate],
    hard_precommits: Sequence[str],
) -> None:
    """Resolve schema-blind filter guesses only when one hard table owns a match."""
    if len(hard_precommits) != 1:
        return
    table = hard_precommits[0]
    candidate = next(
        (
            item
            for item in candidates
            if _table_key(item.table) == _table_key(table)
        ),
        None,
    )
    if candidate is None or not candidate.column_hits:
        return
    context = {candidate.table: [hit.column for hit in candidate.column_hits]}
    for slot in slots:
        if slot.slot_type != "filter" or slot.table_hint or not slot.column_hint:
            continue
        matches = _resolve_filter_column_candidates(
            slot.column_hint,
            context,
            max_candidates=1,
        )
        if not matches:
            continue
        real_column, owner = matches[0]
        slot.column_hint = real_column
        slot.table_hint = owner


async def _tag_and_solve(
    *,
    slots: list[RequirementSlot],
    candidates: list[SchemaCandidate],
    hard_precommits: Sequence[str],
    join_index: _BootstrapJoinIndex,
    adapter: KBAdapter,
    company_code: str,
    connection_id: Any,
    catalog: QuerySchemaCatalog | None = None,
    resolved_commitments: dict | None = None,
    governed_graph: Any = None,
    live_fks: Sequence[Mapping[str, Any]] | None = None,
    available_tables: Sequence[str] | None = None,
    keep_disconnected_hard_precommits: bool = False,
    runtime_edges: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[SolveResult, list[dict[str, Any]]]:
    """Enrich retrieval/hint candidates, then solve. Never scroll FK-neighbor fillers."""
    tag_candidates(slots, candidates)
    result = solve_commitments(
        slots,
        candidates,
        hard_precommits,
        join_index,
        catalog=catalog,
        resolved_commitments=resolved_commitments,
        keep_disconnected_hard_precommits=keep_disconnected_hard_precommits,
    )
    fetched_rows: list[dict[str, Any]] = []

    hard_keys = {_table_key(table) for table in hard_precommits}
    missing_event_date = any(
        _is_coverage_fetch_candidate(candidate, hard_keys)
        and not has_business_time_column(candidate)
        for candidate in candidates
    )
    if (
        result.commitment_status == "success"
        and not _uncovered_needs_enrichment(result, hard_keys)
        and not missing_event_date
    ):
        return result, fetched_rows

    fetchable = [
        candidate
        for candidate in candidates
        if _is_coverage_fetch_candidate(candidate, hard_keys)
        and not has_business_time_column(candidate)
    ]
    tables = list(dict.fromkeys(
        candidate.table for candidate in fetchable if candidate.table
    ))
    if tables:
        try:
            rows = await adapter.get_columns(
                tables=tables,
                company_code=company_code,
                connection_id=connection_id,
            )
        except Exception as exc:
            _log.warning("[grounding] batched get_columns failed: %s", exc)
            rows = []
        normalized_rows = [dict(row) for row in rows if isinstance(row, Mapping)]
        fetched_rows.extend(normalized_rows)
        rows_by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in normalized_rows:
            table = str(row.get("table") or "")
            if table:
                rows_by_table[_table_key(table)].append(row)
        for candidate in fetchable:
            _merge_column_hits(
                candidate,
                rows_by_table.get(_table_key(candidate.table), []),
            )
        _bind_filter_slots_to_single_precommit(
            slots,
            candidates,
            hard_precommits,
        )
        tag_candidates(slots, candidates)
        join_index = _BootstrapJoinIndex(
            candidates,
            governed_graph,
            live_fks=live_fks or [],
            runtime_edges=runtime_edges or [],
            available_tables=available_tables or [c.table for c in candidates],
            catalog=catalog,
        )
        result = solve_commitments(
            slots,
            candidates,
            hard_precommits,
            join_index,
            catalog=catalog,
            resolved_commitments=resolved_commitments,
            keep_disconnected_hard_precommits=keep_disconnected_hard_precommits,
        )
    if _should_advise_leftovers(result):
        hits = await advise_slot_coverage(
            slots,
            candidates,
            result.uncovered_slot_ids,
        )
        if apply_advisory_coverage(
            candidates,
            hits,
            allowed_slot_ids=result.uncovered_slot_ids,
        ):
            result = solve_commitments(
                slots,
                candidates,
                hard_precommits,
                join_index,
                catalog=catalog,
                resolved_commitments=resolved_commitments,
                keep_disconnected_hard_precommits=keep_disconnected_hard_precommits,
            )
    return result, fetched_rows


def _should_advise_leftovers(result: SolveResult) -> bool:
    """True when an abstain still has leftover hard slots lite-LLM may recover."""
    if result.commitment_status != "abstain":
        return False
    leftover = set(result.uncovered_slot_ids)
    return any(
        slot.hardness == "hard"
        and slot.slot_id in leftover
        and not is_sql_derived_slot(slot)
        for slot in result.slots
    )


def _uncovered_needs_enrichment(
    result: SolveResult,
    hard_keys: set[str] | None = None,
) -> bool:
    """True when leftover hard slots might still be covered by unfetched columns.

    Time-range, time-grain, and duration leftovers keep fetching until a
    committed table has a temporal ``column:`` tag or the leftover is gone.
    ``is_sql_derived_slot`` alone must not skip that fetch.
    FK-neighbor fillers without columns do not keep enrichment open.
    """
    uncovered = set(result.uncovered_slot_ids)
    committed_temporal = committed_has_temporal_column_tag(result.candidates)
    for slot in result.slots:
        if slot.hardness != "hard" or slot.slot_id not in uncovered:
            continue
        if is_temporal_grow_slot(slot) and not committed_temporal:
            return True
        if is_sql_derived_slot(slot):
            continue
        if (
            slot.slot_type == "metric"
            and not is_count_metric(slot)
            and _window_has_unfetched_columns(result, hard_keys)
        ):
            return True
        return True
    return False


def _window_has_unfetched_columns(
    result: SolveResult,
    hard_keys: set[str] | None = None,
) -> bool:
    """True when a retrieval/hint candidate still has no column payload."""
    return any(
        _is_coverage_fetch_candidate(candidate, hard_keys)
        and not candidate.column_hits
        for candidate in result.candidates
    )


def _coerce_clarify_solve_result(result: SolveResult) -> SolveResult:
    """Stale checkpoints may still carry clarify; continue without schema interrupts."""
    if result.commitment_status != "clarify":
        return result
    _log.info(
        "[grounding] coercing clarify status (commitments=%d candidates=%d)",
        len(result.commitments),
        len(result.candidates),
    )
    if result.commitments:
        return result.model_copy(update={
            "commitment_status": "success",
            "clarify_options": [],
        })
    return result.model_copy(update={
        "commitment_status": "abstain",
        "clarify_options": [],
    })


def _slice_fingerprint(live: Mapping[str, Any]) -> str:
    material = json.dumps(live, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _column_types_from_candidates(
    candidates: Sequence[SchemaCandidate],
) -> dict[tuple[str, str], str]:
    """KB/retrieval column types for governed-edge checks without a live catalog."""
    types: dict[tuple[str, str], str] = {}
    for candidate in candidates:
        table_key = catalog_ident(candidate.table)
        for hit in candidate.column_hits:
            col_key = catalog_ident(hit.column)
            if table_key and col_key:
                types[(table_key, col_key)] = hit.datatype
    return types


def _refresh_committed_candidate_columns(
    catalog: QuerySchemaCatalog,
    candidates: Sequence[SchemaCandidate],
    commitments: Sequence[SchemaCommitment],
) -> None:
    """Refresh committed candidate columns from the live catalog.

    Membership is handled separately by dropping committed tables that no
    longer exist in the catalog. This function deliberately does not tag
    candidates, inspect slot coverage, or reject a missing metric, filter, or
    temporal column: those are SQL-generation hints, not catalog gates.
    """

    committed_keys = {
        catalog_ident(item.table) for item in commitments
    } | {
        alnum_ident(item.table) for item in commitments if alnum_ident(item.table)
    }
    committed_candidates = [
        candidate
        for candidate in candidates
        if catalog_ident(candidate.table) in committed_keys
        or alnum_ident(candidate.table) in committed_keys
    ]
    for candidate in committed_candidates:
        table = catalog.get_table(candidate.table)
        if table is None:
            # The committed table is removed by _drop_missing_catalog_tables
            # before this refresh. A stale candidate is simply not context.
            _log.warning(
                "[grounding] skipping stale committed candidate table=%s",
                candidate.table,
            )
            continue
        candidate.column_hits = [
            ColumnHit(
                column=column.name,
                role=column.role or "",
                datatype=column.data_type,
                aggregation=column.aggregation or "",
                is_primary=column.is_primary_key,
                semantic_label=column.semantic_label or "",
            )
            for column in table.columns.values()
        ]
        candidate.has_time_columns = any(
            (column.role or "").lower() == "temporal"
            or str(column.type_family).lower() in {"date", "datetime"}
            for column in table.columns.values()
        )


def _resolve_group_catalog_target(
    *,
    is_group_grounding: bool,
    tables: Sequence[str],
    table_owner_hint: dict[str, int],
    default_connection_id: int,
    default_langchain_db: Any,
) -> tuple[int, Any]:
    """For group chat, pin catalog/introspect to the single owning member when known.

    Fan-out may ground tables on a non-anchor connection while state.connection_id
    is still the group primary. Using the wrong langchain_db yields empty catalogs
    and SCHEMA_CATALOG_UNAVAILABLE even when that member works alone.
    """
    if not is_group_grounding or not tables:
        return int(default_connection_id or 0), default_langchain_db
    owners: list[int] = []
    for table in tables:
        oid = table_owner_hint.get(str(table or "").lower())
        if oid is None:
            continue
        try:
            owners.append(int(oid))
        except (TypeError, ValueError):
            continue
    unique = sorted(set(owners))
    if len(unique) != 1:
        return int(default_connection_id or 0), default_langchain_db
    owner = unique[0]
    member_db = get_langchain_db(owner)
    if member_db is None:
        _log.warning(
            "[grounding] group catalog owner connection_id=%s has no langchain_db; keeping default=%s",
            owner,
            default_connection_id,
        )
        return int(default_connection_id or 0), default_langchain_db
    if owner != int(default_connection_id or 0):
        _log.info(
            "[grounding] group catalog pinned connection_id=%s (was %s) tables=%s",
            owner,
            default_connection_id,
            list(tables)[:12],
        )
    return owner, member_db


def _drop_missing_catalog_tables(
    commitments: list[SchemaCommitment],
    committed_tables: list[str],
    missing: Sequence[str],
) -> None:
    """Remove tables the live catalog does not contain. Keep the rest."""
    missing_keys = {catalog_ident(table) for table in missing if table}
    if not missing_keys:
        return
    commitments[:] = [
        item
        for item in commitments
        if catalog_ident(item.table) not in missing_keys
    ]
    committed_tables[:] = [
        table
        for table in committed_tables
        if catalog_ident(table) not in missing_keys
    ]


def _group_join_runtime_edges(schema_card: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Map approved connection-group join edges into JoinCatalog runtime payloads."""
    edges: list[dict[str, Any]] = []
    for raw in approved_join_edges(schema_card if isinstance(schema_card, dict) else None):
        left = str(raw.get("from_table") or "").strip()
        right = str(raw.get("to_table") or "").strip()
        left_col = str(raw.get("from_field") or "").strip()
        right_col = str(raw.get("to_field") or "").strip()
        if not (left and right and left_col and right_col):
            continue
        edges.append({
            "left_table": left,
            "right_table": right,
            "left_columns": [left_col],
            "right_columns": [right_col],
            "join_sql": f"{left}.{left_col} = {right}.{right_col}",
        })
    return edges


def _join_conditions_from_group_edges(
    schema_card: Mapping[str, Any] | None,
    tables: Sequence[str],
) -> list[dict[str, str]]:
    """Project group join edges that touch the committed table set."""
    keys = {catalog_ident(table) for table in tables if table}
    if len(keys) < 2:
        return []
    out: list[dict[str, str]] = []
    for edge in _group_join_runtime_edges(schema_card):
        left = catalog_ident(edge["left_table"])
        right = catalog_ident(edge["right_table"])
        if left not in keys or right not in keys:
            continue
        out.append({
            "from_table": str(edge["left_table"]),
            "from_col": str(edge["left_columns"][0]),
            "to_table": str(edge["right_table"]),
            "to_col": str(edge["right_columns"][0]),
        })
    return out


async def _introspect_multi_owner_slice(
    *,
    tables: Sequence[str],
    table_owner_hint: dict[str, int],
    default_connection_id: int,
    default_langchain_db: Any,
) -> dict[str, Any]:
    """Merge per-connection introspect slices for Spice multi-member groups."""
    by_owner: dict[int, list[str]] = defaultdict(list)
    for table in tables:
        name = str(table or "").strip()
        if not name:
            continue
        owner = table_owner_hint.get(name.lower())
        try:
            owner_id = int(owner) if owner is not None else int(default_connection_id or 0)
        except (TypeError, ValueError):
            owner_id = int(default_connection_id or 0)
        by_owner[owner_id].append(name)

    merged: dict[str, Any] = {"columns": {}, "pks": {}, "unique": {}, "fks": []}
    for owner_id, owner_tables in by_owner.items():
        db = (
            default_langchain_db
            if owner_id == int(default_connection_id or 0)
            else get_langchain_db(owner_id)
        )
        if db is None:
            _log.warning(
                "[grounding] spice multi-owner introspect missing langchain_db connection_id=%s tables=%s",
                owner_id,
                owner_tables,
            )
            continue
        try:
            slice_part = await asyncio.wait_for(
                asyncio.to_thread(introspect_slice, db, owner_tables),
                timeout=NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            _log.warning(
                "[grounding] spice multi-owner introspect failed connection_id=%s: %s",
                owner_id,
                exc,
            )
            continue
        merged = merge_catalog_slices(merged, slice_part)
    return merged


def _prove_and_project(
    *,
    catalog: QuerySchemaCatalog | None,
    governed_graph: Any,
    approved_sql: Sequence[str],
    commitments: list[SchemaCommitment],
    candidates: Sequence[SchemaCandidate],
    committed_tables: list[str],
    column_types: Mapping[tuple[str, str], str],
    runtime_edges: Sequence[Mapping[str, Any]] | None = None,
    allow_federated_unproved: bool = False,
) -> tuple[JoinProofSet, dict[str, Any]]:
    join_catalog = build_join_catalog(
        catalog,
        governed_graph=governed_graph,
        approved_sql=approved_sql,
        commitments=commitments,
        column_types=column_types,
        runtime_edges=runtime_edges,
    )
    join_proofs = join_catalog.prove(
        list(committed_tables),
        commitments=commitments,
    )
    if join_proofs.status == "unproved_join" and len(committed_tables) >= 2:
        if allow_federated_unproved:
            # Spice polyglot: keep hard multi-table set; planner uses NL/group
            # join keys when local catalog cannot prove cross-engine edges.
            join_proofs = JoinProofSet(status="not_needed")
        else:
            keep = keep_connected_subject(committed_tables, join_catalog)
            keep_keys = {catalog_ident(table) for table in keep}
            commitments[:] = [
                item for item in commitments if catalog_ident(item.table) in keep_keys
            ]
            committed_tables[:] = [
                table for table in committed_tables if catalog_ident(table) in keep_keys
            ]
            join_proofs = join_catalog.prove(
                list(committed_tables),
                commitments=commitments,
            )
    return join_proofs, build_compatibility_projections(
        commitments,
        candidates,
        catalog,
        join_proofs,
    )


def _status_after_projection(
    join_proofs: JoinProofSet,
    tables: Sequence[str],
) -> str:
    """Tables that survived catalog drop are a usable cover, not an abstain."""
    if not tables:
        return "abstain"
    if join_proofs.status == "unproved_join":
        return "unproved_join"
    return "success"


_SAVED_RULE_TABLE_TOKEN_RE = re.compile(
    r"\b[a-z][a-z0-9_]*(?:_[a-z0-9_]+)+\b",
    re.IGNORECASE,
)


def _saved_feedback_table_hints(feedback_rules: Sequence[Any]) -> set[str]:
    """Lowercased table-like names referenced in admin-saved feedback rules."""
    hints: set[str] = set()
    for rule in feedback_rules or []:
        if isinstance(rule, dict):
            text = str(rule.get("text") or rule.get("rule_text") or "")
        else:
            text = str(rule or "")
        text = text.strip()
        if not text:
            continue
        for token in _SAVED_RULE_TABLE_TOKEN_RE.findall(text):
            hints.add(token.casefold())
        for token in re.findall(r"`([^`]+)`", text):
            hints.add(token.casefold())
    return hints


def _is_saved_feedback_table_hint(hint: str, feedback_rules: Sequence[Any]) -> bool:
    normalized = str(hint or "").strip().casefold()
    if not normalized:
        return False
    return normalized in _saved_feedback_table_hints(feedback_rules)


async def grounding_node(state: NLSQLState) -> dict:
    query         = state.get("query", "")
    intent        = state.get("structured_intent") or {}
    company_code  = state.get("company_code", "")
    connection_id = state.get("connection_id", "")
    hints         = state.get("hints") or {}
    if state.get("context_decision") == "replan_grounding" or state.get("gap_fill_instructions"):
        hints = build_reground_hints(state)
        _log.info(
            "[grounding] reground hints applied table_hints=%s",
            hints.get("table_hints"),
        )
    print(f"[GROUNDING ENTRY] query={query[:60]}")

    table_hints       = list(hints.get("table_hints") or [])
    exclude_tables    = list(hints.get("exclude_tables") or [])
    column_hints      = list(hints.get("column_hints") or [])
    # filter_hints come from two sources: feedback_node (matched against a prior
    # approved/corrected query) and structured_intent (extracted fresh by phase1
    # on every query, including first-time ones with no feedback history). Merged
    # for table/column-hint resolution below, where either source is a fine signal.
    #
    # Value grounding (Step 4b) deliberately uses phase1_filter_hints ALONE, not
    # this merged list — feedback_node's filter_hints come from a prior approved
    # SQL's structure (parsed WHERE-clause shape), not from this query's own intent
    # extraction, so correcting against them can point at the wrong query's filter.
    # structured_intent.filters is this query's own, freshly-extracted intent.
    phase1_filter_hints = list(intent.get("filters") or [])
    filter_hints      = list(hints.get("filter_hints") or []) + phase1_filter_hints
    feedback_examples = state.get("feedback_examples")  or []
    feedback_decision = state.get("feedback_decision")  or ""
    feedback_rules = list(state.get("feedback_rules") or [])
    resolved_commitments = dict(state.get("resolved_commitments") or {})

    # ── Glossary term injection ────────────────────────────────────────────
    # Schema-linked glossary tables are current-turn hard precommitments.
    # Unlinked mentioned names remain soft candidates only.
    glossary_hits: list[dict] = []
    if company_code:
        try:
            glossary_hits = await match_glossary_terms(company_code, query, limit=4)
        except Exception as e:
            _log.warning("[grounding] match_glossary_terms failed: %s", e)
            glossary_hits = []

    schema_linked_glossary_names: set[str] = set()
    soft_glossary_table_hints: list[str] = []
    for hit in glossary_hits:
        if hit.get("schema_linked"):
            related_table = hit.get("related_table")
            if related_table and related_table not in table_hints:
                table_hints.append(related_table)
            if related_table:
                schema_linked_glossary_names.add(str(related_table).lower())
            for col in hit.get("related_columns") or []:
                if col not in column_hints:
                    column_hints.append(col)
        else:
            table_hint = hit.get("mentioned_table_hint")
            if table_hint and table_hint not in soft_glossary_table_hints:
                soft_glossary_table_hints.append(table_hint)
            for col in hit.get("mentioned_column_hints") or []:
                if col not in column_hints:
                    column_hints.append(col)

    entities = [
        e for e in (intent.get("key_entities") or [])
        if e and isinstance(e, str) and e.lower() not in _STOP_ENTITIES
    ]

    # ── Build available_tables from langchain_db ──────────────────────────────
    conn_id_int  = int(connection_id) if str(connection_id).isdigit() else 0
    langchain_db = get_langchain_db(conn_id_int)

    group_schema_card = state.get("group_schema_card") or {}
    group_member_ids = list(state.get("group_member_connection_ids") or []) or member_connection_ids(
        group_schema_card if state.get("group_id") else None
    )
    is_group_grounding = bool(state.get("group_id") and group_member_ids)
    spice_federation = bool(
        is_group_grounding and _spice_group_federation_enabled()
    )

    _ground_msg = (
        f"Grounding across {len(group_member_ids)} sources…"
        if is_group_grounding
        else "Identifying relevant tables…"
    )
    await _emit("grounding_start", {
        "entities":    entities,
        "hint_tables": table_hints,
        "message":     _ground_msg,
    })

    slot_hints = {
        **hints,
        "table_hints": table_hints,
        "column_hints": column_hints,
    }
    slot_result = build_requirement_slots(
        intent,
        hints=slot_hints,
        glossary_hits=glossary_hits,
    )
    slots = slot_result.slots

    plan_constraints = build_plan_constraints(
        intent,
        state.get("intent_classification") or {},
    )

    available: list[str] = []
    table_owner_hint: dict[str, int] = {}  # lower table → preferred connection_id
    if langchain_db is not None:
        try:
            available = list(langchain_db.get_usable_table_names() or [])
            for t in available:
                table_owner_hint.setdefault(str(t).lower(), conn_id_int)
        except Exception as e:
            _log.warning("[grounding] usable_table_names failed: %s", e)

    if is_group_grounding:
        for mid in group_member_ids:
            mid_int = int(mid)
            member_db = get_langchain_db(mid_int)
            member_tables: list[str] = []
            if member_db is not None:
                try:
                    member_tables = list(member_db.get_usable_table_names() or [])
                except Exception as e:
                    _log.warning("[grounding] member usable_table_names failed connection_id=%s: %s", mid_int, e)
            if not member_tables:
                # Fall back to schema card table names for this member
                for m in group_schema_card.get("members") or []:
                    if int(m.get("connection_id") or 0) != mid_int:
                        continue
                    member_tables = list((m.get("tables") or {}).keys())
            for t in member_tables:
                name = str(t)
                if name not in available:
                    available.append(name)
                table_owner_hint.setdefault(name.lower(), mid_int)
        _log.info(
            "[grounding] group fan-out available_tables=%d members=%s",
            len(available),
            group_member_ids,
        )

    lower_map     = {t.lower(): t for t in available}
    normalized_map = {re.sub(r'[^a-z0-9]', '', t.lower()): t for t in available}
    exclude_lower = {t.lower() for t in exclude_tables}

    # ── Step 1: validated current-turn hard precommitments ───────────────────
    # key_entities are concepts and never become table seeds here.
    hard_precommits: list[str] = []
    origins_by_table: dict[str, list[str]] = defaultdict(list)
    extra_candidate_rows: list[dict[str, Any]] = []

    def _record_origin(table: str, origin: str) -> None:
        if origin not in origins_by_table[table]:
            origins_by_table[table].append(origin)

    # Phase4 classified re-ground: tables the user already named must be hard seeds.
    for forced in state.get("force_grounding_tables") or []:
        actual = lower_map.get(str(forced).lower()) if lower_map else None
        if actual and actual not in hard_precommits and actual.lower() not in exclude_lower:
            hard_precommits.append(actual)
            _record_origin(actual, "phase4_force_reground")
            _log.info("[grounding] force_grounding_tables seeded %r", actual)

    # Literal query tokens matching live tables remain hard precommitments.
    query_tokens = re.findall(r'\b[a-zA-Z0-9_]+\b', query)
    for token in query_tokens:
        if lower_map:
            actual = lower_map.get(token.lower())
            if not actual:
                norm_token = re.sub(r'[^a-z0-9]', '', token.lower())
                actual = normalized_map.get(norm_token)
            if actual and actual not in hard_precommits and token.lower() not in exclude_lower:
                hard_precommits.append(actual)
                _record_origin(actual, "query_token")
                _log.info("[grounding] Query token %r matched table %r exactly/normalized", token, actual)

    fuzzy_resolved_count: int = 0
    fuzzy_resolved_tables: list[str] = []
    fuzzy_match_log: list[dict] = []  # Track fuzzy resolution for debug output
    for hint_t in table_hints:
        actual = None
        if lower_map:
            actual = lower_map.get(hint_t.lower())
            if not actual:
                # Hint came from user-written feedback rule — may not match exact DB name.
                # Try fuzzy match first (fast, deterministic), then semantic search (slow, LLM-based).
                fuzzy_matches = _fuzzy_match(hint_t, lower_map, threshold=0.85)

                if len(fuzzy_matches) == 1:
                    # Unambiguous fuzzy match — auto-resolve, no semantic call needed.
                    actual = fuzzy_matches[0]
                    fuzzy_resolved_count += 1
                    fuzzy_resolved_tables.append(actual)
                    ratio = difflib.SequenceMatcher(None, hint_t.lower(), actual.lower()).ratio()
                    fuzzy_match_log.append({
                        "hint": hint_t,
                        "matched_table": actual,
                        "match_ratio": round(ratio, 4),
                        "status": "auto-resolved",
                        "semantic_search_skipped": True,
                    })
                    _log.info(
                        "[grounding] hint=%r auto-resolved via fuzzy match to %r (ratio=%.4f)",
                        hint_t, actual, ratio,
                    )
                elif len(fuzzy_matches) > 1:
                    if _is_saved_feedback_table_hint(hint_t, feedback_rules):
                        _log.info(
                            "[grounding] stale hint=%r ambiguous fuzzy matches=%s",
                            hint_t, fuzzy_matches,
                        )
                        await _emit(
                            "grounding_stale_hint",
                            {"hint_table": hint_t, "candidates": fuzzy_matches},
                        )
                        return {
                            "grounded_tables": [], "join_conditions": [], "column_context": {},
                            "available_tables": available, "transformed_queries": {},
                            "stale_hint": {"hint_table": hint_t, "candidates": fuzzy_matches},
                            "grounding_conflict": None,
                            **_empty_commitment_payload(
                                slots,
                                plan_constraints,
                                status="clarify",
                            ),
                        }
                    _log.info(
                        "[grounding] ignoring non-feedback hint=%r with ambiguous fuzzy matches=%s",
                        hint_t, fuzzy_matches,
                    )
                    continue
                else:
                    # No fuzzy match — fall back to KB semantic search.
                    try:
                        similar    = await KBAdapter().get_tables(query=hint_t, company_code=company_code, connection_id=connection_id, top_k=5)
                        candidates = [c["table"] for c in similar if c.get("table") and lower_map.get(c["table"].lower())]
                    except Exception:
                        similar = []
                        candidates = []

                    if len(candidates) == 1:
                        # Unambiguous semantic match — auto-resolve.
                        actual = lower_map.get(candidates[0].lower())
                        _log.info("[grounding] hint=%r auto-resolved via semantic search to %r", hint_t, actual)
                    else:
                        if _is_saved_feedback_table_hint(hint_t, feedback_rules):
                            _log.info(
                                "[grounding] stale hint=%r candidates=%s (early exit)",
                                hint_t, candidates,
                            )
                            await _emit("grounding_stale_hint", {
                                "hint_table": hint_t, "candidates": candidates,
                            })
                            return {
                                "grounded_tables": [], "join_conditions": [], "column_context": {},
                                "available_tables": available, "transformed_queries": {},
                                "stale_hint": {"hint_table": hint_t, "candidates": candidates},
                                "grounding_conflict": None,
                                **_empty_commitment_payload(
                                    slots,
                                    plan_constraints,
                                    status="clarify",
                                ),
                            }
                        _log.info(
                            "[grounding] ignoring unresolved non-feedback hint=%r candidates=%s",
                            hint_t, candidates,
                        )
                        continue
            if actual:
                if actual not in hard_precommits:
                    hard_precommits.append(actual)
                origin = (
                    "glossary"
                    if hint_t.lower() in schema_linked_glossary_names
                    else "table_hint"
                )
                _record_origin(actual, origin)
        else:
            _log.info("[grounding] cannot validate table hint %r without live schema", hint_t)

    # Unlinked glossary mentions are recall hints, never hard membership.
    for hint_t in soft_glossary_table_hints:
        matches = _fuzzy_match(hint_t, lower_map, threshold=0.85) if lower_map else []
        if len(matches) == 1:
            actual = matches[0]
            extra_candidate_rows.append({"table": actual})
            _record_origin(actual, "retrieval")

    print(
        f"[grounding-debug] after hard precommit validation: "
        f"tables={hard_precommits} (count={len(hard_precommits)}, "
        f"fuzzy_resolved={fuzzy_resolved_count})"
    )
    _gs_after_hints = list(hard_precommits)

    # ── Step 1b: soft candidates from approved feedback SQL / prior turn ─────
    # Feedback SQL remains a soft candidate even beside current-turn hard hints.
    # Skip only when feedback explicitly did not match this query.
    approved_sql: list[str] = []
    if feedback_decision not in ("no_match",):
        for ex in feedback_examples:
            sql = ex.get("sql", "")
            if not sql:
                continue
            # Skip low-confidence examples — retrieval score below threshold means the
            # feedback SQL is topically unrelated; injecting its tables pollutes grounding.
            if ex.get("score", 1.0) < 0.70:
                _log.info("[grounding] skipping soft-seed (score=%.3f < 0.70): %r", ex.get("score", 0.0), ex.get("question", "")[:60])
                continue
            approved_sql.append(sql)
            for t in _real_tables_from_sql(sql):
                actual = lower_map.get(t.lower()) if lower_map else None
                if actual and t.lower() not in exclude_lower:
                    extra_candidate_rows.append({"table": actual})
                    _record_origin(actual, "feedback_sql")

    for prior in state.get("grounded_tables") or []:
        actual = lower_map.get(str(prior).lower()) if lower_map else None
        if actual and actual.lower() not in exclude_lower:
            extra_candidate_rows.append({"table": actual})
            _record_origin(actual, "prior_entity")

    if state.get("follow_up_type") in {"refine", "extend", "repeat"}:
        for entity in entities:
            actual = lower_map.get(entity.lower()) if lower_map else None
            if not actual:
                actual = normalized_map.get(re.sub(r"[^a-z0-9]", "", entity.lower()))
            if actual and actual.lower() not in exclude_lower:
                extra_candidate_rows.append({"table": actual})
                _record_origin(actual, "prior_entity")

    for table in hard_precommits:
        extra_candidate_rows.append({"table": table})

    _gs_after_softseeds = list(dict.fromkeys(
        hard_precommits + [str(row.get("table") or "") for row in extra_candidate_rows]
    ))
    print(
        f"[grounding-debug] candidate seeds={_gs_after_softseeds} "
        f"(hard={len(hard_precommits)})"
    )

    # ── Auto-extract column names from filter_hints ───────────────────────────
    # Covers cases where feedback set filter_hints but not column_hints.
    # Skips generic column names that exist in dozens of tables.
    if filter_hints:
        existing_col_lower = {c.lower() for c in column_hints}
        for fh in filter_hints:
            m = _FILTER_COL_RE.match(fh.strip())
            if m:
                col = m.group(1)
                if (
                    col.lower() not in _GENERIC_FILTER_COLS
                    and col.lower() not in existing_col_lower
                    and len(col) > 4
                ):
                    column_hints = list(column_hints) + [col]
                    existing_col_lower.add(col.lower())

    slot_hints = {
        **hints,
        "table_hints": table_hints,
        "column_hints": column_hints,
    }
    slot_result = build_requirement_slots(
        intent,
        hints=slot_hints,
        glossary_hits=glossary_hits,
    )
    slots = slot_result.slots

    for dimension_hint in dimension_column_hints(slots):
        if dimension_hint not in column_hints:
            column_hints.append(dimension_hint)
    slot_hints["column_hints"] = column_hints

    runtime_metric_binding = dict(state.get("runtime_metric_binding") or {})
    runtime_dimension_bindings = [
        dict(binding)
        for binding in (state.get("runtime_dimension_bindings") or [])
        if isinstance(binding, Mapping)
    ]

    def _apply_runtime_metric_binding() -> None:
        if not runtime_metric_binding:
            return
        decision = bind_metric_definitions(slots, [runtime_metric_binding], available)
        for slot_id, binding in decision.bindings.items():
            slot = next((item for item in slots if item.slot_id == slot_id), None)
            if slot is not None:
                slot.binding_authority = "user_clarification"
            table = str(binding.get("table") or "")
            column = str(binding.get("column") or "")
            if not table or not column or table.lower() in exclude_lower:
                continue
            if table not in hard_precommits:
                hard_precommits.append(table)
            _record_origin(table, "metric_definition")
            extra_candidate_rows.append({
                "table": table,
                "business_purpose": (
                    f"{binding.get('metric_name') or 'metric'} for "
                    f"{' '.join(entities) if entities else table}"
                ),
                "column_hits": [{
                    "column": column,
                    "role": "metric",
                    "aggregation": str(binding.get("aggregation") or ""),
                    "semantic_label": str(binding.get("metric_name") or ""),
                }],
            })

    _apply_runtime_metric_binding()

    def _apply_runtime_dimension_bindings() -> None:
        dimension_slots = [slot for slot in slots if slot.slot_type == "dimension"]
        for binding in runtime_dimension_bindings:
            dimension_name = re.sub(
                r"[^a-z0-9]+",
                "_",
                str(binding.get("dimension_name") or "").lower(),
            ).strip("_")
            matching_slots = [
                slot for slot in dimension_slots
                if slot.normalized == dimension_name
            ]
            if not matching_slots and len(dimension_slots) == 1:
                matching_slots = dimension_slots
            table = str(binding.get("table") or "")
            column = str(binding.get("column") or "")
            if not matching_slots or not table or not column or table.lower() in exclude_lower:
                continue
            for slot in matching_slots:
                slot.table_hint = table
                slot.column_hint = column
                slot.binding_authority = "user_clarification"
            if table not in hard_precommits:
                hard_precommits.append(table)
            _record_origin(table, "query_token")
            extra_candidate_rows.append({
                "table": table,
                "column_hits": [{
                    "column": column,
                    "role": "dimension",
                    "semantic_label": str(binding.get("dimension_name") or column),
                }],
            })

    _apply_runtime_dimension_bindings()

    # ── Step 2: RRF semantic search ───────────────────────────────────────────
    # Three genuinely orthogonal Qdrant search angles:
    #
    #   A. table_phrase → get_tables()
    #      Business purpose / table-level embedding space. The LLM-transformed phrase
    #      already encodes entity semantics in the right form for KB table embeddings,
    #      so per-entity searches are redundant (and noisy — correlated queries amplify
    #      noise without improving recall).
    #
    #   B. column_phrase → get_columns_by_query()
    #      Data model / column-level embedding space. Orthogonal to A: a table whose
    #      description is generic will still have specific, well-named columns that rank
    #      high here (e.g. `invoice_date`, `sales_rep_id`).
    #
    #   C. per column_hint → get_columns_by_query()
    #      Explicit column name from user/feedback — highest confidence signal of all.
    #      Directly finds the table owning that column.
    #
    # Results are fused via Reciprocal Rank Fusion (RRF). A table corroborated by
    # multiple independent angles accumulates score; noise appearing in only one search
    # at a low rank contributes negligibly.
    transformed_queries: dict = {}
    rrf_scores: dict[str, float] = {}
    arm_hits:   dict[str, set[str]] = {}   # table → set of arm names that returned it
    schema_exact_tables: list[str] = []
    phrase_tables: list[str] = []
    col_phrase_tbls: list[str] = []
    _arm_qdrant_scores: dict[str, dict[str, float]] = {}
    _retrieved_table_rows: list[dict[str, Any]] = []
    _retrieved_column_rows: list[dict[str, Any]] = []
    metric_binding_conflicts: list[dict[str, Any]] = []
    cruft_excluded_tables: list[str] = []
    adapter = KBAdapter()

    if company_code:
        try:
            transformed_queries = await transform_query_for_retrieval(
                query, record_types=["table", "column", "metric"]
            )
        except Exception as e:
            _log.warning("[grounding] transform_query_for_retrieval failed: %s", e)
            transformed_queries = {}

        table_phrase  = transformed_queries.get("table")  or query
        column_phrase = transformed_queries.get("column") or query

        # Members whose KB read failed during grounding. Reported on the
        # state so the answer can say it covers only the members that
        # responded.
        _partial_kb_sources: list[dict] = []

        engine_by_conn = {
            int(m.get("connection_id")): m.get("engine")
            for m in (group_schema_card.get("members") or [])
            if m.get("connection_id") is not None
        }

        async def _fanout_kb(call_name: str, **kwargs) -> list[dict]:
            """Run a KBAdapter method across all group members (or single connection)."""
            method = getattr(adapter, call_name)
            targets = group_member_ids if is_group_grounding else [conn_id_int]
            if not targets:
                targets = [conn_id_int]

            # A member whose KB read failed must be remembered: the answer
            # then covers only the members that responded, and saying so is
            # the difference between a partial answer and a wrong one.
            failed_members: list[dict] = []

            async def _one(mid: int):
                try:
                    rows = await method(connection_id=mid, **kwargs)
                    return tag_kb_rows(
                        rows or [],
                        connection_id=int(mid),
                        engine=engine_by_conn.get(int(mid)),
                    )
                except Exception as exc:
                    _log.warning(
                        "[grounding] fan-out %s failed connection_id=%s: %s",
                        call_name,
                        mid,
                        exc,
                    )
                    failed_members.append(
                        {"connection_id": int(mid), "error": str(exc)[:200]}
                    )
                    return []

            lists = await asyncio.gather(*[_one(int(mid)) for mid in targets])
            if failed_members:
                _partial_kb_sources.extend(failed_members)
            return merge_scored_rows(lists)

        def _resolve_tables(rows: list[dict]) -> list[str]:
            """Map raw Qdrant table rows to validated DB names, preserving rank order."""
            return [
                lower_map[r["table"].lower()]
                for r in rows
                if r.get("table")
                and r["table"].lower() in lower_map
                and r["table"].lower() not in exclude_lower
            ]

        def _resolve_col_tables(rows: list[dict]) -> list[str]:
            """Map raw Qdrant column rows to parent table names (deduped, rank order)."""
            return list(dict.fromkeys(
                lower_map[c["table"].lower()]
                for c in rows
                if c.get("table")
                and c["table"].lower() in lower_map
                and c["table"].lower() not in exclude_lower
            ))

        async def _search_table_phrase() -> tuple[list[str], list[dict], list[dict]]:
            """Return ranked names, score trace, and gated payload rows."""
            try:
                rows = await _fanout_kb(
                    "get_tables",
                    query=table_phrase,
                    company_code=company_code,
                    top_k=15,
                )
                rows, cruft_dropped = filter_cruft_kb_rows(rows)
                if cruft_dropped:
                    cruft_excluded_tables.extend(cruft_dropped)
                    _log.info(
                        "[grounding] Phase 5 excluded cruft tables from table_phrase: %s",
                        cruft_dropped,
                    )
                # Preserve pre-gate rows for score tracing, then gate for RRF pool
                raw_trace = [
                    {"table": r.get("table", ""), "qdrant_score": round(float(r.get("score") or 0.0), 6)}
                    for r in rows if r.get("table")
                ]
                gated = _score_gate(rows)
                return _resolve_tables(gated), raw_trace, [dict(row) for row in gated]
            except Exception as e:
                _log.warning("[grounding] _search_table_phrase failed: %s", e)
                return [], [], []

        async def _search_column_phrase() -> tuple[list[str], list[dict], list[dict]]:
            """Return ranked owner tables, score trace, and gated column rows."""
            try:
                col_rows = await _fanout_kb(
                    "get_columns_by_query",
                    query=column_phrase,
                    company_code=company_code,
                    top_k=15,
                )
                # Collapse columns → tables for trace (keep highest score per table)
                seen: dict[str, float] = {}
                for r in col_rows:
                    tbl = r.get("table", "")
                    sc = float(r.get("score") or 0.0)
                    if tbl and sc > seen.get(tbl, -1.0):
                        seen[tbl] = sc
                raw_trace = [
                    {"table": t, "qdrant_score": round(sc, 6)}
                    for t, sc in sorted(seen.items(), key=lambda x: -x[1])
                ]
                gated = _score_gate(col_rows)
                return _resolve_col_tables(gated), raw_trace, [dict(row) for row in gated]
            except Exception as e:
                _log.warning("[grounding] _search_column_phrase failed: %s", e)
                return [], [], []

        async def _search_metric_definitions() -> list[dict[str, Any]]:
            if not any(slot.slot_type == "metric" for slot in slots):
                return []
            try:
                rows = await _fanout_kb(
                    "get_metrics",
                    query=query,
                    company_code=company_code,
                    tables=available,
                    top_k=15,
                    transformed_queries=transformed_queries,
                )
                return [dict(row) for row in rows if isinstance(row, Mapping)]
            except Exception as exc:
                _log.warning("[grounding] approved metric retrieval failed: %s", exc)
                return []

        # ── Split column_hints: exact KB lookup vs semantic fallback ─────────
        # Hints that are real column names are resolved via a Qdrant payload-filter
        # scroll (no embedding, deterministic). Hints that don't match any KB column
        # fall back to semantic search with a tighter top_k.
        _hint_lower_map: dict[str, str] = {h.lower(): h for h in column_hints}
        _blocked: frozenset[str] = _STOP_ENTITIES | _GENERIC_FILTER_COLS

        exact_rows = await _fanout_kb(
            "get_columns_by_exact_name",
            column_names=[h for h in column_hints if h.lower() not in _blocked],
            company_code=company_code,
        )
        # Group exact results: original_hint_lower → list[table]
        _exact_matched_lowers: set[str] = set()
        exact_col_hits: dict[str, list[str]] = {}
        for row in exact_rows:
            col_lower = (row["column"] or "").lower()
            orig_hint = _hint_lower_map.get(col_lower)
            if not orig_hint:
                continue
            tbl = _resolve_col_tables([row])
            if tbl:
                exact_col_hits.setdefault(orig_hint, [])
                for t in tbl:
                    if t not in exact_col_hits[orig_hint]:
                        exact_col_hits[orig_hint].append(t)
                _exact_matched_lowers.add(col_lower)

        # Drop exact hits that matched too many tables (ambiguous column name)
        exact_col_hits = {
            h: tbls for h, tbls in exact_col_hits.items()
            if len(tbls) <= _MAX_EXACT_COL_TABLES
        }
        _exact_matched_lowers = {h.lower() for h in exact_col_hits}

        # Hints not resolved exactly fall back to semantic search
        semantic_hints = [
            h for h in column_hints
            if h.lower() not in _exact_matched_lowers and h.lower() not in _blocked
        ]

        async def _search_column_hint(
            col: str,
        ) -> tuple[str, list[str], list[dict], list[dict]]:
            """Return hint, ranked owners, score trace, and gated column rows."""
            try:
                col_rows = await adapter.get_columns_by_query(
                    query=col,
                    company_code=company_code,
                    connection_id=connection_id,
                    top_k=3,
                )
                seen: dict[str, float] = {}
                for r in col_rows:
                    tbl = r.get("table", "")
                    sc = float(r.get("score") or 0.0)
                    if tbl and sc > seen.get(tbl, -1.0):
                        seen[tbl] = sc
                raw_trace = [
                    {"table": t, "qdrant_score": round(sc, 6)}
                    for t, sc in sorted(seen.items(), key=lambda x: -x[1])
                ]
                gated = _score_gate(col_rows)
                return col, _resolve_col_tables(gated), raw_trace, [
                    dict(row) for row in gated
                ]
            except Exception as e:
                _log.warning("[grounding] get_columns_by_query for col_hint %r failed: %s", col, e)
                return col, [], [], []

        gather_tasks = (
            [_search_table_phrase()]
            + [_search_column_phrase()]
            + [_search_metric_definitions()]
            + [_search_column_hint(c) for c in semantic_hints]
        )
        all_results         = await asyncio.gather(*gather_tasks)
        phrase_tables, _raw_table_phrase, _table_payload = all_results[0]
        col_phrase_tbls, _raw_col_phrase, _column_payload = all_results[1]
        approved_metric_rows = all_results[2]
        col_hint_results = all_results[3:]
        _retrieved_table_rows.extend(_table_payload)
        _retrieved_column_rows.extend(_column_payload)
        _retrieved_column_rows.extend(
            dict(row)
            for row in exact_rows
            if isinstance(row, Mapping)
            and str(row.get("column") or "").lower() in _exact_matched_lowers
        )

        metric_binding = bind_metric_definitions(slots, approved_metric_rows, available)
        metric_binding_conflicts = metric_binding.conflicts
        for binding in metric_binding.bindings.values():
            table = str(binding.get("table") or "")
            column = str(binding.get("column") or "")
            if not table or table.lower() in exclude_lower:
                continue
            if table not in hard_precommits:
                hard_precommits.append(table)
            _record_origin(table, "metric_definition")
            extra_candidate_rows.append({
                "table": table,
                "column_hits": [{
                    "column": column,
                    "role": "metric",
                    "aggregation": str(binding.get("aggregation") or ""),
                    "semantic_label": str(binding.get("metric_name") or ""),
                }],
            })
        if metric_binding.conflicts:
            _log.warning(
                "[grounding] conflicting approved metric definitions: %s",
                metric_binding.conflicts,
            )

        # ── Per-table arm Qdrant score index (for trace) ─────────────────────
        # Maps table → {arm_name → qdrant_score} so we can report the raw dense+BM25
        # fused score from each retrieval arm alongside the combined RRF score.
        for row in _raw_table_phrase:
            _arm_qdrant_scores.setdefault(row["table"], {})["table_phrase"] = row["qdrant_score"]
        for row in _raw_col_phrase:
            _arm_qdrant_scores.setdefault(row["table"], {})["column_phrase"] = row["qdrant_score"]

        # ── RRF fusion ────────────────────────────────────────────────────────
        _rrf_add(rrf_scores, phrase_tables,   _RRF_W_TABLE_PHRASE)
        for t in phrase_tables:
            arm_hits.setdefault(t, set()).add("table_phrase")

        _rrf_add(rrf_scores, col_phrase_tbls, _RRF_W_COLUMN_PHRASE)
        for t in col_phrase_tbls:
            arm_hits.setdefault(t, set()).add("column_phrase")

        col_hint_combined = []
        for col_name, hint_tables, raw_hint_trace, hint_payload in col_hint_results:
            _rrf_add(rrf_scores, hint_tables, _RRF_W_COLUMN_HINT)
            for t in hint_tables:
                arm_hits.setdefault(t, set()).add(f"col_hint:{col_name}")
            col_hint_combined.extend(hint_tables)
            _retrieved_column_rows.extend(hint_payload)
            for row in raw_hint_trace:
                _arm_qdrant_scores.setdefault(row["table"], {})[f"col_hint:{col_name}"] = row["qdrant_score"]

        # ── Inject exact-matched tables into RRF pool ─────────────────────────
        # Treated as rank-1 column_hint hits — highest confidence, no fan-out.
        schema_exact_tables: list[str] = []
        for hint, tbls in exact_col_hits.items():
            arm_name = f"schema_exact:{hint}"
            for t in tbls:
                if t not in schema_exact_tables:
                    schema_exact_tables.append(t)
                arm_hits.setdefault(t, set()).add(arm_name)
                rrf_scores[t] = rrf_scores.get(t, 0.0) + _RRF_W_COLUMN_HINT / (_RRF_K + 1)
                _arm_qdrant_scores.setdefault(t, {})[arm_name] = 1.0  # exact match = perfect score
        print(
            f"[grounding-debug] col_hint split: exact={list(exact_col_hits.keys())} "
            f"semantic_fallback={semantic_hints} "
            f"schema_exact_tables={schema_exact_tables}"
        )

        all_semantic_tables: set[str] = set(rrf_scores.keys())

        # Track individual semantic search arm results for debug
        _semantic_arms = {
            "table_phrase": phrase_tables,
            "column_phrase": col_phrase_tbls,
            "column_hints_semantic": col_hint_combined,
            "column_hints_exact": schema_exact_tables,
            "approved_metrics": [
                {
                    "metric_name": row.get("metric_name"),
                    "table": row.get("table"),
                    "column": row.get("column"),
                }
                for row in approved_metric_rows
            ],
            "rrf_merged": list(sorted(rrf_scores.keys(), key=lambda t: -rrf_scores[t])),
        }

        print(
            f"[grounding-debug] RRF: phrase={len(phrase_tables)} "
            f"col_phrase={len(col_phrase_tbls)} "
            f"col_hints_semantic={[len(t) for _, t, _, _ in col_hint_results]} "
            f"col_hints_exact={len(schema_exact_tables)} "
            f"unique_candidates={len(all_semantic_tables)}"
        )

        _gs_after_semantic = list(dict.fromkeys(
            hard_precommits
            + sorted(rrf_scores, key=lambda table: -rrf_scores[table])
        ))

    # ── Candidate construction + commitment solve ────────────────────────────
    # Likelihood is retained only as a try-order signal. Its selected/ceiling
    # output never grants membership.
    _likelihoods: dict[str, float] = {}
    if rrf_scores and ENABLE_LIKELIHOOD_GROUNDING:
        try:
            _, _, _likelihoods = select_tables_by_likelihood(
                rrf_scores,
                hard_priors=[],
                hard_semantic=[],
                complexity=intent.get("complexity") or "simple",
            )
        except Exception as exc:
            _log.warning("[grounding] likelihood calculation failed: %s", exc)

    candidates = _merge_candidate_rows(
        rrf_scores=rrf_scores,
        likelihoods=_likelihoods,
        arm_hits=arm_hits,
        arm_qdrant_scores=_arm_qdrant_scores,
        phrase_tables=phrase_tables,
        table_rows=_retrieved_table_rows,
        column_rows=_retrieved_column_rows,
        origins=origins_by_table,
        extra_tables=extra_candidate_rows,
        lower_map=lower_map,
    )
    candidates, cruft_from_candidates = filter_cruft_candidates(candidates)
    if cruft_from_candidates:
        cruft_excluded_tables.extend(cruft_from_candidates)
    cruft_excluded_tables = list(dict.fromkeys(t for t in cruft_excluded_tables if t))
    if cruft_excluded_tables:
        _log.info(
            "[grounding] Phase 5 excluded cruft candidates: %s",
            cruft_excluded_tables,
        )

    governed_graph = None
    if company_code and conn_id_int:
        try:
            governed_graph = await load_governed_graph(company_code, conn_id_int)
        except Exception as exc:
            _log.warning("[grounding] governed graph load failed: %s", exc)
    live_fks: list[Any] = []
    candidate_catalog: QuerySchemaCatalog | None = None
    candidate_tables = [candidate.table for candidate in candidates if candidate.table]
    neighbor_tables: list[str] = []
    if langchain_db is not None and candidate_tables:
        try:
            neighbor_tables.extend(await asyncio.wait_for(
                asyncio.to_thread(
                    discover_fk_neighbors,
                    langchain_db,
                    candidate_tables,
                ),
                timeout=NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
            ))
        except asyncio.TimeoutError:
            _log.warning(
                "[grounding] FK neighbor discovery timed out after %.1fs",
                NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            _log.warning("[grounding] FK neighbor discovery failed: %s", exc)
    neighbor_tables.extend(_governed_neighbor_tables(governed_graph, candidate_tables))
    _add_join_neighbor_candidates(neighbor_tables, candidates, lower_map)
    candidate_tables = [candidate.table for candidate in candidates if candidate.table]
    candidate_slice: dict[str, Any] = {"columns": {}, "pks": {}, "unique": {}, "fks": []}
    candidate_catalog = None
    live_fks: list[Any] = []
    catalog_conn_id, catalog_db = _resolve_group_catalog_target(
        is_group_grounding=is_group_grounding,
        tables=candidate_tables,
        table_owner_hint=table_owner_hint,
        default_connection_id=conn_id_int,
        default_langchain_db=langchain_db,
    )
    if catalog_db is not None and candidate_tables:
        try:
            candidate_slice = await asyncio.wait_for(
                asyncio.to_thread(
                    introspect_slice,
                    catalog_db,
                    candidate_tables,
                ),
                timeout=NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
            )
            live_fks = list(candidate_slice.get("fks") or [])
            try:
                candidate_catalog = build_query_schema_catalog(
                    candidate_tables,
                    live=candidate_slice,
                    company_code=company_code,
                    connection_id=int(catalog_conn_id or 0),
                )
            except Exception as exc:
                _log.warning(
                    "[grounding] candidate-window catalog build failed: %s", exc
                )
                candidate_catalog = None
        except asyncio.TimeoutError:
            _log.warning(
                "[grounding] candidate-window introspection timed out after %.1fs",
                NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            _log.warning("[grounding] candidate-window FK introspect failed: %s", exc)
    missing_candidate_tables = [
        table
        for table in candidate_tables
        if candidate_catalog is None or not candidate_catalog.has_table(table)
    ]
    if missing_candidate_tables:
        try:
            window_fallback = await load_published_catalog_fallback(
                company_code=company_code,
                connection_id=catalog_conn_id,
                tables=missing_candidate_tables,
                available_tables=available,
                expected_schema_fingerprint=str(
                    state.get("schema_fingerprint") or ""
                ),
            )
        except Exception as exc:
            _log.warning(
                "[grounding] candidate-window published catalog fallback failed: %s",
                exc,
            )
        else:
            if window_fallback.usable:
                candidate_slice = merge_catalog_slices(
                    candidate_slice,
                    window_fallback.live_slice,
                )
                live_fks = list(candidate_slice.get("fks") or [])
                try:
                    candidate_catalog = build_query_schema_catalog(
                        candidate_tables,
                        live=candidate_slice,
                        company_code=company_code,
                        connection_id=int(catalog_conn_id or 0),
                    )
                    _log.info(
                        "[grounding] candidate-window catalog fallback run=%s tables=%s",
                        window_fallback.run_id,
                        missing_candidate_tables,
                    )
                except Exception as exc:
                    _log.warning(
                        "[grounding] candidate-window fallback catalog build failed: %s",
                        exc,
                    )
    group_runtime_edges = (
        _group_join_runtime_edges(group_schema_card) if spice_federation else []
    )
    join_index = _BootstrapJoinIndex(
        candidates,
        governed_graph,
        live_fks=live_fks,
        runtime_edges=group_runtime_edges,
        available_tables=candidate_tables,
        catalog=candidate_catalog,
    )
    solve_result, lazy_kb_columns = await _tag_and_solve(
        slots=slots,
        candidates=candidates,
        hard_precommits=hard_precommits,
        join_index=join_index,
        adapter=adapter,
        company_code=company_code,
        connection_id=connection_id,
        catalog=candidate_catalog,
        resolved_commitments=resolved_commitments,
        governed_graph=governed_graph,
        live_fks=live_fks,
        available_tables=candidate_tables,
        keep_disconnected_hard_precommits=spice_federation,
        runtime_edges=group_runtime_edges,
    )

    schema_explorer_trace: dict[str, Any] = {
        "mode": schema_explorer_mode(),
        "triggered": False,
    }
    runtime_edges: list[dict[str, Any]] = list(group_runtime_edges)

    # Mandatory filters are schema obligations, so discover them while grounding
    # still owns the authoritative table set. A required join table is introduced
    # as a candidate and committed by the solver's named mandatory-grow path.
    mandatory_filters: list[dict[str, Any]] = []
    initial_committed_tables = [
        commitment.table for commitment in solve_result.commitments
    ]
    if initial_committed_tables:
        try:
            raw_mandatory_filters = await adapter.get_mandatory_filters(
                tables=initial_committed_tables,
                company_code=company_code,
                connection_id=connection_id,
            )
        except Exception as exc:
            _log.warning("[grounding] mandatory filter retrieval failed: %s", exc)
            raw_mandatory_filters = []
        mandatory_filters = _normalize_mandatory_filters(
            raw_mandatory_filters,
            lower_map,
        )
        if mandatory_filters:
            mandatory_slot_result = build_requirement_slots(
                intent,
                hints=slot_hints,
                glossary_hits=glossary_hits,
                mandatory_filters=mandatory_filters,
            )
            slots = mandatory_slot_result.slots
            _apply_runtime_metric_binding()
            _apply_runtime_dimension_bindings()
            _add_mandatory_join_candidates(
                mandatory_filters,
                candidates,
                lower_map,
            )
            # Rebuild adjacency after adding mandatory candidates so governed
            # graph/KB-FK edges can authorize the grow. Exact proof still happens
            # later against the final live catalog slice.
            candidate_tables = [candidate.table for candidate in candidates if candidate.table]
            join_index = _BootstrapJoinIndex(
                candidates,
                governed_graph,
                live_fks=live_fks,
                runtime_edges=runtime_edges,
                available_tables=candidate_tables,
                catalog=candidate_catalog,
            )
            solve_result, mandatory_kb_columns = await _tag_and_solve(
                slots=slots,
                candidates=candidates,
                hard_precommits=hard_precommits,
                join_index=join_index,
                adapter=adapter,
                company_code=company_code,
                connection_id=connection_id,
                catalog=candidate_catalog,
                resolved_commitments=resolved_commitments,
                governed_graph=governed_graph,
                live_fks=live_fks,
                available_tables=candidate_tables,
                keep_disconnected_hard_precommits=spice_federation,
                runtime_edges=runtime_edges,
            )
            lazy_kb_columns.extend(mandatory_kb_columns)
            candidates = solve_result.candidates

    solve_result = _coerce_clarify_solve_result(solve_result)

    commitments = list(solve_result.commitments)
    promotion_trace = list(solve_result.promotion_trace)
    committed_tables = [commitment.table for commitment in commitments]
    commitment_status = solve_result.commitment_status
    if commitment_status == "success" and not committed_tables:
        commitment_status = "abstain"
    if committed_tables:
        if spice_federation and len(hard_precommits) >= 2:
            # Do not grow MySQL-side adjunct bridges for a federated hard pair.
            _strip_spice_soft_commitments(
                commitments,
                committed_tables,
                hard_precommits=hard_precommits,
            )
        else:
            committed_tables = _expand_committed_join_bridges(
                committed_tables=committed_tables,
                commitments=commitments,
                promotion_trace=promotion_trace,
                candidates=candidates,
                join_index=join_index,
                available=available,
                table_hints=table_hints,
                grounding_resolution=state.get("grounding_resolution") or {},
                preserve_disconnected_hard=spice_federation,
            )
    catalog = None
    catalog_source = "unavailable"
    catalog_reason = ""
    catalog_fallback_run_id = ""
    missing_catalog_tables: list[str] = []
    join_proofs = JoinProofSet(status="unproved_join")
    projections = {
        "grounded_tables": [],
        "ranked_grounded_tables": [],
        "column_context": {},
        "join_conditions": [],
        "rrf_score_breakdown": [],
    }

    if committed_tables:
        # Group: pin catalog/KB overlay to owning member before introspect.
        catalog_conn_id, catalog_db = _resolve_group_catalog_target(
            is_group_grounding=is_group_grounding,
            tables=committed_tables,
            table_owner_hint=table_owner_hint,
            default_connection_id=conn_id_int,
            default_langchain_db=langchain_db,
        )
        if catalog_conn_id and catalog_conn_id != conn_id_int:
            conn_id_int = int(catalog_conn_id)
            connection_id = str(catalog_conn_id)
        if catalog_db is not None:
            langchain_db = catalog_db

        kb_columns = list(lazy_kb_columns)
        try:
            fetched_overlay = await adapter.get_columns(
                tables=committed_tables,
                company_code=company_code,
                connection_id=connection_id,
            )
            kb_columns.extend(
                dict(row) for row in fetched_overlay if isinstance(row, Mapping)
            )
        except Exception as exc:
            _log.warning("[grounding] committed KB column overlay failed: %s", exc)

        overlay_by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in kb_columns:
            table = str(row.get("table") or "")
            if table:
                overlay_by_table[_table_key(table)].append(row)
        for candidate in candidates:
            _merge_column_hits(
                candidate,
                overlay_by_table.get(_table_key(candidate.table), []),
            )

        live_catalog_error = ""
        owner_ids = sorted({
            int(table_owner_hint[str(t).lower()])
            for t in committed_tables
            if str(t).lower() in table_owner_hint
        }) if spice_federation else []
        try:
            if spice_federation and len(owner_ids) > 1:
                live_slice = await _introspect_multi_owner_slice(
                    tables=committed_tables,
                    table_owner_hint=table_owner_hint,
                    default_connection_id=conn_id_int,
                    default_langchain_db=langchain_db,
                )
            else:
                live_slice = await asyncio.wait_for(
                    asyncio.to_thread(
                        introspect_slice,
                        langchain_db,
                        committed_tables,
                    ),
                    timeout=NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            _log.warning(
                "[grounding] committed catalog introspection timed out after %.1fs",
                NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS,
            )
            live_slice = {"columns": {}, "pks": {}, "unique": {}, "fks": []}
            live_catalog_error = "live_introspection_timeout"
        except Exception as exc:
            _log.warning("[grounding] committed live catalog introspection failed: %s", exc)
            live_slice = {"columns": {}, "pks": {}, "unique": {}, "fks": []}
            live_catalog_error = f"live_introspection_failed:{type(exc).__name__}"

        live_names = {catalog_ident(name) for name in live_slice.get("columns") or {}}
        live_missing = [
            table for table in committed_tables if catalog_ident(table) not in live_names
        ]
        fallback = None
        if live_missing:
            try:
                fallback = await load_published_catalog_fallback(
                    company_code=company_code,
                    connection_id=conn_id_int,
                    tables=live_missing,
                    available_tables=available,
                    expected_schema_fingerprint=str(
                        state.get("schema_fingerprint") or ""
                    ),
                )
            except Exception as exc:
                _log.warning(
                    "[grounding] published catalog fallback failed: %s",
                    exc,
                    exc_info=True,
                )
                catalog_reason = f"published_fallback_failed:{type(exc).__name__}"
            else:
                catalog_reason = fallback.reason
                if fallback.usable:
                    live_slice = merge_catalog_slices(live_slice, fallback.live_slice)
                    catalog_fallback_run_id = fallback.run_id
                    catalog_source = (
                        "live+published_snapshot"
                        if live_names
                        else "published_snapshot"
                    )
                    _log.info(
                        "[grounding] catalog fallback source=%s run=%s tables=%s fingerprint=%s",
                        catalog_source,
                        fallback.run_id,
                        live_missing,
                        fallback.schema_fingerprint,
                    )
        if catalog_source == "unavailable" and live_slice.get("columns"):
            catalog_source = "live"
            catalog_reason = ""
        elif catalog_source == "unavailable" and not catalog_reason:
            catalog_reason = live_catalog_error or "live_catalog_returned_empty"

        graph_version = str(
            getattr(governed_graph, "graph_version", "")
            or (fallback.graph_version if fallback is not None else "")
            or ""
        )
        rbac_material = json.dumps(
            {
                "user_id": state.get("user_id"),
                "available_tables": available,
            },
            sort_keys=True,
            default=str,
        )
        catalog = build_query_schema_catalog(
            committed_tables,
            live=live_slice,
            kb_columns=kb_columns,
            schema_fp=(
                fallback.schema_fingerprint
                if fallback is not None and fallback.usable
                else _slice_fingerprint(live_slice)
            ),
            graph_version=graph_version,
            company_code=company_code,
            connection_id=conn_id_int,
            user_id=state.get("user_id"),
            dialect=(
                state.get("sql_dialect")
                or state.get("db_type")
                or str(getattr(langchain_db, "dialect", "") or "mysql")
            ),
            rbac_scope_hash=hashlib.sha256(
                rbac_material.encode("utf-8")
            ).hexdigest(),
        )
        missing_catalog_tables = [
            table for table in committed_tables if catalog is None or not catalog.has_table(table)
        ]
        if catalog is not None and not catalog.tables:
            catalog = None
        live_unavailable = bool(live_catalog_error) and (
            catalog is None or not catalog.tables
        )
        column_types = _column_types_from_candidates(candidates)
        if live_unavailable:
            _log.warning(
                "[grounding] catalog unavailable (%s); keeping coverage set tables=%s",
                live_catalog_error,
                committed_tables,
            )
            if not catalog_reason:
                catalog_reason = live_catalog_error
            join_proofs, projections = _prove_and_project(
                catalog=catalog,
                governed_graph=governed_graph,
                approved_sql=approved_sql,
                commitments=commitments,
                candidates=candidates,
                committed_tables=committed_tables,
                column_types=column_types,
                runtime_edges=runtime_edges,
                allow_federated_unproved=spice_federation,
            )
            commitment_status = _status_after_projection(
                join_proofs, committed_tables
            )
        else:
            if missing_catalog_tables:
                if spice_federation:
                    hard_missing = [
                        table
                        for table in missing_catalog_tables
                        if any(
                            catalog_ident(item.table) == catalog_ident(table)
                            and item.hard
                            for item in commitments
                        )
                    ]
                    soft_missing = [
                        table
                        for table in missing_catalog_tables
                        if catalog_ident(table)
                        not in {catalog_ident(t) for t in hard_missing}
                    ]
                    if soft_missing:
                        _log.warning(
                            "[grounding] spice federation dropping soft missing catalog tables=%s; "
                            "keeping hard missing=%s",
                            soft_missing,
                            hard_missing,
                        )
                        _drop_missing_catalog_tables(
                            commitments,
                            committed_tables,
                            soft_missing,
                        )
                    elif hard_missing:
                        _log.warning(
                            "[grounding] spice federation keeping hard tables missing from "
                            "single-catalog slice=%s",
                            hard_missing,
                        )
                else:
                    _log.warning(
                        "[grounding] live catalog omitted committed tables=%s; "
                        "dropping missing, keeping remainder",
                        missing_catalog_tables,
                    )
                    _drop_missing_catalog_tables(
                        commitments,
                        committed_tables,
                        missing_catalog_tables,
                    )
                if committed_tables:
                    catalog_reason = ""
                elif not catalog_reason:
                    catalog_reason = "committed_tables_missing_from_validated_catalog"
            if committed_tables:
                if catalog is not None:
                    _refresh_committed_candidate_columns(
                        catalog,
                        candidates,
                        commitments,
                    )
                join_proofs, projections = _prove_and_project(
                    catalog=catalog,
                    governed_graph=governed_graph,
                    approved_sql=approved_sql,
                    commitments=commitments,
                    candidates=candidates,
                    committed_tables=committed_tables,
                    column_types=column_types,
                    runtime_edges=runtime_edges,
                    allow_federated_unproved=spice_federation,
                )
                commitment_status = _status_after_projection(
                    join_proofs, committed_tables
                )
            else:
                commitment_status = "abstain"
                if not catalog_reason:
                    catalog_reason = "committed_tables_missing_from_validated_catalog"

    grounded_tables = projections["grounded_tables"]
    ranked_grounded_tables = projections["ranked_grounded_tables"]
    column_context = projections["column_context"]
    join_conditions = projections["join_conditions"]
    if spice_federation and not join_conditions and grounded_tables:
        join_conditions = _join_conditions_from_group_edges(
            group_schema_card,
            grounded_tables,
        )
    if spice_federation and group_schema_card and grounded_tables:
        dual = apply_spice_dual_home_for_uncovered_slots(
            grounded_tables=grounded_tables,
            column_context=column_context,
            join_conditions=join_conditions,
            slots=slots,
            schema_card=group_schema_card,
            table_owner_hint=table_owner_hint,
        )
        # Always take dual context: table may already be grounded while a
        # newly bound column (e.g. preferred_channel) was missing from it.
        grounded_tables = dual["grounded_tables"]
        column_context = dual["column_context"]
        join_conditions = dual["join_conditions"]
        table_owner_hint.update(dual.get("table_owner_hint") or {})
        for name in dual.get("added_tables") or []:
            if name not in ranked_grounded_tables:
                ranked_grounded_tables.append(name)
        if dual.get("added_tables"):
            _log.info(
                "[grounding] spice dual-home added=%s grounded=%s joins=%d",
                dual["added_tables"],
                grounded_tables,
                len(join_conditions),
            )
    _rrf_breakdown = projections["rrf_score_breakdown"]
    if not _rrf_breakdown and candidates:
        _rrf_breakdown = project_rrf_score_breakdown(
            candidates,
            commitments if grounded_tables else [],
        )
    _gs_after_cap = list(grounded_tables)
    _gs_after_networkx = list(grounded_tables)
    _gs_after_fk_expand = list(grounded_tables)

    # ── Step 4b: Entity/value grounding (CHESS retrieve_entity) ───────────────
    # For equality/IN filters, correct the question's literal value(s) to the
    # actual stored DB value (e.g. "Bengaluru" → "Bangalore") using the isolated
    # kb_values collection. Only runs for filters whose column is owned by a grounded
    # table. Ambiguous matches (two close candidates) are surfaced separately rather
    # than silently corrected — see ambiguous_values below.
    #
    # Uses phase1_filter_hints (structured_intent.filters), not the merged filter_hints
    # used above for table/column resolution — see the comment where phase1_filter_hints
    # is built. Correcting against feedback_node's filter_hints would ground this
    # query's literal against a DIFFERENT query's parsed WHERE-clause shape.
    resolved_values: list[dict] = []
    ambiguous_values: list[dict] = []
    # Every filter_hint that failed to reach a lookup, with why — surfaced in the
    # grounding_value_trace custom event below so "nothing happened" is diagnosable
    # from LangSmith alone instead of grepping container logs.
    dropped_filters: list[dict] = []
    value_adapter: KBAdapter | None = None
    if ENABLE_VALUE_GROUNDING and phase1_filter_hints and column_context and company_code:
        value_adapter = KBAdapter()

        # ── Collect every (table, column, value) needing a lookup — equality filters
        # contribute one value each, IN filters contribute one per list item. Each
        # value may carry SEVERAL candidate columns (see _resolve_filter_column_candidates)
        # since the name-match ranked first isn't always the categorical one Phase 1
        # meant — e.g. "payment_installments" (numeric, never sampled) outranks
        # "payment_type" on token overlap alone. All candidates are looked up in one
        # batched embedding call; groups below pick the first candidate that actually
        # has sampled kb_values data.
        lookup_items: list[dict] = []  # [{table, column, value_hint}]
        groups: list[dict] = []  # [{filter_hint, value_hint, item_idxs: [...]}]

        def _queue_candidates(fh: str, col_hint: str, val: str) -> None:
            cands = _resolve_filter_column_candidates(col_hint, column_context)
            if not cands:
                dropped_filters.append({"filter_hint": fh, "reason": f"column {col_hint!r} not found on any grounded table"})
                return
            idxs = []
            for real_col, owner in cands:
                idxs.append(len(lookup_items))
                lookup_items.append({"table": owner, "column": real_col, "value_hint": val})
            groups.append({"filter_hint": fh, "value_hint": val, "item_idxs": idxs})

        for fh in phase1_filter_hints:
            fh_stripped = fh.strip()
            m_in = _FILTER_IN_VALUES_RE.match(fh_stripped)
            if m_in:
                col = m_in.group(1)
                for val in _split_in_list(m_in.group(2)):
                    if val:
                        _queue_candidates(fh, col, val)
                continue
            m_eq = _FILTER_EQ_VALUE_RE.match(fh_stripped)
            if m_eq:
                col, val = m_eq.group(1), m_eq.group(2).strip()
                if val:
                    _queue_candidates(fh, col, val)
            else:
                dropped_filters.append({"filter_hint": fh, "reason": "not an equality or IN(...) filter — value grounding only handles those"})

        if lookup_items:
            try:
                batch_results = await value_adapter.get_similar_values_batch(
                    lookup_items, company_code=company_code, connection_id=connection_id, top_k=2,
                )
            except Exception as e:
                _log.warning("[grounding] get_similar_values_batch failed: %s", e)
                batch_results = [[] for _ in lookup_items]

            for group in groups:
                tried: list[str] = []
                candidate_matches: list[dict] = []
                for idx in group["item_idxs"]:
                    item = lookup_items[idx]
                    tried.append(f"{item['table']}.{item['column']}")
                    matches = batch_results[idx]
                    if not matches:
                        continue
                    question_value = item["value_hint"]
                    question_norm = question_value.strip().lower()
                    if any((m.get("value") or "").strip().lower() == question_norm for m in matches):
                        candidate_matches.append({
                            "table": item["table"],
                            "column": item["column"],
                            "question_value": question_value,
                            "exact": True,
                            "matches": matches,
                            "score": 1.0,
                            "rank": len(candidate_matches),
                        })
                        continue
                    top = matches[0]
                    db_value = (top.get("value") or "").strip()
                    score = float(top.get("score") or 0.0)
                    edit_ratio = difflib.SequenceMatcher(
                        None,
                        question_norm,
                        db_value.lower(),
                    ).ratio() if db_value else 0.0
                    candidate_matches.append({
                        "table": item["table"],
                        "column": item["column"],
                        "question_value": question_value,
                        "db_value": db_value,
                        "score": score,
                        "edit_ratio": edit_ratio,
                        "matches": matches,
                        "exact": False,
                        "rank": len(candidate_matches),
                    })

                if not candidate_matches:
                    dropped_filters.append({
                        "filter_hint": group["filter_hint"],
                        "reason": f"no sampled values found in kb_values for any candidate column ({', '.join(tried)}) "
                                  "(column(s) resolved fine — likely never sampled, or company/connection has no kb_values data yet)",
                    })
                    continue

                exact_candidates = [c for c in candidate_matches if c["exact"]]
                if exact_candidates:
                    continue

                valid_candidates = [
                    c for c in candidate_matches
                    if c.get("db_value")
                    and c["score"] >= _VALUE_MATCH_SCORE_FLOOR
                    and c["edit_ratio"] >= _VALUE_EDIT_DISTANCE_FLOOR
                ]
                valid_candidates.sort(key=lambda c: (-c["score"], c["rank"]))
                if not valid_candidates:
                    best = max(candidate_matches, key=lambda c: c["score"])
                    dropped_filters.append({
                        "filter_hint": group["filter_hint"],
                        "reason": (
                            f"best kb_values match {best.get('db_value')!r} for "
                            f"{best['table']}.{best['column']} scored {best['score']:.3f} "
                            "or failed the lexical confidence check"
                        ),
                    })
                    continue

                selected = valid_candidates[0]
                owner = selected["table"]
                col = selected["column"]
                question_value = selected["question_value"]
                db_value = selected["db_value"]
                score = selected["score"]
                matches = selected["matches"]

                if len(matches) > 1:
                    top2 = matches[1]
                    db_value2 = (top2.get("value") or "").strip()
                    score2 = float(top2.get("score") or 0.0)
                    if (
                        db_value2 and db_value2.lower() != db_value.lower()
                        and score2 >= _VALUE_MATCH_SCORE_FLOOR
                        and (score - score2) < _VALUE_AMBIGUITY_SCORE_MARGIN
                    ):
                        ambiguous_values.append({
                            "table": owner, "column": col, "question_value": question_value,
                            "candidates": [
                                {"value": db_value, "score": round(score, 4)},
                                {"value": db_value2, "score": round(score2, 4)},
                            ],
                        })
                        continue

                if len(valid_candidates) > 1:
                    runner_up = valid_candidates[1]
                    if (
                        runner_up["db_value"].lower() != db_value.lower()
                        and (score - runner_up["score"]) < _VALUE_AMBIGUITY_SCORE_MARGIN
                    ):
                        ambiguous_values.append({
                            "table": owner,
                            "column": col,
                            "question_value": question_value,
                            "candidates": [
                                {"value": db_value, "score": round(score, 4)},
                                {
                                    "value": runner_up["db_value"],
                                    "score": round(runner_up["score"], 4),
                                },
                            ],
                        })
                        continue

                resolved_values.append({
                    "table": owner, "column": col,
                    "question_value": question_value, "db_value": db_value,
                    "score": round(score, 4),
                })

            if resolved_values:
                _log.info(
                    "[grounding] value corrections company=%s connection=%s session=%s: %s",
                    company_code, connection_id, state.get("db_session_id"), resolved_values,
                )
            if ambiguous_values:
                _log.info(
                    "[grounding] ambiguous value matches company=%s connection=%s session=%s: %s",
                    company_code, connection_id, state.get("db_session_id"), ambiguous_values,
                )

    # ── LangSmith custom event: value-grounding trace ─────────────────────────
    # Emitted every run (even when value grounding never fires) so "why didn't
    # this correct anything" is answerable from the LangSmith Custom Events panel
    # alone — filter_hints in, what got dropped and why, what got corrected/flagged.
    await _emit("grounding_value_trace", {
        "enabled": ENABLE_VALUE_GROUNDING,
        "phase1_filter_hints": phase1_filter_hints,
        "dropped_filters": dropped_filters,
        "resolved_values": resolved_values,
        "ambiguous_values": ambiguous_values,
    })

    # ── Final validation and state write ─────────────────────────────────────
    print(
        f"[grounding-debug] commitments={grounded_tables} "
        f"status={commitment_status} candidates={len(candidates)}"
    )

    table_provenance: dict[str, str] = {
        candidate.table: ",".join(candidate.origins) or "retrieval"
        for candidate in candidates
    }
    for table in fuzzy_resolved_tables:
        table_provenance[table] = "fuzzy_match"

    _grounding_steps = {
        # Phase 1: Hard hints
        "before_hints":    [],
        "after_hints":     locals().get("_gs_after_hints", []),
        "fuzzy_match_log": fuzzy_match_log,  # Detailed fuzzy resolution tracking
        "table_provenance": table_provenance,  # Which table came from fuzzy/exact/semantic/etc
        # Phase 1b: Soft-seeds
        "before_softseeds": locals().get("_gs_after_hints", []),
        "after_softseeds": locals().get("_gs_after_softseeds", []),
        # Phase 2: Semantic search with 4 arms
        "before_semantic": locals().get("_gs_after_softseeds", []),
        "semantic_breakdown": locals().get("_semantic_arms", {}),
        "after_semantic":  locals().get("_gs_after_semantic", []),
        # Phase 2b: commitment solve
        "before_cap":      locals().get("_gs_after_semantic", []),
        "after_cap":       locals().get("_gs_after_cap", []),
        # Compatibility keys retained; neither stage can add tables anymore.
        "before_networkx": locals().get("_gs_after_cap", []),
        "after_networkx":  locals().get("_gs_after_networkx", locals().get("_gs_after_cap", [])),
        "before_fk_expand": locals().get("_gs_after_networkx", locals().get("_gs_after_cap", [])),
        "after_fk_expand": locals().get("_gs_after_fk_expand", locals().get("_gs_after_networkx", [])),
        "candidate_tables": [candidate.table for candidate in candidates],
        "committed_tables": list(grounded_tables),
        "commitment_status": commitment_status,
    }

    # ── LangSmith custom event: full RRF trace ────────────────────────────────
    # Visible in LangSmith → trace → Custom Events panel.
    # Each entry is one table candidate with all arm scores — copy the JSON to Sheets.
    await _emit("grounding_rrf_trace", {
        "query":               query,
        "table_phrase_query":  transformed_queries.get("table", query) if transformed_queries else query,
        "column_phrase_query": transformed_queries.get("column", query) if transformed_queries else query,
        # Arms raw input (ranked table lists per arm, before RRF combination)
        "arm_table_phrase":    phrase_tables if phrase_tables else [],
        "arm_column_phrase":   col_phrase_tbls if col_phrase_tbls else [],
        "arm_col_hints_exact": schema_exact_tables if schema_exact_tables else [],
        # Full candidate list (retrieval order before commitment)
        "rrf_ranked_all":      [r["table"] for r in _rrf_breakdown],
        # Final output (after commitment)
        "ranked_grounded":     ranked_grounded_tables,
        # Detailed per-table breakdown — paste this into Sheets
        "rrf_score_breakdown": _rrf_breakdown,
    })

    grounding_failed = not bool(grounded_tables)
    kb_embedding_unavailable = bool(
        adapter.embedding_unavailable
        or (value_adapter.embedding_unavailable if value_adapter is not None else False)
    )
    grounding_failure = (
        classify_grounding_failure(
            status=commitment_status,
            slots=solve_result.slots,
            uncovered_slot_ids=solve_result.uncovered_slot_ids,
            candidate_tables=[candidate.table for candidate in solve_result.candidates],
            committed_tables=committed_tables,
            catalog_reason=(catalog_reason if commitment_status == "abstain" else ""),
            missing_catalog_tables=missing_catalog_tables,
        )
        if grounding_failed
        else None
    )
    if kb_embedding_unavailable and grounding_failure:
        grounding_failure = {
            **grounding_failure,
            "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
            "retryable": False,
            "message": (
                "Semantic knowledge-base search is temporarily unavailable. "
                "Trying an alternate schema exploration approach."
            ),
        }
    base  = {
        "available_tables":       available,
        "transformed_queries":    transformed_queries,
        "grounding_steps":        _grounding_steps,
        "glossary_hits":          glossary_hits,
        "resolved_values":        resolved_values,
        "ambiguous_values":       ambiguous_values,
        "dropped_value_filters":  dropped_filters,
        # Surfaced for eval scripts and LangSmith
        "ranked_grounded_tables": ranked_grounded_tables,
        "rrf_score_breakdown":    _rrf_breakdown,
        "requirement_slots": [
            slot.model_dump() for slot in solve_result.slots
        ],
        "plan_constraints": plan_constraints,
        "grounding_candidates": [
            candidate.model_dump() for candidate in solve_result.candidates
        ],
        "schema_commitments": [
            commitment.model_dump() for commitment in commitments
        ],
        "promotion_trace": [
            event.model_dump() for event in promotion_trace
        ],
        "schema_catalog": (
            catalog.model_dump()
            if catalog is not None and catalog.tables
            else None
        ),
        "join_proofs": (
            join_proofs.model_dump()
            if join_proofs.status in {"success", "not_needed"}
            or (
                join_proofs.status == "unproved_join"
                and bool(grounded_tables)
            )
            else None
        ),
        "commitment_status": commitment_status,
        "commitment_choice": None,
        "grounding_failure": grounding_failure,
        "catalog_source": catalog_source,
        "catalog_fallback_run_id": catalog_fallback_run_id,
        "mandatory_filters": mandatory_filters,
        "metric_binding_conflicts": metric_binding_conflicts,
        "runtime_metric_binding": runtime_metric_binding,
        "runtime_dimension_bindings": runtime_dimension_bindings,
        "schema_explorer_trace": schema_explorer_trace,
        "kb_embedding_unavailable": kb_embedding_unavailable,
        "cruft_excluded_tables": cruft_excluded_tables,
    }
    empty = {"grounded_tables": [], "join_conditions": [], "column_context": {}}

    if grounding_failed:
        _log.warning(
            "[grounding] no proved commitment for query=%r status=%s",
            query[:80],
            commitment_status,
        )
        await _emit("grounding_failed", grounding_failure or {})
        failed_result = {
            **empty, **base,
            "grounding_conflict": None,
            "stale_hint": None,
            "grounding_dual_candidates": None,
        }
        if grounding_failure and (
            state.get("bypass_interrupts") or (
                grounding_failure.get("retryable") and not kb_embedding_unavailable
            )
        ):
            failed_result.update({
                "final_response": grounding_failure["message"],
                "response_mode": "data",
                "response_type": "answer",
                "validation_passed": False,
                "validation_errors": [grounding_failure["code"]],
            })
        return failed_result

    kb_incomplete = bool(
        kb_embedding_unavailable
        and blocking_uncovered_slot_ids(
            solve_result.slots,
            solve_result.uncovered_slot_ids,
        )
    )
    if kb_incomplete:
        grounding_failure = classify_grounding_failure(
            status="abstain",
            slots=solve_result.slots,
            uncovered_slot_ids=solve_result.uncovered_slot_ids,
            candidate_tables=[candidate.table for candidate in solve_result.candidates],
            committed_tables=committed_tables,
        )
        grounding_failure = {
            **grounding_failure,
            "code": "INSUFFICIENT_SEMANTIC_EVIDENCE",
            "retryable": False,
            "message": (
                "Semantic knowledge-base search is temporarily unavailable. "
                "Trying an alternate schema exploration approach."
            ),
        }
        _log.warning(
            "[grounding] KB embeddings unavailable with incomplete cover "
            "tables=%s uncovered=%s → abstain for fallback",
            grounded_tables,
            solve_result.uncovered_slot_ids,
        )
        await _emit("grounding_failed", grounding_failure)
        return {
            **base,
            "grounded_tables": grounded_tables,
            "join_conditions": join_conditions,
            "column_context": column_context,
            "commitment_status": "abstain",
            "grounding_conflict": None,
            "grounding_failure": grounding_failure,
            "stale_hint": None,
            "grounding_dual_candidates": None,
            "context_gaps": [],
            "context_conflicts": [],
            "gap_fill_instructions": "",
            "context_decision": None,
        }

    _table_names = [str(t) for t in (ranked_grounded_tables or grounded_tables or []) if str(t).strip()]
    _ground_complete_msg = (
        f"Focused on {', '.join(_table_names)}."
        if _table_names
        else "Could not lock tables yet."
    )
    await narrate_step("grounding", _ground_complete_msg)
    await _emit("grounding_complete", {
        "grounded_tables":        grounded_tables,
        "ranked_grounded_tables": ranked_grounded_tables,
        "join_conditions":        len(join_conditions),
        "available_count":        len(available),
        "rrf_candidates_total":   len(_rrf_breakdown),
        "message":                _ground_complete_msg,
    })
    col_counts = sum(len(cols) for cols in column_context.values())
    _log.info(
        "[grounding] grounded=%s joins=%d col_tables=%d col_names=%d rrf_candidates=%d",
        grounded_tables, len(join_conditions), len(column_context), col_counts, len(_rrf_breakdown),
    )
    print(f"[GROUNDING RESULT] tables={grounded_tables} joins={len(join_conditions)} rrf_candidates={len(_rrf_breakdown)}")

    # Only committed grounded tables may contribute connection bindings.
    # Fan-out retrieval hits on other members must not force multi_hop.
    grounded_name_keys = {
        str(t.get("table") or t.get("name") or "").strip().lower()
        if isinstance(t, dict)
        else str(t or "").strip().lower()
        for t in (grounded_tables or [])
    }
    grounded_name_keys.discard("")

    preexisting_bindings: list[dict[str, Any]] = []
    for row in (_retrieved_table_rows or []):
        if not isinstance(row, dict) or not row.get("table"):
            continue
        if row.get("connection_id") is None:
            continue
        if str(row.get("table") or "").strip().lower() not in grounded_name_keys:
            continue
        preexisting_bindings.append(
            {
                "table": row.get("table"),
                "connection_id": row.get("connection_id"),
                "engine": row.get("engine"),
            }
        )
    # Prefer owner hints from expanded available map when KB rows lack tags
    for t in grounded_tables or []:
        name = str(t.get("table") or t.get("name") or t) if isinstance(t, dict) else str(t)
        name = name.strip()
        owner = table_owner_hint.get(name.lower())
        if owner is not None:
            preexisting_bindings.append({"table": name, "connection_id": owner})

    grounded_table_bindings = resolve_grounded_bindings(
        grounded_tables,
        schema_card=group_schema_card if is_group_grounding else None,
        fallback_connection_id=connection_id,
        preexisting_bindings=preexisting_bindings,
    )
    grounded_connection_ids = grounded_connection_ids_from_bindings(grounded_table_bindings)
    if not grounded_connection_ids and connection_id:
        try:
            grounded_connection_ids = [int(connection_id)]
        except (TypeError, ValueError):
            grounded_connection_ids = []

    out = {
        **base,
        "grounded_tables":    grounded_tables,
        "join_conditions":    join_conditions,
        "column_context":     column_context,
        "grounded_table_bindings": grounded_table_bindings,
        "grounded_connection_ids": grounded_connection_ids,
        "grounding_conflict": None,
        "grounding_failure": None,
        "stale_hint":         None,
        "grounding_dual_candidates": None,
        # A successful commitment supersedes Phase 4's prior-cycle diagnosis.
        # Do not let old gaps trip the bounded-replan guard after re-grounding.
        "context_gaps": [],
        "context_conflicts": [],
        "gap_fill_instructions": "",
        "context_decision": None,
    }
    if _partial_kb_sources:
        # Some group members could not be read. The answer will cover only
        # the members that responded, and it must say so.
        out["partial_sources"] = list(_partial_kb_sources)
        out["partial_result"] = True
    if state.get("group_id"):
        out.update(
            apply_group_post_grounding({**state, **out})
        )
    return out
