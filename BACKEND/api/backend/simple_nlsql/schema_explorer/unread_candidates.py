"""Unread table candidates for explorer turn prompts (D2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from simple_nlsql.schema_explorer.completeness import (
    _aggregation_needs_summable_measure,
    metric_table_index_score,
)
from simple_nlsql.schema_explorer.merge import MergeState
from simple_nlsql.schema_explorer.ranking import _plural_variants
from simple_nlsql.schema_explorer.table_names import bare_name, read_table_names, table_in_collection
from simple_nlsql.schema_explorer.term_expand import expand_search_terms_sync

MAX_UNREAD_CANDIDATES = 8

_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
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
        "give",
        "me",
    }
)


@dataclass(frozen=True)
class UnreadCandidate:
    table: str
    reason: str  # search_hit | index_name_match | metric_table_match
    score: int


def _question_tokens(question: str, search_terms: list[str]) -> list[str]:
    tokens: list[str] = []
    source_terms = list(search_terms)
    if not source_terms:
        source_terms = expand_search_terms_sync(question)
    else:
        for term in expand_search_terms_sync(question):
            if term not in source_terms:
                source_terms.append(term)
    for term in source_terms:
        normalized = term.strip().lower()
        if len(normalized) >= 3 and normalized not in _STOP_WORDS:
            tokens.append(normalized)
    for word in re.findall(r"[a-zA-Z_]{3,}", question.lower()):
        if word not in _STOP_WORDS:
            tokens.append(word)
    return list(dict.fromkeys(tokens))


def _index_match_score(table_name: str, tokens: list[str]) -> int:
    bare = table_name.lower().strip("`")
    parts = bare.split("_")
    last = parts[-1] if parts else bare
    best = 0
    for token in tokens:
        variants = _plural_variants(token)
        if bare in variants:
            best = max(best, 3)
        elif last in variants:
            best = max(best, 2)
        elif any(part in variants for part in parts):
            best = max(best, 1)
    return best


def _search_tables_from_merge(merge_state: MergeState) -> set[str]:
    read_qualified, read_bare = read_table_names(merge_state.observed_catalog)
    unread: set[str] = set()
    for obs in merge_state.observations:
        if obs.kind != "search" or not obs.table:
            continue
        if table_in_collection(obs.table, read_qualified) or bare_name(obs.table) in read_bare:
            continue
        unread.add(obs.table)
    return unread


def _index_match_tokens(question: str, search_terms: list[str]) -> list[str]:
    return _question_tokens(question, search_terms)


def list_unread_candidates(
    *,
    merge_state: MergeState,
    effective_tables: Iterable[str],
    question: str,
    search_terms: list[str],
    search_hits_by_table: dict[str, int] | None = None,
    structured_intent: dict | None = None,
) -> list[UnreadCandidate]:
    """Unread tables: all grep hits not yet read, plus index name matches."""
    read_qualified, read_bare = read_table_names(merge_state.observed_catalog)
    index_tokens = _index_match_tokens(question, search_terms)

    hit_scores = dict(search_hits_by_table or {})
    for table in _search_tables_from_merge(merge_state):
        hit_scores.setdefault(table, 2)

    candidates: dict[str, UnreadCandidate] = {}
    for table, score in hit_scores.items():
        if table_in_collection(table, read_qualified) or bare_name(table) in read_bare:
            continue
        candidates[table] = UnreadCandidate(table=table, reason="search_hit", score=score)

    if index_tokens:
        for table in effective_tables:
            if (
                table_in_collection(table, read_qualified)
                or bare_name(table) in read_bare
                or table in candidates
                or bare_name(table) in {bare_name(key) for key in candidates}
            ):
                continue
            match_score = _index_match_score(table, index_tokens)
            if match_score <= 0:
                continue
            candidates[table] = UnreadCandidate(
                table=table,
                reason="index_name_match",
                score=match_score,
            )

    if _aggregation_needs_summable_measure(question, structured_intent):
        for table in effective_tables:
            if (
                table_in_collection(table, read_qualified)
                or bare_name(table) in read_bare
            ):
                continue
            match_score = metric_table_index_score(table)
            if match_score <= 0:
                continue
            existing = candidates.get(table)
            if existing is not None:
                if existing.reason == "search_hit":
                    continue
                if existing.score >= match_score:
                    continue
            candidates[table] = UnreadCandidate(
                table=table,
                reason="metric_table_match",
                score=match_score,
            )

    ranked = sorted(
        candidates.values(),
        key=lambda item: (
            0 if item.reason == "search_hit" else 1,
            -item.score,
            len(item.table),
            item.table,
        ),
    )
    return ranked[:MAX_UNREAD_CANDIDATES]


def format_unread_candidates_section(candidates: list[UnreadCandidate]) -> str:
    if not candidates:
        return "(none)"
    lines = [f"- {item.table} ({item.reason}) — not read" for item in candidates]
    return "\n".join(lines)
