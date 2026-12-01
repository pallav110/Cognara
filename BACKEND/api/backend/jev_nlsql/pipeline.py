"""Four-phase Jev + Luna NL→SQL query pipeline."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_typesafe import Noul, TypeSafeClassifier

from config.settings import (
    JEV_JOIN_BATCH_SIZE,
    JEV_JOIN_SCORE_THRESHOLD,
    JEV_TABLE_BATCH_SIZE,
    JEV_TABLE_CAP,
    JEV_TABLE_SCORE_THRESHOLD,
)
from jev_nlsql.cards import build_join_card, build_sql_slice, build_table_card
from jev_nlsql.graph_search import (
    are_tables_connected,
    collect_join_candidates,
    filter_redundant_self_edges,
    order_join_candidates,
    repair_selected_edges,
    tables_touched_by_cross_table_edges,
)
from jev_nlsql.jev_client import score_nouls
from services.shadow_flags import (
    jev_join_card_topology_mode,
    jev_join_connectivity_repair_mode,
    jev_join_defer_self_edges_mode,
    log_shadow_event,
)
from jev_nlsql.prompts import (
    build_phase4_regen_user_prompt,
    build_phase4_user_prompt,
    format_system_prompt,
)
from jev_nlsql.sql_checker import check_sql_against_slice, strip_sql_fences
from jev_nlsql.types import CatalogSnapshot, JoinEdge, JoinGraph
from services.sql_normalizer import normalize_sql_join_qualifiers, validate_sql_alias_scope

logger = logging.getLogger(__name__)

PHASE1_EXPAND_PROMPT = """You are a database-agnostic query analyst.
Transform the user's natural language question into an expanded, explicit requirement.

Do NOT mention any specific table names, column names, or database technologies.
Describe only:
1. The target metric or calculation (count, sum, average, trend, ranking, etc.).
2. The business entities or events involved.
3. Filters, grouping dimensions, sorting, ranking, or limits.
4. Any time window or date constraints.

Output 1-2 concise sentences.

User question: "{query}"

Expanded requirement:"""


@dataclass(frozen=True)
class PipelineConfig:
    table_score_threshold: float = JEV_TABLE_SCORE_THRESHOLD
    table_cap: int = JEV_TABLE_CAP
    join_score_threshold: float = JEV_JOIN_SCORE_THRESHOLD
    table_batch_size: int = JEV_TABLE_BATCH_SIZE
    join_batch_size: int = JEV_JOIN_BATCH_SIZE


@dataclass
class PipelineResult:
    expanded_sentence: str = ""
    grounded_tables: list[str] = field(default_factory=list)
    bridge_tables: list[str] = field(default_factory=list)
    selected_edges: list[JoinEdge] = field(default_factory=list)
    join_conditions: list[str] = field(default_factory=list)
    generated_sql: str = ""
    validation_passed: bool = False
    validation_errors: list[str] = field(default_factory=list)
    low_confidence_joins: bool = False
    phase_timings: dict[str, float] = field(default_factory=dict)


def phase1_expand_query(query: str, llm: BaseChatModel) -> str:
    prompt = PHASE1_EXPAND_PROMPT.format(query=query.strip())
    response = llm.invoke(prompt)
    content = getattr(response, "content", response)
    return str(content).strip()


def phase2_score_tables(
    classifier: TypeSafeClassifier,
    expanded_sentence: str,
    catalog: CatalogSnapshot,
    graph: JoinGraph,
    *,
    config: PipelineConfig,
) -> list[tuple[str, float]]:
    table_cards = {
        table_name: build_table_card(catalog.tables[table_name], graph.adj.get(table_name, []))
        for table_name in sorted(catalog.tables)
    }
    all_scores: dict[str, float] = {}
    items = list(table_cards.items())

    for start in range(0, len(items), config.table_batch_size):
        chunk = dict(items[start : start + config.table_batch_size])
        questions = {
            f"need__{table_name}": Noul(
                instructions=(
                    f"Is table '{table_name}' ({description}) needed to answer: "
                    f"'{expanded_sentence}'?"
                ),
                criteria={
                    "true": (
                        f"Table '{table_name}' contains data, metrics, or relationships "
                        f"needed for '{expanded_sentence}'"
                    ),
                    "false": (
                        f"Table '{table_name}' is not relevant to '{expanded_sentence}'"
                    ),
                },
            )
            for table_name, description in chunk.items()
        }
        batch_scores = score_nouls(
            classifier,
            state={"business_query": expanded_sentence, "candidate_tables": chunk},
            questions=questions,
        )
        for table_name in chunk:
            question_id = f"need__{table_name}"
            if question_id in batch_scores:
                all_scores[table_name] = batch_scores[question_id]

    ranked = sorted(all_scores.items(), key=lambda item: item[1], reverse=True)
    filtered = [item for item in ranked if item[1] >= config.table_score_threshold]
    if len(filtered) < 2:
        return ranked[: max(2, config.table_cap)]
    return filtered[: config.table_cap]


def _score_join_candidates(
    classifier: TypeSafeClassifier,
    expanded_sentence: str,
    candidates: list[JoinEdge],
    grounded_tables: list[str],
    *,
    config: PipelineConfig,
    include_topology: bool,
) -> list[tuple[JoinEdge, float]]:
    if not candidates:
        return []

    join_cards = [
        build_join_card(
            edge,
            grounded_tables=grounded_tables,
            include_topology=include_topology,
        )
        for edge in candidates
    ]
    join_scores: dict[int, tuple[JoinEdge, float]] = {}

    for start in range(0, len(candidates), config.join_batch_size):
        chunk_edges = candidates[start : start + config.join_batch_size]
        chunk_cards = join_cards[start : start + config.join_batch_size]
        questions = {
            f"join__{index}": Noul(
                instructions=(
                    f"Is the join relation '{card}' the correct relationship to answer: "
                    f"'{expanded_sentence}'?"
                ),
                criteria={
                    "true": (
                        "This join relationship correctly connects the required tables "
                        f"for '{expanded_sentence}'"
                    ),
                    "false": (
                        "This join is not the intended relationship or is irrelevant "
                        f"for '{expanded_sentence}'"
                    ),
                },
            )
            for index, card in enumerate(chunk_cards)
        }
        batch_scores = score_nouls(
            classifier,
            state={
                "query": expanded_sentence,
                "candidate_joins": chunk_cards,
            },
            questions=questions,
        )
        for index, edge in enumerate(chunk_edges):
            question_id = f"join__{index}"
            if question_id in batch_scores:
                join_scores[start + index] = (edge, batch_scores[question_id])

    return sorted(join_scores.values(), key=lambda item: item[1], reverse=True)


def phase3_score_joins(
    classifier: TypeSafeClassifier,
    expanded_sentence: str,
    grounded_tables: list[str],
    catalog: CatalogSnapshot,
    graph: JoinGraph,
    *,
    config: PipelineConfig,
) -> tuple[list[JoinEdge], list[str], bool]:
    if len(grounded_tables) <= 1:
        return [], [], False

    candidates, bridge_tables = collect_join_candidates(
        grounded_tables,
        graph.adj,
        catalog_tables=set(catalog.tables),
    )
    if not candidates:
        return [], sorted(bridge_tables), True

    defer_mode = jev_join_defer_self_edges_mode()
    topology_mode = jev_join_card_topology_mode()
    repair_mode = jev_join_connectivity_repair_mode()
    include_topology = topology_mode == "on"

    primary, deferred = candidates, []
    if defer_mode != "off":
        primary, deferred = order_join_candidates(candidates, grounded_tables)
        if defer_mode == "shadow" and deferred:
            log_shadow_event(
                "join_defer_self_edges",
                grounded_tables=grounded_tables,
                deferred=[edge.predicate() for edge in deferred],
                primary=[edge.predicate() for edge in primary],
            )

    if defer_mode == "on":
        ranked = _score_join_candidates(
            classifier,
            expanded_sentence,
            primary,
            grounded_tables,
            config=config,
            include_topology=include_topology,
        )
        selected_from_primary = [
            edge for edge, score in ranked if score >= config.join_score_threshold
        ]
        if deferred:
            if selected_from_primary:
                # Only offer self-edges that add a role not already covered by a
                # selected cross-table edge (e.g. a different hierarchy column).
                deferred = filter_redundant_self_edges(deferred, selected_from_primary)
            if deferred:
                deferred_ranked = _score_join_candidates(
                    classifier,
                    expanded_sentence,
                    deferred,
                    grounded_tables,
                    config=config,
                    include_topology=include_topology,
                )
                ranked = sorted(
                    ranked + deferred_ranked, key=lambda item: item[1], reverse=True
                )
    else:
        ranked = _score_join_candidates(
            classifier,
            expanded_sentence,
            candidates,
            grounded_tables,
            config=config,
            include_topology=include_topology,
        )

    selected = [edge for edge, score in ranked if score >= config.join_score_threshold]
    low_confidence = False
    if not selected and ranked:
        selected = [ranked[0][0]]
        low_confidence = True

    if repair_mode != "off":
        tables_touched = tables_touched_by_cross_table_edges(selected)
        repaired = repair_selected_edges(selected, ranked, tables_touched)
        if repair_mode == "shadow" and repaired != selected:
            log_shadow_event(
                "selected_edges_disconnected",
                grounded_tables=grounded_tables,
                tables_touched=sorted(tables_touched),
                selected=[edge.predicate() for edge in selected],
                repaired=[edge.predicate() for edge in repaired],
                repair_applied=repaired != selected,
            )
        elif repair_mode == "on":
            selected = repaired

    return selected, sorted(bridge_tables), low_confidence


def phase4_generate_sql(
    query: str,
    expanded_sentence: str,
    active_tables: list[str],
    selected_edges: list[JoinEdge],
    catalog: CatalogSnapshot,
    llm: BaseChatModel,
    *,
    structured_intent: dict | None = None,
    regen_feedback: str | None = None,
) -> str:
    schema_slice, _ = build_sql_slice(
        catalog,
        active_tables,
        selected_edges,
        expanded_sentence,
    )
    dialect = catalog.dialect
    if regen_feedback:
        user_prompt = build_phase4_regen_user_prompt(
            query=query.strip(),
            expanded_sentence=expanded_sentence,
            schema_slice=schema_slice,
            dialect=dialect,
            errors=regen_feedback,
            structured_intent=structured_intent,
        )
    else:
        user_prompt = build_phase4_user_prompt(
            query=query.strip(),
            expanded_sentence=expanded_sentence,
            schema_slice=schema_slice,
            dialect=dialect,
            structured_intent=structured_intent,
        )
    response = llm.invoke([
        {"role": "system", "content": format_system_prompt(dialect)},
        {"role": "user", "content": user_prompt},
    ])
    content = getattr(response, "content", response)
    return strip_sql_fences(str(content))


def _finalize_generated_sql(sql: str, catalog: CatalogSnapshot, edges: list[JoinEdge], active_tables: list[str]) -> tuple[str, list[str]]:
    dialect = catalog.dialect
    sql = normalize_sql_join_qualifiers(sql, dialect=dialect)
    alias_errors = validate_sql_alias_scope(sql, dialect=dialect)
    slice_errors = check_sql_against_slice(
        sql,
        catalog=catalog,
        allowed_tables=set(active_tables),
        edges=edges,
        dialect=dialect,
    )
    return sql, alias_errors + slice_errors


def generate_sql_with_checker(
    query: str,
    expanded_sentence: str,
    active_tables: list[str],
    selected_edges: list[JoinEdge],
    catalog: CatalogSnapshot,
    llm: BaseChatModel,
    *,
    structured_intent: dict | None = None,
    validation_feedback: str | None = None,
) -> tuple[str, list[str]]:
    sql = phase4_generate_sql(
        query,
        expanded_sentence,
        active_tables,
        selected_edges,
        catalog,
        llm,
        structured_intent=structured_intent,
        regen_feedback=validation_feedback,
    )
    sql, errors = _finalize_generated_sql(sql, catalog, selected_edges, active_tables)
    if errors:
        feedback_parts: list[str] = []
        if validation_feedback:
            feedback_parts.append(validation_feedback.strip())
        feedback_parts.extend(f"- {error}" for error in errors)
        sql = phase4_generate_sql(
            query,
            expanded_sentence,
            active_tables,
            selected_edges,
            catalog,
            llm,
            structured_intent=structured_intent,
            regen_feedback="\n".join(feedback_parts),
        )
        sql, errors = _finalize_generated_sql(sql, catalog, selected_edges, active_tables)
    return sql, errors


def run_pipeline(
    query: str,
    catalog: CatalogSnapshot,
    graph: JoinGraph,
    *,
    llm: BaseChatModel,
    classifier: TypeSafeClassifier,
    config: PipelineConfig | None = None,
) -> PipelineResult:
    """Run the four pipeline phases without executing SQL."""
    cfg = config or PipelineConfig()
    result = PipelineResult()
    timings: dict[str, float] = {}

    start = time.perf_counter()
    result.expanded_sentence = phase1_expand_query(query, llm)
    timings["phase1_expand"] = time.perf_counter() - start

    start = time.perf_counter()
    grounded = phase2_score_tables(
        classifier,
        result.expanded_sentence,
        catalog,
        graph,
        config=cfg,
    )
    timings["phase2_tables"] = time.perf_counter() - start
    result.grounded_tables = [table_name for table_name, _ in grounded]

    start = time.perf_counter()
    selected_edges, bridge_tables, low_confidence = phase3_score_joins(
        classifier,
        result.expanded_sentence,
        result.grounded_tables,
        catalog,
        graph,
        config=cfg,
    )
    timings["phase3_joins"] = time.perf_counter() - start
    result.selected_edges = selected_edges
    result.bridge_tables = bridge_tables
    result.low_confidence_joins = low_confidence
    result.join_conditions = [edge.predicate() for edge in selected_edges]

    active_tables = list(
        dict.fromkeys(result.grounded_tables + [name for name in bridge_tables if name in catalog.tables])
    )

    start = time.perf_counter()
    sql, errors = generate_sql_with_checker(
        query,
        result.expanded_sentence,
        active_tables,
        selected_edges,
        catalog,
        llm,
    )
    timings["phase4_sql"] = time.perf_counter() - start

    result.generated_sql = sql
    result.validation_errors = errors
    result.validation_passed = not errors
    result.phase_timings = timings
    return result


def run_pipeline_for_tables(
    query: str,
    catalog: CatalogSnapshot,
    graph: JoinGraph,
    effective_tables: Iterable[str],
    *,
    llm: BaseChatModel,
    classifier: TypeSafeClassifier,
    config: PipelineConfig | None = None,
) -> PipelineResult:
    """Apply RBAC filtering before running the pipeline."""
    from jev_nlsql.store import filter_for_effective_tables

    filtered_catalog, filtered_graph = filter_for_effective_tables(
        catalog,
        graph.edges,
        effective_tables,
    )
    return run_pipeline(
        query,
        filtered_catalog,
        filtered_graph,
        llm=llm,
        classifier=classifier,
        config=config,
    )
