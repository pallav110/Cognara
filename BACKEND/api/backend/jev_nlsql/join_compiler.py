from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from jev_nlsql.ddl_adapter import iter_primary_keys
from jev_nlsql.fk_noun_phrase import (
    attribute_parent,
    classify_column,
    discover_person_hub,
    entity_parent_from_matchers,
    is_hub_role_column,
    role_consensus_parents,
    role_sibling_evidence,
)
from jev_nlsql.identifiers import (
    discover_namespace_tokens,
    effective_table_stems,
    has_structural_token,
    is_modifier_fk_column,
    stem_affinity_and_residual,
    stem_affinity_and_residual_loose,
    stem_tokens,
    table_initials,
)
from jev_nlsql.types import CatalogSnapshot, InclusionFn, JoinEdge, JoinGraph, TypeFamily

# Bump when catalog snapshot shape changes (e.g. mongo schema_info.fields → columns).
COMPILER_VERSION = "jev-compiler-2"


@dataclass
class _PkCandidate:
    table: str
    columns: tuple[str, ...]
    affinity: float
    residual: int


class JoinCompiler:
    """Catalog-driven join compiler: declare → name → noun phrase → sibling-hub → tie-break."""

    NAME_CONFIRM_MIN_INCLUSION = 0.5
    INCLUSION_MIN = 0.85
    INCLUSION_MIN_LEAD = 0.25
    INCLUSION_MAX_CANDIDATES = 8
    INCLUSION_SAMPLE_SIZE = 200

    def __init__(
        self,
        catalog: CatalogSnapshot,
        *,
        inclusion_ratio: InclusionFn | None = None,
        enable_inclusion: bool = False,
        confirm_name_with_inclusion: bool = True,
    ) -> None:
        self.catalog = catalog
        self.inclusion_ratio = inclusion_ratio
        self.enable_inclusion = enable_inclusion and inclusion_ratio is not None
        self.confirm_name_with_inclusion = (
            confirm_name_with_inclusion and inclusion_ratio is not None
        )
        self.namespaces = discover_namespace_tokens(
            catalog.tables,
            (column_name for table in catalog.tables.values() for column_name in table.columns),
        )

    def compile(self) -> JoinGraph:
        graph, _ = self.compile_with_stats()
        return graph

    def compile_with_stats(self) -> tuple[JoinGraph, int]:
        edges: list[JoinEdge] = []
        settled_columns: set[tuple[str, str]] = set()

        edges.extend(self._declare(settled_columns))
        edges.extend(self._name(settled_columns))
        edges.extend(self._noun_phrase_pass(settled_columns, edges))
        edges.extend(self._sibling_hub_propagation(settled_columns, edges))
        edges.extend(self._ambig_ties(settled_columns))
        edges.extend(self._global_column_propagation(settled_columns, edges))
        if self.enable_inclusion:
            edges.extend(self._inclusion_pass(settled_columns, edges))
            edges.extend(self._inclusion_pass(settled_columns, edges))

        unresolved = self.count_unresolved_reference_like(settled_columns)
        return JoinGraph(edges=edges, adj=_build_adjacency(edges)), unresolved

    def _declare(self, settled: set[tuple[str, str]]) -> list[JoinEdge]:
        built: list[JoinEdge] = []
        for fk in self.catalog.declared_foreign_keys:
            if not self._columns_exist_multi(
                fk.left_table,
                fk.left_columns,
                fk.right_table,
                fk.right_columns,
            ):
                continue
            if not self._type_families_match(
                fk.left_table,
                fk.left_columns,
                fk.right_table,
                fk.right_columns,
            ):
                continue
            for left_col in fk.left_columns:
                key = (fk.left_table, left_col)
                if key in settled:
                    continue
                settled.add(key)
            built.append(
                JoinEdge(
                    left_table=fk.left_table,
                    left_columns=fk.left_columns,
                    right_table=fk.right_table,
                    right_columns=fk.right_columns,
                    evidence="declared",
                    comment=self._column_comment(fk.left_table, fk.left_columns[0]),
                )
            )
        return built

    def _name(self, settled: set[tuple[str, str]]) -> list[JoinEdge]:
        built: list[JoinEdge] = []
        pk_index = self._single_column_pk_index()

        for child_name, child in self.catalog.tables.items():
            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                key = (child_name, col_name)
                if key in settled:
                    continue
                if not has_structural_token(col_name):
                    continue

                candidate = self._unique_residual_zero(child_name, col_name, column.type_family, pk_index)
                if candidate is None:
                    candidate = self._unique_acronym(child_name, col_name, column.type_family, pk_index)
                if candidate is None:
                    continue
                if not self._columns_exist(child_name, col_name, candidate.table, candidate.columns[0]):
                    continue
                if self.confirm_name_with_inclusion:
                    assert self.inclusion_ratio is not None
                    ratio = self.inclusion_ratio(
                        child_name,
                        col_name,
                        candidate.table,
                        candidate.columns[0],
                        self.INCLUSION_SAMPLE_SIZE,
                    )
                    if ratio < self.NAME_CONFIRM_MIN_INCLUSION:
                        continue

                settled.add(key)
                built.append(
                    JoinEdge(
                        left_table=child_name,
                        left_columns=(col_name,),
                        right_table=candidate.table,
                        right_columns=candidate.columns,
                        evidence="name",
                        comment=self._column_comment(child_name, col_name),
                    )
                )
        return built

    def _noun_phrase_pass(
        self,
        settled: set[tuple[str, str]],
        prior_edges: list[JoinEdge],
    ) -> list[JoinEdge]:
        """Deterministic noun-phrase pass: entity matchers A/B, attribute PK-stem, role hub."""
        built: list[JoinEdge] = []
        pk_index = self._single_column_pk_index()
        pk_pairs = [(table_name, pk_columns) for table_name, pk_columns, _ in pk_index]
        residual_zero_lookup = self._residual_zero_parent_lookup(pk_index)
        person_hub = discover_person_hub(self.catalog, prior_edges)

        for child_name, child in self.catalog.tables.items():
            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                key = (child_name, col_name)
                if key in settled:
                    continue
                if not has_structural_token(col_name):
                    continue

                col_class = classify_column(col_name)
                if col_class == "attribute":
                    parent_table = attribute_parent(
                        column_name=col_name,
                        type_family=column.type_family,
                        pk_index=pk_pairs,
                        catalog=self.catalog,
                    )
                    if parent_table is None:
                        continue
                elif col_class == "entity":
                    parent_table = entity_parent_from_matchers(
                        column_name=col_name,
                        type_family=column.type_family,
                        pk_index=pk_pairs,
                        catalog=self.catalog,
                        namespaces=self.namespaces,
                        unique_residual_zero_parent=None,
                    )
                    if parent_table is None:
                        continue
                else:
                    continue

                edge = self._edge_to_parent(
                    child_name,
                    col_name,
                    column,
                    parent_table,
                    settled,
                )
                if edge is not None:
                    built.append(edge)

        rule1_edges: list[JoinEdge] = []
        if person_hub is not None:
            for child_name, child in self.catalog.tables.items():
                for col_name, column in child.columns.items():
                    if _is_sole_primary_key(child, col_name, column):
                        continue
                    if column.type_family == "bool":
                        continue
                    key = (child_name, col_name)
                    if key in settled:
                        continue
                    if not has_structural_token(col_name):
                        continue
                    if classify_column(col_name) != "role":
                        continue
                    if not is_hub_role_column(col_name):
                        continue
                    if not role_sibling_evidence(
                        child_table=child_name,
                        person_hub=person_hub,
                        catalog=self.catalog,
                        pk_index=pk_pairs,
                        namespaces=self.namespaces,
                        residual_zero_lookup=residual_zero_lookup,
                    ):
                        continue
                    edge = self._edge_to_parent(
                        child_name,
                        col_name,
                        column,
                        person_hub,
                        settled,
                    )
                    if edge is not None:
                        built.append(edge)
                        rule1_edges.append(edge)

            for child_name, child in self.catalog.tables.items():
                if child_name != person_hub:
                    continue
                for col_name, column in child.columns.items():
                    if _is_sole_primary_key(child, col_name, column):
                        continue
                    if column.type_family == "bool":
                        continue
                    key = (child_name, col_name)
                    if key in settled:
                        continue
                    if not has_structural_token(col_name):
                        continue
                    if classify_column(col_name) != "role":
                        continue
                    if not is_hub_role_column(col_name):
                        continue
                    edge = self._edge_to_parent(
                        child_name,
                        col_name,
                        column,
                        person_hub,
                        settled,
                    )
                    if edge is not None:
                        built.append(edge)

            consensus = role_consensus_parents(rule1_edges)
            for child_name, child in self.catalog.tables.items():
                for col_name, column in child.columns.items():
                    if _is_sole_primary_key(child, col_name, column):
                        continue
                    if column.type_family == "bool":
                        continue
                    key = (child_name, col_name)
                    if key in settled:
                        continue
                    if not has_structural_token(col_name):
                        continue
                    if classify_column(col_name) != "role":
                        continue
                    if not is_hub_role_column(col_name):
                        continue
                    hub_parent = consensus.get(col_name)
                    if hub_parent is None:
                        continue
                    edge = self._edge_to_parent(
                        child_name,
                        col_name,
                        column,
                        hub_parent,
                        settled,
                    )
                    if edge is not None:
                        built.append(edge)

        return built

    def _residual_zero_parent_lookup(
        self,
        pk_index: list[tuple[str, tuple[str, ...], object]],
    ) -> dict[tuple[str, str], str]:
        lookup: dict[tuple[str, str], str] = {}
        for child_name, child in self.catalog.tables.items():
            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                if not has_structural_token(col_name):
                    continue
                candidate = self._unique_residual_zero(
                    child_name,
                    col_name,
                    column.type_family,
                    pk_index,
                )
                if candidate is not None:
                    lookup[(child_name, col_name)] = candidate.table
        return lookup

    def _edge_to_parent(
        self,
        child_name: str,
        col_name: str,
        column,
        parent_table_name: str,
        settled: set[tuple[str, str]],
    ) -> JoinEdge | None:
        parent_table = self.catalog.tables.get(parent_table_name)
        if parent_table is None or len(parent_table.primary_key) != 1:
            return None
        pk_col = parent_table.primary_key[0]
        pk_column = parent_table.columns.get(pk_col)
        if pk_column is None or column.type_family != pk_column.type_family:
            return None
        if not self._columns_exist(child_name, col_name, parent_table_name, pk_col):
            return None

        settled.add((child_name, col_name))
        return JoinEdge(
            left_table=child_name,
            left_columns=(col_name,),
            right_table=parent_table_name,
            right_columns=(pk_col,),
            evidence="name",
            comment=self._column_comment(child_name, col_name),
        )

    def _ambig_ties(self, settled: set[tuple[str, str]]) -> list[JoinEdge]:
        """Resolve any still-ambiguous structural column by minimum residual."""
        built: list[JoinEdge] = []
        pk_index = self._single_column_pk_index()

        for child_name, child in self.catalog.tables.items():
            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                key = (child_name, col_name)
                if key in settled:
                    continue
                if not has_structural_token(col_name):
                    continue
                if len(self._strict_residual_zero_matches(col_name, column.type_family, pk_index)) <= 1:
                    continue

                candidate = self._unique_min_residual(child_name, col_name, column.type_family, pk_index)
                if candidate is None:
                    continue
                if not self._columns_exist(child_name, col_name, candidate.table, candidate.columns[0]):
                    continue

                settled.add(key)
                built.append(
                    JoinEdge(
                        left_table=child_name,
                        left_columns=(col_name,),
                        right_table=candidate.table,
                        right_columns=candidate.columns,
                        evidence="name",
                        comment=self._column_comment(child_name, col_name),
                    )
                )
        return built

    def _sibling_hub_propagation(
        self,
        settled: set[tuple[str, str]],
        prior_edges: list[JoinEdge],
    ) -> list[JoinEdge]:
        """Modifier FKs in a table inherit the hub parent of single-stem siblings."""
        built: list[JoinEdge] = []
        in_degree: dict[str, int] = defaultdict(int)
        edge_by_child: dict[tuple[str, str], JoinEdge] = {}
        for edge in prior_edges:
            in_degree[edge.right_table] += 1
            if edge.left_columns:
                edge_by_child[(edge.left_table, edge.left_columns[0])] = edge

        for child_name, child in self.catalog.tables.items():
            entity_siblings: list[tuple[str, str, int]] = []
            for col_name, _column in child.columns.items():
                key = (child_name, col_name)
                if key not in settled or len(stem_tokens(col_name)) != 1:
                    continue
                edge = edge_by_child.get(key)
                if edge is None:
                    continue
                entity_siblings.append(
                    (col_name, edge.right_table, in_degree[edge.right_table])
                )
            if not entity_siblings:
                continue

            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                key = (child_name, col_name)
                if key in settled:
                    continue
                if not has_structural_token(col_name):
                    continue
                if not is_modifier_fk_column(col_name):
                    continue

                hub_parent = self._best_sibling_parent(col_name, entity_siblings)
                if hub_parent is None:
                    continue
                parent_table = self.catalog.tables.get(hub_parent)
                if parent_table is None or len(parent_table.primary_key) != 1:
                    continue
                pk_col = parent_table.primary_key[0]
                pk_column = parent_table.columns.get(pk_col)
                if pk_column is None or column.type_family != pk_column.type_family:
                    continue
                if not self._columns_exist(child_name, col_name, hub_parent, pk_col):
                    continue

                settled.add(key)
                built.append(
                    JoinEdge(
                        left_table=child_name,
                        left_columns=(col_name,),
                        right_table=hub_parent,
                        right_columns=(pk_col,),
                        evidence="name",
                        comment=self._column_comment(child_name, col_name),
                    )
                )
        return built

    def _global_column_propagation(
        self,
        settled: set[tuple[str, str]],
        prior_edges: list[JoinEdge],
    ) -> list[JoinEdge]:
        """Apply unanimous global column-name -> parent mappings to unsettled instances."""
        by_column: dict[str, Counter[str]] = defaultdict(Counter)
        for edge in prior_edges:
            if not edge.left_columns:
                continue
            by_column[edge.left_columns[0]][edge.right_table] += 1

        unanimous: dict[str, str] = {}
        for column_name, parents in by_column.items():
            if len(parents) != 1:
                continue
            parent, count = parents.most_common(1)[0]
            if count >= 3:
                unanimous[column_name] = parent

        built: list[JoinEdge] = []
        for child_name, child in self.catalog.tables.items():
            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                key = (child_name, col_name)
                if key in settled:
                    continue
                if not has_structural_token(col_name):
                    continue

                parent_table_name = unanimous.get(col_name)
                if parent_table_name is None:
                    continue
                parent_table = self.catalog.tables.get(parent_table_name)
                if parent_table is None or len(parent_table.primary_key) != 1:
                    continue
                pk_col = parent_table.primary_key[0]
                pk_column = parent_table.columns.get(pk_col)
                if pk_column is None or column.type_family != pk_column.type_family:
                    continue
                if not self._columns_exist(child_name, col_name, parent_table_name, pk_col):
                    continue

                settled.add(key)
                built.append(
                    JoinEdge(
                        left_table=child_name,
                        left_columns=(col_name,),
                        right_table=parent_table_name,
                        right_columns=(pk_col,),
                        evidence="name",
                        comment=self._column_comment(child_name, col_name),
                    )
                )
        return built

    def _inclusion_pass(
        self,
        settled: set[tuple[str, str]],
        prior_edges: list[JoinEdge],
    ) -> list[JoinEdge]:
        assert self.inclusion_ratio is not None
        built: list[JoinEdge] = []
        pk_index = self._single_column_pk_index()
        hub_tables = _hub_tables(prior_edges)

        for child_name, child in self.catalog.tables.items():
            for col_name, column in child.columns.items():
                if _is_sole_primary_key(child, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                key = (child_name, col_name)
                if key in settled:
                    continue
                if not has_structural_token(col_name):
                    continue

                candidates = self._inclusion_candidates(
                    col_name,
                    column.type_family,
                    pk_index,
                    hub_tables,
                )
                if not candidates:
                    continue

                scored: list[tuple[_PkCandidate, float]] = []
                for candidate in candidates[: self.INCLUSION_MAX_CANDIDATES]:
                    ratio = self.inclusion_ratio(
                        child_name,
                        col_name,
                        candidate.table,
                        candidate.columns[0],
                        self.INCLUSION_SAMPLE_SIZE,
                    )
                    scored.append((candidate, ratio))

                scored.sort(key=lambda item: (-item[1], item[0].residual, item[0].table))
                best_candidate, best_ratio = scored[0]
                second_ratio = scored[1][1] if len(scored) > 1 else 0.0
                if best_ratio < self.INCLUSION_MIN:
                    continue
                if best_ratio - second_ratio < self.INCLUSION_MIN_LEAD:
                    continue
                if not self._columns_exist(
                    child_name,
                    col_name,
                    best_candidate.table,
                    best_candidate.columns[0],
                ):
                    continue

                settled.add(key)
                built.append(
                    JoinEdge(
                        left_table=child_name,
                        left_columns=(col_name,),
                        right_table=best_candidate.table,
                        right_columns=best_candidate.columns,
                        evidence="inclusion",
                        inclusion=best_ratio,
                        comment=self._column_comment(child_name, col_name),
                    )
                )
        return built

    def _single_column_pk_index(self) -> list[tuple[str, tuple[str, ...], object]]:
        rows: list[tuple[str, tuple[str, ...], object]] = []
        for table_name, pk_columns, table in iter_primary_keys(self.catalog):
            if len(pk_columns) != 1:
                continue
            rows.append((table_name, pk_columns, table))
        return rows

    def _strict_residual_zero_matches(
        self,
        col_name: str,
        type_family: TypeFamily,
        pk_index: list[tuple[str, tuple[str, ...], object]],
    ) -> list[_PkCandidate]:
        col_stems = stem_tokens(col_name)
        if not col_stems:
            return []

        matches: list[_PkCandidate] = []
        for table_name, pk_columns, _table in pk_index:
            pk_col = pk_columns[0]
            pk_column = self.catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            table_stems = effective_table_stems(table_name, self.namespaces)
            affinity, residual = stem_affinity_and_residual(col_stems, table_stems)
            if affinity != 1.0 or residual != 0:
                continue
            matches.append(
                _PkCandidate(
                    table=table_name,
                    columns=pk_columns,
                    affinity=affinity,
                    residual=residual,
                )
            )
        return matches

    def _unique_residual_zero(
        self,
        child_table: str,
        col_name: str,
        type_family: TypeFamily,
        pk_index: list[tuple[str, tuple[str, ...], object]],
    ) -> _PkCandidate | None:
        del child_table
        matches = self._strict_residual_zero_matches(col_name, type_family, pk_index)
        if len(matches) != 1:
            return None
        return matches[0]

    def _best_sibling_parent(
        self,
        modifier_col: str,
        entity_siblings: list[tuple[str, str, int]],
    ) -> str | None:
        modifier_stems = stem_tokens(modifier_col)
        scored: list[tuple[float, int, int, str]] = []
        for sibling_col, parent_table, in_degree in entity_siblings:
            sibling_stems = stem_tokens(sibling_col)
            table_stems = effective_table_stems(parent_table, self.namespaces)
            overlap_stems = sibling_stems + table_stems
            affinity, residual = stem_affinity_and_residual_loose(modifier_stems, overlap_stems)
            if affinity <= 0:
                continue
            scored.append((affinity, -residual, in_degree, parent_table))

        if not scored:
            return None
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        best_affinity = scored[0][0]
        winners = [item for item in scored if item[0] == best_affinity]
        return max(winners, key=lambda item: item[2])[3]

    def _unique_min_residual(
        self,
        child_table: str,
        col_name: str,
        type_family: TypeFamily,
        pk_index: list[tuple[str, tuple[str, ...], object]],
    ) -> _PkCandidate | None:
        del child_table
        col_stems = stem_tokens(col_name)
        if not col_stems:
            return None

        scored: list[_PkCandidate] = []
        for table_name, pk_columns, _table in pk_index:
            pk_col = pk_columns[0]
            pk_column = self.catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            table_stems = effective_table_stems(table_name, self.namespaces)
            affinity, residual = stem_affinity_and_residual_loose(col_stems, table_stems)
            if affinity != 1.0:
                continue
            scored.append(
                _PkCandidate(
                    table=table_name,
                    columns=pk_columns,
                    affinity=affinity,
                    residual=residual,
                )
            )

        if not scored:
            return None
        min_residual = min(item.residual for item in scored)
        winners = [item for item in scored if item.residual == min_residual]
        if len(winners) != 1:
            return None
        winner = winners[0]
        if winner.residual == 0:
            return None
        return winner

    def _unique_acronym(
        self,
        child_table: str,
        col_name: str,
        type_family: TypeFamily,
        pk_index: list[tuple[str, tuple[str, ...], object]],
    ) -> _PkCandidate | None:
        del child_table
        col_stems = stem_tokens(col_name)
        if len(col_stems) != 1:
            return None
        token = col_stems[0]
        if len(token) not in {2, 3}:
            return None

        matches: list[_PkCandidate] = []
        for table_name, pk_columns, _table in pk_index:
            pk_col = pk_columns[0]
            pk_column = self.catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            if table_initials(table_name) != token:
                continue
            matches.append(
                _PkCandidate(
                    table=table_name,
                    columns=pk_columns,
                    affinity=1.0,
                    residual=0,
                )
            )
        if len(matches) != 1:
            return None
        return matches[0]

    def _inclusion_candidates(
        self,
        col_name: str,
        type_family: TypeFamily,
        pk_index: list[tuple[str, tuple[str, ...], object]],
        hub_tables: list[str],
    ) -> list[_PkCandidate]:
        col_stems = stem_tokens(col_name)
        scored: list[_PkCandidate] = []
        for table_name, pk_columns, _table in pk_index:
            pk_col = pk_columns[0]
            pk_column = self.catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            table_stems = effective_table_stems(table_name, self.namespaces)
            affinity, residual = stem_affinity_and_residual(col_stems, table_stems)
            if affinity != 1.0:
                continue
            scored.append(
                _PkCandidate(
                    table=table_name,
                    columns=pk_columns,
                    affinity=affinity,
                    residual=residual,
                )
            )

        if scored:
            scored.sort(key=lambda item: (item.residual, len(item.table), item.table))
            return scored

        acronym_matches = self._acronym_candidates(col_name, type_family, pk_index)
        if acronym_matches:
            return acronym_matches

        hub_candidates: list[_PkCandidate] = []
        for table_name in hub_tables:
            table = self.catalog.tables.get(table_name)
            if table is None or len(table.primary_key) != 1:
                continue
            pk_col = table.primary_key[0]
            pk_column = table.columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            hub_candidates.append(
                _PkCandidate(
                    table=table_name,
                    columns=table.primary_key,
                    affinity=0.0,
                    residual=999,
                )
            )
        return hub_candidates

    def _acronym_candidates(
        self,
        col_name: str,
        type_family: TypeFamily,
        pk_index: list[tuple[str, tuple[str, ...], object]],
    ) -> list[_PkCandidate]:
        col_stems = stem_tokens(col_name)
        if len(col_stems) != 1:
            return []
        token = col_stems[0]
        if len(token) not in {2, 3}:
            return []

        matches: list[_PkCandidate] = []
        for table_name, pk_columns, _table in pk_index:
            pk_col = pk_columns[0]
            pk_column = self.catalog.tables[table_name].columns.get(pk_col)
            if pk_column is None or pk_column.type_family != type_family:
                continue
            if table_initials(table_name) != token:
                continue
            matches.append(
                _PkCandidate(
                    table=table_name,
                    columns=pk_columns,
                    affinity=1.0,
                    residual=0,
                )
            )
        matches.sort(key=lambda item: (len(item.table), item.table))
        return matches

    def _type_families_match(
        self,
        left_table: str,
        left_columns: tuple[str, ...],
        right_table: str,
        right_columns: tuple[str, ...],
    ) -> bool:
        left = self.catalog.tables.get(left_table)
        right = self.catalog.tables.get(right_table)
        if left is None or right is None:
            return False
        for left_col, right_col in zip(left_columns, right_columns):
            left_column = left.columns.get(left_col)
            right_column = right.columns.get(right_col)
            if left_column is None or right_column is None:
                return False
            if left_column.type_family != right_column.type_family:
                return False
        return True

    def _columns_exist(
        self,
        left_table: str,
        left_col: str,
        right_table: str,
        right_col: str,
    ) -> bool:
        left = self.catalog.tables.get(left_table)
        right = self.catalog.tables.get(right_table)
        if left is None or right is None:
            return False
        return left_col in left.columns and right_col in right.columns

    def _columns_exist_multi(
        self,
        left_table: str,
        left_columns: tuple[str, ...],
        right_table: str,
        right_columns: tuple[str, ...],
    ) -> bool:
        if len(left_columns) != len(right_columns):
            return False
        return all(
            self._columns_exist(left_table, left_col, right_table, right_col)
            for left_col, right_col in zip(left_columns, right_columns)
        )

    def _column_comment(self, table_name: str, column_name: str) -> str | None:
        table = self.catalog.tables.get(table_name)
        if table is None:
            return None
        column = table.columns.get(column_name)
        if column is None or not column.comment:
            return None
        return column.comment

    def count_unresolved_reference_like(self, settled: set[tuple[str, str]]) -> int:
        pk_index = self._single_column_pk_index()
        unresolved = 0
        for table_name, table in self.catalog.tables.items():
            for col_name, column in table.columns.items():
                if _is_sole_primary_key(table, col_name, column):
                    continue
                if column.type_family == "bool":
                    continue
                if (table_name, col_name) in settled:
                    continue
                if not has_structural_token(col_name):
                    continue
                if self._inclusion_candidates(col_name, column.type_family, pk_index, []):
                    unresolved += 1
        return unresolved


def compile_join_graph(
    catalog: CatalogSnapshot,
    *,
    inclusion_ratio: InclusionFn | None = None,
    enable_inclusion: bool = False,
    confirm_name_with_inclusion: bool = True,
) -> JoinGraph:
    return JoinCompiler(
        catalog,
        inclusion_ratio=inclusion_ratio,
        enable_inclusion=enable_inclusion,
        confirm_name_with_inclusion=confirm_name_with_inclusion,
    ).compile()


def _hub_tables(edges: list[JoinEdge]) -> list[str]:
    in_degree: dict[str, int] = defaultdict(int)
    for edge in edges:
        in_degree[edge.right_table] += 1
    if not in_degree:
        return []
    max_degree = max(in_degree.values())
    hubs = [table for table, degree in in_degree.items() if degree == max_degree]
    return sorted(hubs)


def _is_sole_primary_key(table, col_name: str, column) -> bool:
    """A one-column primary key is the parent side of a join, not a foreign key.

    A column inside a composite primary key can still reference another table
    (`job_status_summary.status_fk`).
    """
    if len(table.primary_key) != 1:
        return False
    return col_name in table.primary_key or column.is_pk


def extend_graph(graph: JoinGraph, edges: list[JoinEdge]) -> JoinGraph:
    if not edges:
        return graph
    combined = list(graph.edges) + list(edges)
    return JoinGraph(edges=combined, adj=_build_adjacency(combined))


def build_adjacency(edges: list[JoinEdge]) -> dict[str, list[JoinEdge]]:
    adj: dict[str, list[JoinEdge]] = defaultdict(list)
    for edge in edges:
        adj[edge.left_table].append(edge)
        adj[edge.right_table].append(edge)
    return dict(adj)


def _build_adjacency(edges: list[JoinEdge]) -> dict[str, list[JoinEdge]]:
    return build_adjacency(edges)
