"""Greedy schema-commitment solver with injected join connectivity.

Phase 4 remains a pure library: it does not load live schema metadata or the
governed graph. Callers provide a small ``JoinIndex`` implementation.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from typing import Protocol

from pydantic import BaseModel, Field

from nlsql.commitment.clarify_options import enrich_clarify_option, match_resolved_option

from nlsql.commitment.lexicon import LABEL_COLUMN_TOKENS
from nlsql.commitment.tagging import (
    _fold_tokens,
    cover_strength,
    has_metric_role_column,
    has_score_column,
    is_count_metric,
    is_score_metric,
    is_sql_derived_slot,
    subject_entity_slots,
)
from nlsql.commitment.join_catalog import keep_connected_subject
from nlsql.commitment.types import (
    CatalogTable,
    CommitReason,
    CommitmentStatus,
    PromotionEvent,
    QuerySchemaCatalog,
    RequirementSlot,
    SchemaCandidate,
    SchemaCommitment,
    canon_ident,
)
from nlsql.commitment.identity import catalog_ident, match_ident, qualified_ident


class JoinIndex(Protocol):
    """Connectivity surface later implemented by ``JoinCatalog``."""

    def neighbors(self, table: str) -> Sequence[str]:
        """Return directly authorizable neighboring tables."""

    def connected(self, tables: Sequence[str]) -> bool:
        """Return whether the named induced table slice is connected."""


_MAX_GROW_HOPS = 4


class SolveResult(BaseModel):
    """State-ready output of one commitment solve."""

    slots: list[RequirementSlot] = Field(default_factory=list)
    candidates: list[SchemaCandidate] = Field(default_factory=list)
    commitments: list[SchemaCommitment] = Field(default_factory=list)
    promotion_trace: list[PromotionEvent] = Field(default_factory=list)
    commitment_status: CommitmentStatus
    uncovered_slot_ids: list[str] = Field(default_factory=list)
    clarify_options: list[dict] = Field(default_factory=list)

    @property
    def requirement_slots(self) -> list[RequirementSlot]:
        return self.slots

    @property
    def grounding_candidates(self) -> list[SchemaCandidate]:
        return self.candidates

    @property
    def schema_commitments(self) -> list[SchemaCommitment]:
        return self.commitments


def solve_commitments(
    slots: list[RequirementSlot],
    candidates: list[SchemaCandidate],
    hard_precommits: Iterable[str],
    join_index: JoinIndex,
    catalog: QuerySchemaCatalog | None = None,
    resolved_commitments: Mapping[str, Mapping[str, str]] | None = None,
    *,
    keep_disconnected_hard_precommits: bool = False,
) -> SolveResult:
    """Commit a connected cover of non-derived slots; derived slots are hints.

    Coverage selects tables. Join connectivity ranks completions; it does
    not veto a covering candidate. Hard precommitments are installed first.
    If they are not an induced connected slice, a bounded grow pass inserts
    authorizable bridge tables when a path exists. If no path exists, both
    precommits are kept and the join is left for later proof.

    Remaining candidates are tried by RRF score, then likelihood. Greedy
    selection prefers a connected cover of non-derived slots. Time-range,
    time-grain, and count(*) are SQL on the fact table — they do not add
    tables. A neighbor is grown when a named column, filter, leftover
    non-derived slot, mandatory join, or 1:1 label adjunct requires it.
    Slice size follows that need, not a fixed table count. If nothing was
    committed, the top RRF candidate is kept.

    An unconnected covering table is not committed. If a leftover non-derived
    slot has a bounded join path, grow along that path; otherwise leave the
    slot unbound for SQL gen. Success if at least one table is committed.
    Disconnected extras are dropped, keeping the subject table — unless
    ``keep_disconnected_hard_precommits`` (Spice polyglot federation) is set,
    in which case hard precommits survive without a local join path.
    """
    _reset_inputs(slots, candidates)
    hard_slots = [slot for slot in slots if slot.hardness == "hard"]
    slot_by_id = {slot.slot_id: slot for slot in hard_slots}
    candidate_by_table = {_table_key(c.table): c for c in candidates}
    ordered = sorted(candidates, key=_try_order_key)

    commitments: list[SchemaCommitment] = []
    promotion_trace: list[PromotionEvent] = []
    committed_keys: set[str] = set()
    uncovered: set[str] = set(slot_by_id)
    mandatory_join_keys = {
        _table_key(slot.join_table)
        for slot in hard_slots
        if slot.requires_join and slot.join_table
    }

    for raw_table in hard_precommits:
        table = str(raw_table or "").strip()
        matched_table = match_ident(table, [candidate.table for candidate in candidates])
        key = _table_key(matched_table or table)
        if not key or key in committed_keys:
            continue
        candidate = candidate_by_table.get(key)
        canonical = candidate.table if candidate is not None else (matched_table or table)
        closed = _closable_ids(
            candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
        )
        commitment = _make_commitment(
            canonical,
            candidate,
            closed,
            hard=True,
            reason="hard_precommit",
        )
        commitments.append(commitment)
        committed_keys.add(key)
        _mark_committed(candidate)
        _close_slots(slot_by_id, closed, canonical, uncovered, candidate)
        promotion_trace.append(PromotionEvent(
            table=canonical,
            action="precommit",
            reason="validated current-turn hard precommit",
            slots_closed=closed,
        ))

    _grow_disconnected_bridges(
        candidate_by_table,
        slot_by_id,
        commitments,
        committed_keys,
        uncovered,
        promotion_trace,
        join_index,
    )

    skip_keys = set(mandatory_join_keys)
    while _coverage_uncovered(uncovered, slot_by_id):
        growable = _coverage_uncovered(uncovered, slot_by_id)
        decision = _choose_candidate(
            ordered,
            committed_keys,
            growable,
            _commitment_tables(commitments),
            join_index,
            slot_by_id,
            excluded_keys=skip_keys,
            allow_unconnected=False,
        )
        if decision.ambiguous_candidates:
            _log_schema_alternatives(
                promotion_trace,
                decision.ambiguous_candidates,
            )
        candidate = decision.candidate
        if candidate is None:
            break
        metric_options = _equal_strength_metric_ambiguity(
            candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
            skip_keys,
        )
        if metric_options:
            if _maybe_commit_resolved_ambiguity(
                metric_options,
                resolved_commitments,
                candidate_by_table,
                slot_by_id,
                uncovered,
                ordered,
                committed_keys,
                commitments,
                promotion_trace,
                join_index,
            ):
                continue
            _log_clarify_alternatives(promotion_trace, metric_options)
        grain_options = _grain_ambiguity(
            candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
            skip_keys,
        )
        if grain_options:
            if _maybe_commit_resolved_ambiguity(
                grain_options,
                resolved_commitments,
                candidate_by_table,
                slot_by_id,
                uncovered,
                ordered,
                committed_keys,
                commitments,
                promotion_trace,
                join_index,
            ):
                continue
            _log_clarify_alternatives(promotion_trace, grain_options)
        closed = _closable_ids(
            candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
        )
        if not closed:
            skip_keys.add(_table_key(candidate.table))
            continue
        commitments.append(_make_commitment(
            candidate.table,
            candidate,
            closed,
            hard=False,
            reason="coverage",
        ))
        committed_keys.add(_table_key(candidate.table))
        _mark_committed(candidate)
        _close_slots(slot_by_id, closed, candidate.table, uncovered, candidate)
        promotion_trace.append(PromotionEvent(
            table=candidate.table,
            action="commit",
            reason="highest try-order connected candidate covering hard slots",
            slots_closed=closed,
        ))

    if not commitments:
        _commit_top_rrf_fallback(
            ordered,
            candidate_by_table,
            slot_by_id,
            commitments,
            committed_keys,
            uncovered,
            promotion_trace,
            join_index,
        )

    _grow_mandatory_join_tables(
        hard_slots,
        candidate_by_table,
        slot_by_id,
        commitments,
        committed_keys,
        uncovered,
        promotion_trace,
        join_index,
    )

    # One bounded pass: at most one newly committed table for each hard slot
    # that remained uncovered after the normal greedy scan. SQL-derived leftovers
    # stay unbound for SQL gen.
    for slot_id in list(_ordered_uncovered_ids(hard_slots, uncovered)):
        if slot_id not in uncovered:
            continue
        leftover = slot_by_id.get(slot_id)
        if leftover is not None and is_sql_derived_slot(leftover):
            continue
        growable = _coverage_uncovered(uncovered, slot_by_id)
        decision = _choose_candidate(
            ordered,
            committed_keys,
            growable,
            _commitment_tables(commitments),
            join_index,
            slot_by_id,
            required_slot_id=slot_id,
            allow_unconnected=True,
        )
        if decision.ambiguous_candidates:
            _log_schema_alternatives(
                promotion_trace,
                decision.ambiguous_candidates,
            )
        candidate = decision.candidate
        if candidate is None:
            continue
        metric_options = _equal_strength_metric_ambiguity(
            candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
            set(),
        )
        if metric_options:
            if _maybe_commit_resolved_ambiguity(
                metric_options,
                resolved_commitments,
                candidate_by_table,
                slot_by_id,
                uncovered,
                ordered,
                committed_keys,
                commitments,
                promotion_trace,
                join_index,
            ):
                continue
            _log_clarify_alternatives(promotion_trace, metric_options)
        grain_options = _grain_ambiguity(
            candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
            set(),
        )
        if grain_options:
            if _maybe_commit_resolved_ambiguity(
                grain_options,
                resolved_commitments,
                candidate_by_table,
                slot_by_id,
                uncovered,
                ordered,
                committed_keys,
                commitments,
                promotion_trace,
                join_index,
            ):
                continue
            _log_clarify_alternatives(promotion_trace, grain_options)
        path = _shortest_path(
            join_index,
            _commitment_tables(commitments),
            candidate.table,
        )
        if not path:
            continue
        _commit_grow_hops(
            path,
            reason=f"bounded grow for uncovered slot {slot_id}",
            candidate_by_table=candidate_by_table,
            slot_by_id=slot_by_id,
            commitments=commitments,
            committed_keys=committed_keys,
            uncovered=uncovered,
            promotion_trace=promotion_trace,
            ordered=ordered,
            join_index=join_index,
        )

    _grow_column_completeness(
        hard_slots,
        candidate_by_table,
        ordered,
        slot_by_id,
        commitments,
        committed_keys,
        uncovered,
        promotion_trace,
        join_index,
    )
    if not keep_disconnected_hard_precommits:
        # Spice polyglot hard pairs already encode the federated join; MySQL-side
        # label adjuncts (user_last_seen, etc.) only create clarify noise.
        _grow_label_adjuncts(
            catalog,
            candidate_by_table,
            commitments,
            committed_keys,
            promotion_trace,
            join_index,
        )

    _drop_disconnected_extras(
        commitments,
        committed_keys,
        uncovered,
        slot_by_id,
        promotion_trace,
        join_index,
        candidates,
        keep_hard_precommits=keep_disconnected_hard_precommits,
    )
    if keep_disconnected_hard_precommits:
        _prune_soft_federation_extras(
            commitments,
            committed_keys,
            uncovered,
            slot_by_id,
            promotion_trace,
            candidates,
        )
    status = _cover_status(hard_slots, commitments, uncovered, candidates)
    return _finish(
        slots,
        candidates,
        commitments,
        promotion_trace,
        status,
        uncovered,
        join_index,
    )


class _CandidateDecision(BaseModel):
    candidate: SchemaCandidate | None = None
    # Runner-up covers when multiple minimal completions tied; logged, not surfaced.
    ambiguous_candidates: list[SchemaCandidate] = Field(default_factory=list)


def _choose_candidate(
    ordered: list[SchemaCandidate],
    committed_keys: set[str],
    uncovered: set[str],
    committed_tables: list[str],
    join_index: JoinIndex,
    slot_by_id: dict[str, RequirementSlot],
    *,
    required_slot_id: str | None = None,
    excluded_keys: set[str] | None = None,
    allow_unconnected: bool = True,
) -> _CandidateDecision:
    excluded_keys = excluded_keys or set()
    covering = [
        candidate
        for candidate in ordered
        if _table_key(candidate.table) not in committed_keys
        and _table_key(candidate.table) not in excluded_keys
        and (required_slot_id is None or required_slot_id in candidate.slots_coverable)
        and _covered_ids(candidate, uncovered)
    ]
    if not covering:
        return _CandidateDecision()

    connected = [
        candidate
        for candidate in covering
        if _is_connected(committed_tables + [candidate.table], join_index)
        and _remaining_slots_reachable(
            candidate,
            ordered,
            committed_keys,
            uncovered,
            committed_tables,
            join_index,
            excluded_keys,
            slot_by_id,
        )
    ]
    # Prefer an induced-connected completion. Leftover grow may take a
    # covering table that is reachable by a bounded path so bridges can be
    # inserted. A table with no path is never committed.
    reachable = [
        candidate
        for candidate in covering
        if _path_reachable(join_index, committed_tables, candidate.table)
    ]
    if connected:
        pools = [(connected, True)]
        if allow_unconnected:
            extra = [item for item in reachable if item not in connected]
            if extra:
                pools.append((extra, False))
    elif allow_unconnected and reachable:
        pools = [(reachable, False)]
    else:
        return _CandidateDecision()
    last_index = len(pools) - 1
    for index, (pool, require_connected) in enumerate(pools):
        decision = _pick_from_pool(
            pool,
            ordered,
            committed_keys,
            uncovered,
            committed_tables,
            join_index,
            excluded_keys,
            slot_by_id,
            require_connected=require_connected,
            fallback=index == last_index,
        )
        if decision.candidate is not None:
            return decision
    return _CandidateDecision()


def _pick_from_pool(
    pool: list[SchemaCandidate],
    ordered: list[SchemaCandidate],
    committed_keys: set[str],
    uncovered: set[str],
    committed_tables: list[str],
    join_index: JoinIndex,
    excluded_keys: set[str],
    slot_by_id: dict[str, RequirementSlot],
    *,
    require_connected: bool,
    fallback: bool,
) -> _CandidateDecision:
    if not pool:
        return _CandidateDecision()
    top_score = _score(pool[0])
    tied = [candidate for candidate in pool if _score(candidate) == top_score]
    if len(tied) == 1:
        return _CandidateDecision(candidate=tied[0])

    outcomes: list[tuple[SchemaCandidate, frozenset[str], tuple[tuple[float, float], ...]]] = []
    for first in tied:
        complete, selected, score_signature = _simulate_completion(
            first,
            ordered,
            committed_keys,
            uncovered,
            committed_tables,
            join_index,
            excluded_keys,
            slot_by_id,
            require_connected=require_connected,
        )
        if complete:
            outcomes.append((first, frozenset(selected), score_signature))

    if not outcomes:
        if fallback:
            return _CandidateDecision(candidate=pool[0])
        return _CandidateDecision()

    minimum_size = min(len(selected) for _, selected, _ in outcomes)
    minimal = [outcome for outcome in outcomes if len(outcome[1]) == minimum_size]
    best_signature = max(signature for _, _, signature in minimal)
    best = [outcome for outcome in minimal if outcome[2] == best_signature]
    distinct_sets = {selected for _, selected, _ in best}
    if len(distinct_sets) > 1:
        winner = best[0][0]
        return _CandidateDecision(
            candidate=winner,
            ambiguous_candidates=[
                first for first, _, _ in best if first is not winner
            ],
        )
    return _CandidateDecision(candidate=best[0][0])


def _simulate_completion(
    first: SchemaCandidate,
    ordered: list[SchemaCandidate],
    committed_keys: set[str],
    uncovered: set[str],
    committed_tables: list[str],
    join_index: JoinIndex,
    excluded_keys: set[str],
    slot_by_id: dict[str, RequirementSlot],
    *,
    require_connected: bool = True,
) -> tuple[bool, list[str], tuple[tuple[float, float], ...]]:
    remaining = _coverage_uncovered(uncovered, slot_by_id)
    keys = set(committed_keys)
    tables = list(committed_tables)
    selected: list[str] = []
    signatures: list[tuple[float, float]] = []

    current: SchemaCandidate | None = first
    while current is not None:
        selected.append(current.table)
        signatures.append(_score(current))
        closed = _closable_ids(
            current,
            remaining,
            slot_by_id,
            ordered,
            keys,
            tables,
            join_index,
        )
        keys.add(_table_key(current.table))
        tables.append(current.table)
        remaining.difference_update(closed)
        if not remaining:
            return True, selected, tuple(signatures)
        current = next(
            (
                candidate
                for candidate in ordered
                if _table_key(candidate.table) not in keys
                and _table_key(candidate.table) not in excluded_keys
                and _covered_ids(candidate, remaining)
                and (
                    not require_connected
                    or _is_connected(tables + [candidate.table], join_index)
                )
            ),
            None,
        )
    return False, selected, tuple(signatures)


def _grow_mandatory_join_tables(
    hard_slots: list[RequirementSlot],
    candidate_by_table: dict[str, SchemaCandidate],
    slot_by_id: dict[str, RequirementSlot],
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
) -> bool:
    for slot in hard_slots:
        if not slot.requires_join or not slot.join_table:
            continue
        key = _table_key(slot.join_table)
        if key in committed_keys:
            continue
        candidate = candidate_by_table.get(key)
        table = candidate.table if candidate is not None else slot.join_table
        if not _is_connected(_commitment_tables(commitments) + [table], join_index):
            path = _shortest_path(
                join_index,
                _commitment_tables(commitments),
                table,
            )
            if path is None:
                # Preference only: keep the already-covered set.
                continue
            _commit_grow_hops(
                path,
                reason=f"mandatory filter {slot.slot_id} join path",
                candidate_by_table=candidate_by_table,
                slot_by_id=slot_by_id,
                commitments=commitments,
                committed_keys=committed_keys,
                uncovered=uncovered,
                promotion_trace=promotion_trace,
                ordered=sorted(candidate_by_table.values(), key=_try_order_key),
                join_index=join_index,
            )
            if key in committed_keys:
                continue
        closed = _covered_ids(candidate, uncovered)
        named_slots = list(dict.fromkeys([slot.slot_id] + closed))
        evidence = _evidence_for(candidate, named_slots)
        commitments.append(SchemaCommitment(
            table=table,
            covers_slots=named_slots,
            evidence=evidence or ["mandatory_filter:join_table"],
            hard=False,
            commit_reason="mandatory_join",
        ))
        committed_keys.add(key)
        _mark_committed(candidate)
        _close_slots(slot_by_id, closed, table, uncovered, candidate)
        slot.status = "covered"
        slot.covered_by = table
        promotion_trace.append(PromotionEvent(
            table=table,
            action="mandatory",
            reason=f"mandatory filter {slot.slot_id} requires join table",
            slots_closed=named_slots,
        ))
    return True


def _grow_disconnected_bridges(
    candidate_by_table: dict[str, SchemaCandidate],
    slot_by_id: dict[str, RequirementSlot],
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
) -> bool:
    """Grow bounded join hops so already-committed tables form one slice.

    ``JoinIndex.connected`` is induced: ``customers`` plus ``order_items`` is
    disconnected even when ``orders`` sits on an authorizable path. Insert
    those bridges when a path exists. When no bounded path exists, extras
    are dropped later, keeping the subject table.
    """
    max_rounds = max(len(candidate_by_table), 1)
    for _ in range(max_rounds):
        if _is_connected(_commitment_tables(commitments), join_index):
            return True
        components = _induced_components(
            _commitment_tables(commitments),
            join_index,
        )
        if len(components) < 2:
            return True
        path = _shortest_bridge_path(join_index, components)
        if path is None:
            return True
        if not _commit_grow_hops(
            path,
            reason="bounded grow to connect committed tables",
            candidate_by_table=candidate_by_table,
            slot_by_id=slot_by_id,
            commitments=commitments,
            committed_keys=committed_keys,
            uncovered=uncovered,
            promotion_trace=promotion_trace,
            ordered=sorted(candidate_by_table.values(), key=_try_order_key),
            join_index=join_index,
        ):
            return True
    return True


def _induced_components(
    tables: Sequence[str],
    join_index: JoinIndex,
) -> list[list[str]]:
    unique = list(dict.fromkeys(table for table in tables if table))
    assigned: set[str] = set()
    components: list[list[str]] = []
    by_key = {_table_key(table): table for table in unique}
    wanted = set(by_key)
    for start in unique:
        start_key = _table_key(start)
        if start_key in assigned:
            continue
        members = [start]
        member_keys = {start_key}
        pending = [start]
        while pending:
            current = pending.pop()
            try:
                neighbors = list(join_index.neighbors(current))
            except Exception:
                neighbors = []
            for neighbor in neighbors:
                nkey = _table_key(neighbor)
                if nkey not in wanted or nkey in member_keys:
                    continue
                live = by_key[nkey]
                member_keys.add(nkey)
                members.append(live)
                pending.append(live)
        assigned.update(member_keys)
        components.append(members)
    return components


def _shortest_bridge_path(
    join_index: JoinIndex,
    components: Sequence[Sequence[str]],
) -> list[str] | None:
    if len(components) < 2:
        return None
    base = list(components[0])
    best: list[str] | None = None
    for other in components[1:]:
        for target in other:
            path = _shortest_path(join_index, base, target)
            if path is None:
                continue
            if best is None or len(path) < len(best):
                best = path
    return best


def _commit_grow_hops(
    hops: Sequence[str],
    *,
    reason: str,
    candidate_by_table: dict[str, SchemaCandidate],
    slot_by_id: dict[str, RequirementSlot],
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    promotion_trace: list[PromotionEvent],
    ordered: Sequence[SchemaCandidate],
    join_index: JoinIndex,
) -> int:
    added = 0
    for hop in hops:
        if _table_key(hop) in committed_keys:
            continue
        hop_candidate = candidate_by_table.get(_table_key(hop))
        table = hop_candidate.table if hop_candidate is not None else hop
        closed = _closable_ids(
            hop_candidate,
            uncovered,
            slot_by_id,
            ordered,
            committed_keys,
            _commitment_tables(commitments),
            join_index,
        )
        commitments.append(_make_commitment(
            table,
            hop_candidate,
            closed,
            hard=False,
            reason="grow",
        ))
        committed_keys.add(_table_key(hop))
        _mark_committed(hop_candidate)
        _close_slots(slot_by_id, closed, table, uncovered, hop_candidate)
        promotion_trace.append(PromotionEvent(
            table=table,
            action="grow",
            reason=reason,
            slots_closed=closed,
        ))
        added += 1
    return added


def _drop_disconnected_extras(
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    slot_by_id: dict[str, RequirementSlot],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
    candidates: Sequence[SchemaCandidate],
    *,
    keep_hard_precommits: bool = False,
) -> None:
    """Drop tables not in the subject's induced component.

    Unproved extras stay unbound for SQL gen instead of becoming a cartesian.
    When ``keep_hard_precommits`` is set (Spice federation), hard commitments
    stay even without an authorizable local join path.
    """
    tables = _commitment_tables(commitments)
    if _is_connected(tables, join_index):
        return
    keep = keep_connected_subject(tables, join_index)
    keep_keys = {_table_key(table) for table in keep}
    if keep_hard_precommits:
        for item in commitments:
            if item.hard:
                keep_keys.add(_table_key(item.table))
    dropped = [
        item for item in commitments if _table_key(item.table) not in keep_keys
    ]
    if not dropped:
        return
    commitments[:] = [
        item for item in commitments if _table_key(item.table) in keep_keys
    ]
    committed_keys.intersection_update(keep_keys)
    kept_covers = {
        slot_id for item in commitments for slot_id in item.covers_slots
    }
    candidate_by_key = {
        _table_key(candidate.table): candidate for candidate in candidates
    }
    for item in dropped:
        for slot_id in item.covers_slots:
            if slot_id in kept_covers:
                continue
            slot = slot_by_id.get(slot_id)
            if slot is None:
                continue
            slot.status = "uncovered"
            slot.covered_by = None
            slot.covered_column = None
            uncovered.add(slot_id)
        candidate = candidate_by_key.get(_table_key(item.table))
        if candidate is not None:
            candidate.status = "pruned"
            candidate.demotion_reason = "disconnected extra"
        promotion_trace.append(PromotionEvent(
            table=item.table,
            action="demote",
            reason="disconnected extra; keep subject table",
            slots_closed=[],
        ))


def _prune_soft_federation_extras(
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    slot_by_id: dict[str, RequirementSlot],
    promotion_trace: list[PromotionEvent],
    candidates: Sequence[SchemaCandidate],
) -> None:
    """Spice federation: drop soft adjuncts when 2+ hard precommits remain.

    Cross-engine hard pairs already express the intended join. Soft tables grown
    only as label/settings adjuncts (e.g. ``user_last_seen``) are not needed and
    trigger clarify. Soft tables that uniquely close a hard slot the hard pair
    cannot cover (e.g. ``order_items`` for ``metric:spending``) are kept.
    """
    hard_items = [item for item in commitments if item.hard]
    if len(hard_items) < 2:
        return
    hard_keys = {_table_key(item.table) for item in hard_items}
    hard_covers = {
        slot_id for item in hard_items for slot_id in item.covers_slots
    }
    soft_items = [
        item for item in commitments if _table_key(item.table) not in hard_keys
    ]
    if not soft_items:
        return

    keep_soft: list[SchemaCommitment] = []
    drop_soft: list[SchemaCommitment] = []
    for item in soft_items:
        unique_hard = [
            slot_id
            for slot_id in item.covers_slots
            if slot_id not in hard_covers
            and (slot := slot_by_id.get(slot_id)) is not None
            and slot.hardness == "hard"
        ]
        if unique_hard:
            keep_soft.append(item)
        else:
            drop_soft.append(item)

    if not drop_soft:
        return

    commitments[:] = [*hard_items, *keep_soft]
    committed_keys.clear()
    committed_keys.update(_table_key(item.table) for item in commitments)
    kept_covers = {
        slot_id for item in commitments for slot_id in item.covers_slots
    }
    candidate_by_key = {
        _table_key(candidate.table): candidate for candidate in candidates
    }
    for item in drop_soft:
        for slot_id in item.covers_slots:
            if slot_id in kept_covers:
                continue
            slot = slot_by_id.get(slot_id)
            if slot is None:
                continue
            slot.status = "uncovered"
            slot.covered_by = None
            slot.covered_column = None
            uncovered.add(slot_id)
        candidate = candidate_by_key.get(_table_key(item.table))
        if candidate is not None:
            candidate.status = "pruned"
            candidate.demotion_reason = "spice federation soft adjunct"
        promotion_trace.append(PromotionEvent(
            table=item.table,
            action="demote",
            reason="spice federation; keep hard precommits only",
            slots_closed=[],
        ))


def _cover_status(
    hard_slots: Sequence[RequirementSlot],
    commitments: Sequence[SchemaCommitment],
    uncovered: set[str],
    candidates: Sequence[SchemaCandidate],
) -> CommitmentStatus:
    """Abstain only when nothing is committed.

    Unbound leftover slots are SQL-gen hints. Empty uncovered with empty
    commitments (no hard slots) is success.
    """
    del hard_slots, candidates
    if not commitments:
        return "abstain" if uncovered else "success"
    return "success"


def _finish(
    slots: list[RequirementSlot],
    candidates: list[SchemaCandidate],
    commitments: list[SchemaCommitment],
    promotion_trace: list[PromotionEvent],
    status: CommitmentStatus,
    uncovered: set[str],
    join_index: JoinIndex,
    *,
    prune: bool = True,
    clarify_options: list[dict] | None = None,
) -> SolveResult:
    if prune:
        committed_tables = _commitment_tables(commitments)
        for candidate in candidates:
            if candidate.status == "committed":
                continue
            remaining_coverage = set(candidate.slots_coverable) & uncovered
            if remaining_coverage:
                reason = "not_selected"
            elif candidate.slots_coverable:
                reason = "no_uncovered_slot"
            else:
                reason = "no_hard_slot_coverage"
            candidate.status = "pruned"
            candidate.demotion_reason = reason
            promotion_trace.append(PromotionEvent(
                table=candidate.table,
                action="demote",
                reason=reason,
                slots_closed=[],
            ))
    return SolveResult(
        slots=slots,
        candidates=candidates,
        commitments=commitments,
        promotion_trace=promotion_trace,
        commitment_status=status,
        uncovered_slot_ids=_ordered_uncovered_ids(slots, uncovered),
        clarify_options=list(clarify_options or []),
    )


def _reset_inputs(
    slots: list[RequirementSlot],
    candidates: list[SchemaCandidate],
) -> None:
    for slot in slots:
        slot.status = "uncovered"
        slot.covered_by = None
        slot.covered_column = None
    for candidate in candidates:
        candidate.status = "candidate"
        candidate.demotion_reason = None


def _make_commitment(
    table: str,
    candidate: SchemaCandidate | None,
    closed: list[str],
    *,
    hard: bool,
    reason: CommitReason,
) -> SchemaCommitment:
    return SchemaCommitment(
        table=table,
        covers_slots=closed,
        evidence=_evidence_for(candidate, closed),
        hard=hard,
        commit_reason=reason,
    )


def _evidence_for(
    candidate: SchemaCandidate | None,
    slot_ids: Iterable[str],
) -> list[str]:
    if candidate is None:
        return []
    evidence: list[str] = []
    for slot_id in slot_ids:
        for tag in candidate.cover_evidence.get(slot_id, []):
            if tag not in evidence:
                evidence.append(tag)
    return evidence


def _covered_ids(
    candidate: SchemaCandidate | None,
    uncovered: set[str],
) -> list[str]:
    if candidate is None:
        return []
    return [slot_id for slot_id in candidate.slots_coverable if slot_id in uncovered]


def _close_slots(
    slot_by_id: dict[str, RequirementSlot],
    closed: Iterable[str],
    table: str,
    uncovered: set[str],
    candidate: SchemaCandidate | None = None,
) -> None:
    for slot_id in closed:
        slot = slot_by_id.get(slot_id)
        if slot is not None:
            slot.status = "covered"
            slot.covered_by = table
            for evidence in (candidate.cover_evidence.get(slot_id, []) if candidate else []):
                if evidence.startswith("column:"):
                    slot.covered_column = evidence.split(":", 1)[1]
                    break
        uncovered.discard(slot_id)


def _mark_committed(candidate: SchemaCandidate | None) -> None:
    if candidate is not None:
        candidate.status = "committed"
        candidate.demotion_reason = None


def _commitment_tables(commitments: list[SchemaCommitment]) -> list[str]:
    return [commitment.table for commitment in commitments]


def _remaining_slots_reachable(
    candidate: SchemaCandidate,
    ordered: list[SchemaCandidate],
    committed_keys: set[str],
    uncovered: set[str],
    committed_tables: list[str],
    join_index: JoinIndex,
    excluded_keys: set[str],
    slot_by_id: dict[str, RequirementSlot],
) -> bool:
    """False when picking ``candidate`` cannot finish remaining slots on a join path.

    Used to rank connected completions. An isolated high-RRF cover is skipped
    when another candidate can still reach the leftover tables. Unconnected
    leftover coverage is committed later; this check does not veto that path.
    """
    remaining = set(uncovered) - set(_closable_ids(
        candidate,
        uncovered,
        slot_by_id,
        ordered,
        committed_keys,
        committed_tables,
        join_index,
    ))
    remaining = _coverage_uncovered(remaining, slot_by_id)
    if not remaining:
        return True
    start = list(committed_tables) + [candidate.table]
    start_keys = {_table_key(table) for table in start}
    for slot_id in remaining:
        covers = [
            item
            for item in ordered
            if _table_key(item.table) not in start_keys
            and _table_key(item.table) not in excluded_keys
            and slot_id in item.slots_coverable
        ]
        if not covers:
            return False
        if not any(
            _path_reachable(join_index, start, item.table) for item in covers
        ):
            return False
    return True


def _shortest_path(
    join_index: JoinIndex,
    sources: Sequence[str],
    target: str,
    *,
    max_hops: int = _MAX_GROW_HOPS,
) -> list[str] | None:
    """Intermediates plus ``target``, or None if no bounded path exists."""
    target_key = _table_key(target)
    if not target_key:
        return None
    source_names = [table for table in sources if table]
    if any(_table_key(table) == target_key for table in source_names):
        return []
    if not source_names:
        return [target]

    parent: dict[str, str | None] = {}
    hops: dict[str, int] = {}
    pending: deque[str] = deque()
    for source in source_names:
        key = _table_key(source)
        if key in parent:
            continue
        parent[key] = None
        hops[key] = 0
        pending.append(source)

    found: str | None = None
    while pending:
        current = pending.popleft()
        current_key = _table_key(current)
        if hops[current_key] >= max_hops:
            continue
        try:
            neighbors = list(join_index.neighbors(current))
        except Exception:
            neighbors = []
        for neighbor in neighbors:
            neighbor_key = _table_key(neighbor)
            if not neighbor_key or neighbor_key in parent:
                continue
            parent[neighbor_key] = current
            hops[neighbor_key] = hops[current_key] + 1
            if neighbor_key == target_key:
                found = neighbor
                pending.clear()
                break
            pending.append(neighbor)

    if found is None:
        return None
    chain = [found]
    prev = parent.get(target_key)
    while prev is not None:
        chain.append(prev)
        prev = parent.get(_table_key(prev))
    chain.reverse()
    return chain[1:]


def _is_connected(tables: Sequence[str], join_index: JoinIndex) -> bool:
    unique = list(dict.fromkeys(table for table in tables if table))
    return len(unique) <= 1 or bool(join_index.connected(unique))


def _try_order_key(candidate: SchemaCandidate) -> tuple[float, float, str]:
    return (-candidate.rrf_score, -(candidate.likelihood or 0.0), candidate.table.lower())


def _score(candidate: SchemaCandidate) -> tuple[float, float]:
    return candidate.rrf_score, candidate.likelihood or 0.0


def _table_key(table: str) -> str:
    return qualified_ident(table)


def _coverage_uncovered(
    uncovered: Iterable[str],
    slot_by_id: Mapping[str, RequirementSlot],
) -> set[str]:
    """Hard slots that may still grow a table.

    Time, count(*), and time-grain are SQL-derived: they stay unbound for
    SQL gen instead of adding a second table.
    """
    growable: set[str] = set()
    for slot_id in uncovered:
        slot = slot_by_id.get(slot_id)
        if slot is None or not is_sql_derived_slot(slot):
            growable.add(slot_id)
    return growable


def _commit_top_rrf_fallback(
    ordered: Sequence[SchemaCandidate],
    candidate_by_table: dict[str, SchemaCandidate],
    slot_by_id: dict[str, RequirementSlot],
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
) -> None:
    """Commit the best retrieval hit when greedy found no entity cover."""
    del candidate_by_table
    if commitments or not ordered:
        return
    growable = _coverage_uncovered(uncovered, slot_by_id)
    covering = next(
        (item for item in ordered if _covered_ids(item, growable or uncovered)),
        None,
    )
    candidate = covering or ordered[0]
    closed = _closable_ids(
        candidate,
        uncovered,
        slot_by_id,
        ordered,
        committed_keys,
        _commitment_tables(commitments),
        join_index,
    )
    commitments.append(_make_commitment(
        candidate.table,
        candidate,
        closed,
        hard=False,
        reason="coverage",
    ))
    committed_keys.add(_table_key(candidate.table))
    _mark_committed(candidate)
    _close_slots(slot_by_id, closed, candidate.table, uncovered, candidate)
    promotion_trace.append(PromotionEvent(
        table=candidate.table,
        action="commit",
        reason="top RRF fallback when no non-derived cover",
        slots_closed=closed,
    ))


def _ordered_uncovered_ids(
    slots: Iterable[RequirementSlot],
    uncovered: set[str],
) -> list[str]:
    return [slot.slot_id for slot in slots if slot.slot_id in uncovered]


def _slot_strength(candidate: SchemaCandidate | None, slot_id: str) -> int:
    if candidate is None:
        return 0
    return cover_strength(candidate.cover_evidence.get(slot_id, []))


def _path_reachable(
    join_index: JoinIndex,
    sources: Sequence[str],
    target: str,
) -> bool:
    if _is_connected(list(sources) + [target], join_index):
        return True
    return _shortest_path(join_index, sources, target) is not None


def _uncommitted_covers(
    slot_id: str,
    ordered: Sequence[SchemaCandidate],
    committed_keys: set[str],
    *,
    exclude_key: str = "",
) -> list[SchemaCandidate]:
    return [
        candidate
        for candidate in ordered
        if _table_key(candidate.table) not in committed_keys
        and _table_key(candidate.table) != exclude_key
        and slot_id in candidate.slots_coverable
    ]


def _closable_ids(
    candidate: SchemaCandidate | None,
    uncovered: set[str],
    slot_by_id: dict[str, RequirementSlot],
    ordered: Sequence[SchemaCandidate],
    committed_keys: set[str],
    committed_tables: Sequence[str],
    join_index: JoinIndex,
) -> list[str]:
    """Slots this candidate may close now.

    A non-count metric stays open when a grow-reachable uncommitted candidate
    covers it with strictly higher evidence strength, or with equal strength
    on a different column (different table when both lack a column tag).
    """
    covered = _covered_ids(candidate, uncovered)
    if candidate is None:
        return covered
    closable: list[str] = []
    my_key = _table_key(candidate.table)
    sources = list(committed_tables) + [candidate.table]
    subject_ids = _subject_slot_ids(slot_by_id)
    entity_tables = _entity_covering_tables(ordered, subject_ids)
    for slot_id in covered:
        slot = slot_by_id.get(slot_id)
        if slot is not None and slot.slot_type == "metric" and not is_count_metric(slot):
            my_strength = _slot_strength(candidate, slot_id)
            others = _uncommitted_covers(
                slot_id, ordered, committed_keys, exclude_key=my_key
            )
            if any(
                _slot_strength(other, slot_id) > my_strength
                and _path_reachable(join_index, sources, other.table)
                for other in others
            ):
                continue
            if any(
                _slot_strength(other, slot_id) == my_strength
                and _path_reachable(join_index, sources, other.table)
                and _different_metric_column_home(candidate, other, slot_id)
                for other in others
            ):
                continue
            closable.append(slot_id)
            continue
        if (
            slot is not None
            and slot.slot_type == "dimension"
            and not is_sql_derived_slot(slot)
        ):
            bind = _subject_bind(
                candidate, subject_ids, entity_tables, join_index
            )
            bound_covers = _bound_dimension_covers(
                slot_id, ordered, subject_ids, entity_tables, join_index
            )
            if bound_covers and bind not in {"on_subject", "hop1_subject"}:
                continue
            closable.append(slot_id)
            continue
        closable.append(slot_id)
    return closable


def _equal_strength_metric_ambiguity(
    candidate: SchemaCandidate,
    uncovered: set[str],
    slot_by_id: dict[str, RequirementSlot],
    ordered: Sequence[SchemaCandidate],
    committed_keys: set[str],
    committed_tables: Sequence[str],
    join_index: JoinIndex,
    excluded_keys: set[str],
) -> list[dict]:
    """Options when two viable column homes share the same max metric strength.

    Isolated covers that cannot finish remaining slots (for example a
    disconnected review table) are not alternatives. Two standalone
    disconnected facts that each complete a metric-only obligation are.
    Empty means not ambiguous.
    """
    if _table_key(candidate.table) in committed_keys:
        return []
    my_key = _table_key(candidate.table)
    for slot_id in _covered_ids(candidate, uncovered):
        slot = slot_by_id.get(slot_id)
        if slot is None or slot.slot_type != "metric" or is_count_metric(slot):
            continue
        my_strength = _slot_strength(candidate, slot_id)
        options = [_clarify_option(candidate, slot_id, "")]
        for other in _uncommitted_covers(
            slot_id, ordered, committed_keys, exclude_key=my_key
        ):
            if _slot_strength(other, slot_id) != my_strength:
                continue
            if _table_key(other.table) in excluded_keys:
                continue
            if committed_tables:
                other_reachable = _path_reachable(
                    join_index, list(committed_tables), other.table
                )
                candidate_reachable = _path_reachable(
                    join_index, list(committed_tables), candidate.table
                )
                if candidate_reachable and not other_reachable:
                    continue
            if not _remaining_slots_reachable(
                other,
                list(ordered),
                committed_keys,
                uncovered,
                list(committed_tables),
                join_index,
                excluded_keys,
                slot_by_id,
            ):
                continue
            options.append(_clarify_option(other, slot_id, ""))
        if len(options) > 1:
            return options
    return []


def _different_metric_column_home(
    candidate: SchemaCandidate,
    other: SchemaCandidate,
    slot_id: str,
) -> bool:
    """True when equal-strength covers point at different columns or tables."""
    mine = _column_from_evidence(candidate, slot_id)
    theirs = _column_from_evidence(other, slot_id)
    if mine and theirs:
        return mine.lower() != theirs.lower()
    if not mine and not theirs:
        return _table_key(candidate.table) != _table_key(other.table)
    return True


def _column_from_evidence(candidate: SchemaCandidate, slot_id: str) -> str | None:
    for tag in candidate.cover_evidence.get(slot_id, []):
        if tag.startswith("column:"):
            return tag.split(":", 1)[1]
    return None


def _decision_clarify_options(
    decision: _CandidateDecision,
    uncovered: set[str],
    hard_slots: Sequence[RequirementSlot],
    slot_id: str | None = None,
) -> list[dict]:
    """Structured options for a tied candidate decision.

    Without these the clarify status reaches the interrupt with no options and
    degrades into a free-text "which table?" prompt, whose answer cannot bind a
    durable slot resolution.
    """
    options: list[dict] = []
    for candidate in decision.ambiguous_candidates:
        target = slot_id
        if not target:
            covered = set(_covered_ids(candidate, uncovered))
            target = next(
                (
                    candidate_slot_id
                    for candidate_slot_id in _ordered_uncovered_ids(hard_slots, uncovered)
                    if candidate_slot_id in covered
                ),
                "",
            )
        if not target:
            continue
        option = _clarify_option(candidate, target, "")
        if option not in options:
            options.append(option)
    return options


def _log_clarify_alternatives(
    promotion_trace: list[PromotionEvent],
    options: list[dict],
) -> None:
    """Record runner-up schema bindings for SQL-gen context; winner is options[0]."""
    for option in options[1:]:
        table = str(option.get("table") or "").strip()
        if not table:
            continue
        column = str(option.get("column") or "").strip()
        slot_id = str(option.get("slot_id") or "").strip()
        detail = f"{slot_id}:{table}.{column}" if column else f"{slot_id}:{table}"
        promotion_trace.append(PromotionEvent(
            table=table,
            action="demote",
            reason=f"schema_alternative:{detail}",
            slots_closed=[slot_id] if slot_id else [],
        ))


def _log_schema_alternatives(
    promotion_trace: list[PromotionEvent],
    alternatives: Sequence[SchemaCandidate],
) -> None:
    """Record tied cover runner-ups when the solver commits the try-order winner."""
    for candidate in alternatives:
        promotion_trace.append(PromotionEvent(
            table=candidate.table,
            action="demote",
            reason="schema_alternative:tied_cover",
            slots_closed=[],
        ))


def _clarify_option(candidate: SchemaCandidate, slot_id: str, bind: str) -> dict:
    column = _column_from_evidence(candidate, slot_id) or ""
    return enrich_clarify_option({
        "table": candidate.table,
        "column": column,
        "bind": bind,
        "slot_id": slot_id,
    })


def _maybe_commit_resolved_ambiguity(
    options: list[dict],
    resolved_commitments: Mapping[str, Mapping[str, str]] | None,
    candidate_by_table: dict[str, SchemaCandidate],
    slot_by_id: dict[str, RequirementSlot],
    uncovered: set[str],
    ordered: Sequence[SchemaCandidate],
    committed_keys: set[str],
    commitments: list[SchemaCommitment],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
) -> bool:
    """Commit the durable slot resolution instead of re-asking. Return True if committed."""
    chosen = match_resolved_option(options, resolved_commitments)
    if chosen is None:
        return False
    table = str(chosen.get("table") or "").strip()
    candidate = candidate_by_table.get(_table_key(table))
    if candidate is None or _table_key(table) in committed_keys:
        return False
    closed = _closable_ids(
        candidate,
        uncovered,
        slot_by_id,
        ordered,
        committed_keys,
        _commitment_tables(commitments),
        join_index,
    )
    if not closed:
        return False
    commitments.append(_make_commitment(
        candidate.table,
        candidate,
        closed,
        hard=False,
        reason="coverage",
    ))
    committed_keys.add(_table_key(candidate.table))
    _mark_committed(candidate)
    _close_slots(slot_by_id, closed, candidate.table, uncovered, candidate)
    promotion_trace.append(PromotionEvent(
        table=candidate.table,
        action="commit",
        reason="resolved_commitment",
        slots_closed=closed,
    ))
    return True


def _subject_slot_ids(slot_by_id: dict[str, RequirementSlot]) -> set[str]:
    return {slot.slot_id for slot in subject_entity_slots(slot_by_id.values())}


def _entity_covering_tables(
    ordered: Sequence[SchemaCandidate],
    subject_ids: set[str],
) -> list[str]:
    return [
        candidate.table
        for candidate in ordered
        if subject_ids & set(candidate.slots_coverable)
    ]


def _subject_bind(
    candidate: SchemaCandidate,
    subject_ids: set[str],
    entity_tables: Sequence[str],
    join_index: JoinIndex,
) -> str:
    if subject_ids & set(candidate.slots_coverable):
        return "on_subject"
    if entity_tables and _is_one_hop(join_index, entity_tables, candidate.table):
        return "hop1_subject"
    return "unbound"


def _grain_owner(
    candidate: SchemaCandidate,
    subject_ids: set[str],
    entity_tables: Sequence[str],
    join_index: JoinIndex,
) -> str | None:
    bind = _subject_bind(candidate, subject_ids, entity_tables, join_index)
    if bind == "on_subject":
        return candidate.table
    if bind == "hop1_subject":
        for table in entity_tables:
            if _is_one_hop(join_index, [table], candidate.table):
                return table
    return None


def _bound_dimension_covers(
    slot_id: str,
    ordered: Sequence[SchemaCandidate],
    subject_ids: set[str],
    entity_tables: Sequence[str],
    join_index: JoinIndex,
) -> list[SchemaCandidate]:
    bound: list[SchemaCandidate] = []
    for item in ordered:
        if slot_id not in item.slots_coverable:
            continue
        bind = _subject_bind(item, subject_ids, entity_tables, join_index)
        if bind in {"on_subject", "hop1_subject"}:
            bound.append(item)
    return bound


def _different_grain(
    candidate: SchemaCandidate,
    other: SchemaCandidate,
    slot_id: str,
    subject_ids: set[str],
    entity_tables: Sequence[str],
    join_index: JoinIndex,
) -> bool:
    """True when two allowed covers name distinct grains.

    Same column name on two owners is distinct. Unbound covers on different
    tables are distinct even when the column name matches.
    """
    mine_col = _column_from_evidence(candidate, slot_id)
    theirs_col = _column_from_evidence(other, slot_id)
    mine_owner = _grain_owner(candidate, subject_ids, entity_tables, join_index)
    theirs_owner = _grain_owner(other, subject_ids, entity_tables, join_index)
    if mine_owner and theirs_owner:
        if _table_key(mine_owner) != _table_key(theirs_owner):
            return True
        if mine_col and theirs_col:
            return mine_col.lower() != theirs_col.lower()
        return _table_key(candidate.table) != _table_key(other.table)
    if mine_col and theirs_col and mine_col.lower() != theirs_col.lower():
        return True
    return _table_key(candidate.table) != _table_key(other.table)


def _grain_ambiguity(
    candidate: SchemaCandidate,
    uncovered: set[str],
    slot_by_id: dict[str, RequirementSlot],
    ordered: Sequence[SchemaCandidate],
    committed_keys: set[str],
    committed_tables: Sequence[str],
    join_index: JoinIndex,
    excluded_keys: set[str],
) -> list[dict]:
    """Options when two allowed covers name distinct non-time dimension grains.

    Does not require equal RRF scores. Mixed bound/unbound pairs are not
    alternatives. Empty means not ambiguous.
    """
    if _table_key(candidate.table) in committed_keys:
        return []
    my_key = _table_key(candidate.table)
    subject_ids = _subject_slot_ids(slot_by_id)
    entity_tables = _entity_covering_tables(ordered, subject_ids)
    for slot_id in _covered_ids(candidate, uncovered):
        slot = slot_by_id.get(slot_id)
        if (
            slot is None
            or slot.slot_type != "dimension"
            or is_sql_derived_slot(slot)
        ):
            continue
        my_bind = _subject_bind(
            candidate, subject_ids, entity_tables, join_index
        )
        bound_covers = _bound_dimension_covers(
            slot_id, ordered, subject_ids, entity_tables, join_index
        )
        if bound_covers and my_bind not in {"on_subject", "hop1_subject"}:
            continue
        options = [_clarify_option(candidate, slot_id, my_bind)]
        for other in _uncommitted_covers(
            slot_id, ordered, committed_keys, exclude_key=my_key
        ):
            other_bind = _subject_bind(
                other, subject_ids, entity_tables, join_index
            )
            if bound_covers and other_bind not in {"on_subject", "hop1_subject"}:
                continue
            my_bound = my_bind in {"on_subject", "hop1_subject"}
            other_bound = other_bind in {"on_subject", "hop1_subject"}
            if my_bound != other_bound:
                continue
            if not _different_grain(
                candidate,
                other,
                slot_id,
                subject_ids,
                entity_tables,
                join_index,
            ):
                continue
            if _table_key(other.table) in excluded_keys:
                continue
            if committed_tables and not _path_reachable(
                join_index, list(committed_tables), other.table
            ):
                continue
            if not _remaining_slots_reachable(
                other,
                list(ordered),
                committed_keys,
                uncovered,
                list(committed_tables),
                join_index,
                excluded_keys,
                slot_by_id,
            ):
                continue
            options.append(_clarify_option(other, slot_id, other_bind))
        if len(options) > 1:
            return options
    return []


def _candidate_has_column(candidate: SchemaCandidate, column: str) -> bool:
    names = [hit.column for hit in candidate.column_hits]
    return match_ident(column, names) is not None


def _committed_has_column(
    column: str,
    committed_keys: set[str],
    candidate_by_table: dict[str, SchemaCandidate],
) -> bool:
    return any(
        _candidate_has_column(candidate, column)
        for key, candidate in candidate_by_table.items()
        if key in committed_keys
    )


def _is_one_hop(
    join_index: JoinIndex,
    committed_tables: Sequence[str],
    table: str,
) -> bool:
    for committed in committed_tables:
        try:
            neighbors = list(join_index.neighbors(committed))
        except Exception:
            neighbors = []
        if match_ident(table, neighbors) is not None:
            return True
        try:
            reverse = list(join_index.neighbors(table))
        except Exception:
            reverse = []
        if match_ident(committed, reverse) is not None:
            return True
    return False


def _grow_label_adjuncts(
    catalog: QuerySchemaCatalog | None,
    candidate_by_table: dict[str, SchemaCandidate],
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
) -> None:
    """Grow 1:1 label neighbors of already-committed tables.

    Snapshot the committed set so adjuncts-of-adjuncts are not grown.
    """
    if catalog is None:
        return
    known = [candidate.table for candidate in candidate_by_table.values()]
    snapshot = list(commitments)
    for commitment in snapshot:
        try:
            neighbors = list(join_index.neighbors(commitment.table))
        except Exception:
            neighbors = []
        for neighbor in neighbors:
            matched = match_ident(neighbor, known)
            if matched is None:
                continue
            if _table_key(matched) in committed_keys:
                continue
            candidate = candidate_by_table.get(_table_key(matched))
            if candidate is None:
                continue
            if not _is_label_adjunct(
                matched, commitment.table, catalog, candidate, join_index
            ):
                continue
            commitments.append(_make_commitment(
                candidate.table,
                candidate,
                [],
                hard=False,
                reason="label_adjunct",
            ))
            committed_keys.add(_table_key(candidate.table))
            _mark_committed(candidate)
            promotion_trace.append(PromotionEvent(
                table=candidate.table,
                action="grow",
                reason="label_adjunct",
                slots_closed=[],
            ))


def _is_label_adjunct(
    neighbor: str,
    parent: str,
    catalog: QuerySchemaCatalog | None,
    candidate: SchemaCandidate | None,
    join_index: JoinIndex,
) -> bool:
    """True when ``neighbor`` is a 1:1 label lookup of ``parent``."""
    del join_index
    if catalog is None or candidate is None:
        return False
    tbl = catalog.get_table(neighbor)
    if tbl is None:
        return False
    join_cols = _n_join_columns(catalog, neighbor, parent)
    if not join_cols:
        return False
    if not _join_cols_are_unique_key(tbl, join_cols):
        return False
    if not _has_label_like_column(tbl, candidate):
        return False
    if _adjunct_has_metric_role(tbl, candidate):
        return False
    return True


def _n_join_columns(
    catalog: QuerySchemaCatalog,
    neighbor: str,
    parent: str,
) -> list[str] | None:
    n_key = catalog_ident(neighbor)
    t_key = catalog_ident(parent)
    if not n_key or n_key == t_key:
        return None
    for fk in catalog.fks_involving(neighbor):
        left_key = catalog_ident(fk.left_table)
        right_key = catalog_ident(fk.right_table)
        if {left_key, right_key} != {n_key, t_key}:
            continue
        if left_key == n_key:
            return list(fk.left_columns)
        return list(fk.right_columns)
    return None


def _join_cols_are_unique_key(tbl: CatalogTable, join_cols: Sequence[str]) -> bool:
    join_set = {canon_ident(col) for col in join_cols if col}
    if not join_set:
        return False
    pk_set = {canon_ident(col) for col in tbl.primary_key if col}
    if pk_set and join_set == pk_set:
        return True
    for unique_key in tbl.unique_keys:
        if join_set == {canon_ident(col) for col in unique_key if col}:
            return True
    if len(join_set) != 1:
        return False
    # Composite PK members are also flagged is_unique on the catalog column.
    # A subset join against that composite key is not 1:1.
    if pk_set and len(pk_set) > 1:
        return False
    column = tbl.get_column(next(col for col in join_cols if col))
    if column is None:
        return False
    return bool(column.is_primary_key or column.is_unique)


def _has_label_like_column(tbl: CatalogTable, candidate: SchemaCandidate) -> bool:
    for column in tbl.columns.values():
        folded = _fold_tokens(column.name)
        if column.semantic_label:
            folded.update(_fold_tokens(column.semantic_label))
        if folded & LABEL_COLUMN_TOKENS:
            return True
    for hit in candidate.column_hits:
        folded = _fold_tokens(hit.column)
        if hit.semantic_label:
            folded.update(_fold_tokens(hit.semantic_label))
        if folded & LABEL_COLUMN_TOKENS:
            return True
    return False


def _adjunct_has_metric_role(tbl: CatalogTable, candidate: SchemaCandidate) -> bool:
    if has_metric_role_column(candidate):
        return True
    return any(
        (column.role or "").lower() == "metric" for column in tbl.columns.values()
    )


def _unique_grow_target(
    owners: Sequence[SchemaCandidate],
    committed_tables: Sequence[str],
    join_index: JoinIndex,
) -> SchemaCandidate | None:
    reachable = [
        candidate
        for candidate in owners
        if _path_reachable(join_index, committed_tables, candidate.table)
    ]
    if not reachable:
        return None
    hop1 = [
        candidate
        for candidate in reachable
        if _is_one_hop(join_index, committed_tables, candidate.table)
    ]
    if len(hop1) == 1:
        return hop1[0]
    if len(reachable) == 1:
        return reachable[0]
    return None


def _grow_column_completeness(
    hard_slots: Sequence[RequirementSlot],
    candidate_by_table: dict[str, SchemaCandidate],
    ordered: Sequence[SchemaCandidate],
    slot_by_id: dict[str, RequirementSlot],
    commitments: list[SchemaCommitment],
    committed_keys: set[str],
    uncovered: set[str],
    promotion_trace: list[PromotionEvent],
    join_index: JoinIndex,
) -> None:
    """Grow the table that actually holds a covered or leftover column.

    SQL-derived leftovers (time grains, count(*), over time) do not add
    tables. Event timestamps still grow when a named ``covered_column`` is
    missing on the committed set and lives on a unique neighbor. A covered
    column that is not on any committed table is a lying cover: grow the
    owner or unblock the slot. Leftover non-count metrics still grow a
    unique owner.
    """
    for slot in hard_slots:
        column = slot.covered_column
        if column and _committed_has_column(column, committed_keys, candidate_by_table):
            continue
        if is_sql_derived_slot(slot) and not column:
            continue
        if column:
            owners = [
                candidate
                for candidate in ordered
                if _table_key(candidate.table) not in committed_keys
                and _candidate_has_column(candidate, column)
            ]
        elif slot.slot_id in uncovered:
            owners = [
                candidate
                for candidate in ordered
                if _table_key(candidate.table) not in committed_keys
                and slot.slot_id in candidate.slots_coverable
            ]
        else:
            continue
        committed_tables = _commitment_tables(commitments)
        chosen = _unique_grow_target(owners, committed_tables, join_index)
        if chosen is None:
            if column and slot.status == "covered":
                slot.status = "blocked"
                slot.covered_by = None
                slot.covered_column = None
                uncovered.add(slot.slot_id)
            continue
        path = _shortest_path(join_index, committed_tables, chosen.table)
        if not path:
            continue
        _commit_grow_hops(
            path,
            reason=f"column completeness for {slot.slot_id}",
            candidate_by_table=candidate_by_table,
            slot_by_id=slot_by_id,
            commitments=commitments,
            committed_keys=committed_keys,
            uncovered=uncovered,
            promotion_trace=promotion_trace,
            ordered=ordered,
            join_index=join_index,
        )

    leftover_metrics = [
        slot
        for slot in hard_slots
        if slot.slot_id in uncovered
        and slot.slot_type == "metric"
        and not is_count_metric(slot)
    ]
    if not leftover_metrics:
        return
    for slot in leftover_metrics:
        owners = [
            candidate
            for candidate in ordered
            if _table_key(candidate.table) not in committed_keys
            and slot.slot_id in candidate.slots_coverable
        ]
        if is_score_metric(slot):
            scored = [candidate for candidate in owners if has_score_column(candidate)]
            if scored:
                owners = scored
            elif not owners:
                owners = [
                    candidate
                    for candidate in ordered
                    if _table_key(candidate.table) not in committed_keys
                    and has_score_column(candidate)
                ]
        committed_tables = _commitment_tables(commitments)
        chosen = _unique_grow_target(owners, committed_tables, join_index)
        if chosen is None:
            continue
        path = _shortest_path(join_index, committed_tables, chosen.table)
        if not path:
            continue
        _commit_grow_hops(
            path,
            reason=f"column completeness for leftover metric {slot.slot_id}",
            candidate_by_table=candidate_by_table,
            slot_by_id=slot_by_id,
            commitments=commitments,
            committed_keys=committed_keys,
            uncovered=uncovered,
            promotion_trace=promotion_trace,
            ordered=ordered,
            join_index=join_index,
        )


def grow_named_tables(
    names: Sequence[str],
    *,
    slots: list[RequirementSlot],
    candidates: list[SchemaCandidate],
    commitments: list[SchemaCommitment],
    join_index: JoinIndex,
    promotion_trace: list[PromotionEvent] | None = None,
) -> int:
    """Grow a bounded path to each named table. Mutates the solve artifacts."""
    if not names:
        return 0
    slot_by_id = {slot.slot_id: slot for slot in slots if slot.hardness == "hard"}
    candidate_by_table = {_table_key(candidate.table): candidate for candidate in candidates}
    ordered = sorted(candidates, key=_try_order_key)
    committed_keys = {_table_key(item.table) for item in commitments}
    uncovered = {
        slot.slot_id
        for slot in slots
        if slot.hardness == "hard" and slot.status != "covered"
    }
    trace = promotion_trace if promotion_trace is not None else []
    added = 0
    known = [candidate.table for candidate in candidates] + [
        item.table for item in commitments
    ]
    for raw in names:
        matched = match_ident(str(raw or "").strip(), known) or str(raw or "").strip()
        if not matched or _table_key(matched) in committed_keys:
            continue
        path = _shortest_path(join_index, _commitment_tables(commitments), matched)
        if path is None and not _is_connected(
            _commitment_tables(commitments) + [matched],
            join_index,
        ):
            continue
        added += _commit_grow_hops(
            path or [matched],
            reason=f"completeness grow for leaked table {matched}",
            candidate_by_table=candidate_by_table,
            slot_by_id=slot_by_id,
            commitments=commitments,
            committed_keys=committed_keys,
            uncovered=uncovered,
            promotion_trace=trace,
            ordered=ordered,
            join_index=join_index,
        )
    return added


__all__ = ["JoinIndex", "SolveResult", "grow_named_tables", "solve_commitments"]
