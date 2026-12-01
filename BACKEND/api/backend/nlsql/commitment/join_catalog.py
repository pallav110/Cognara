"""JoinCatalog adjacency and exact JoinProofs for a catalog slice.

Used by grounding. Wraps governed-graph *edges* only — never runs
Steiner / path planning. Unvalidated name-only / SEMANTIC edges are not
catalogued and cannot prove a join.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from typing import Any, Optional, Protocol

from knowledge_base.governance.schema_catalog import infer_type_family
from knowledge_base.governance.utils import canon_ident
from nlsql.commitment.identity import alnum_ident, catalog_ident
from nlsql.commitment.types import (
    CatalogIdentity,
    JoinEdge,
    JoinPredicate,
    JoinProof,
    JoinProofSet,
    QuerySchemaCatalog,
    SchemaCommitment,
)

_AUTHORITY_RANK = {
    "live_fk": 0,
    "governed": 1,
    "approved_sql": 2,
    "runtime_validated": 3,
}
_IDENT = r"[`\"\[]?([A-Za-z_][\w$]*)[`\"\]]?"
_EQ_RE = re.compile(
    rf"{_IDENT}\s*\.\s*{_IDENT}\s*=\s*{_IDENT}\s*\.\s*{_IDENT}",
)
# Free-text blobs are not join keys (e.g. review_text = review_id).
_UNBOUNDED_TEXT_TYPES = frozenset({
    "text", "tinytext", "mediumtext", "longtext", "clob", "ntext", "nclob",
})
_NUMERIC_FAMILIES = frozenset({"integer", "decimal", "float", "numeric", "number"})
_STRING_FAMILIES = frozenset({"string", "text", "char", "binary"})


class JoinCatalog:
    """Authorizable edges among a QuerySchemaCatalog slice. Implements JoinIndex."""

    def __init__(
        self,
        identity: CatalogIdentity,
        edges: Sequence[JoinEdge],
        *,
        commitments: Sequence[SchemaCommitment] | None = None,
    ) -> None:
        self.identity = identity
        self.edges = [e for e in edges if e.validated_against_catalog]
        self.commitments = list(commitments or [])
        self.adjacency: dict[str, list[str]] = _adjacency_from_edges(self.edges)

    def neighbors(self, table: str) -> list[str]:
        return list(self.adjacency.get(catalog_ident(table), []))

    def edges_between(self, left: str, right: str) -> list[JoinEdge]:
        wanted = {catalog_ident(left), catalog_ident(right)}
        if len(wanted) != 2:
            return []
        return [
            edge
            for edge in self.edges
            if {catalog_ident(edge.left_table), catalog_ident(edge.right_table)} == wanted
        ]

    def connected(self, tables: Sequence[str]) -> bool:
        keys = _unique_keys(tables)
        if len(keys) <= 1:
            return True
        start = keys[0]
        seen: set[str] = set()
        pending = [start]
        wanted = set(keys)
        while pending:
            table = pending.pop()
            if table in seen:
                continue
            seen.add(table)
            for neighbor in self.adjacency.get(table, []):
                nkey = catalog_ident(neighbor)
                if nkey in wanted and nkey not in seen:
                    pending.append(nkey)
        return seen == wanted

    def prove(
        self,
        tables: Sequence[str],
        *,
        commitments: Sequence[SchemaCommitment] | None = None,
    ) -> JoinProofSet:
        """Prove joins among *tables only*. Never injects intermediate tables.

        Connectivity is a spanning tree. Returned proofs are every catalogued
        edge among the slice so SQL may use a direct FK even when a bridge
        table was visited first.
        """
        keys = _unique_keys(tables)
        if len(keys) <= 1:
            return JoinProofSet(status="not_needed")
        if not self.connected(keys):
            return JoinProofSet(status="unproved_join")

        live_by_key = _live_names(self.edges, tables)
        grow = _grow_reasons(commitments if commitments is not None else self.commitments)
        return JoinProofSet(
            status="success",
            proofs=self._proofs_among(keys, live_by_key, grow),
        )

    def _proofs_among(
        self,
        keys: Sequence[str],
        live_by_key: Mapping[str, str],
        grow: Mapping[str, str],
    ) -> list[JoinProof]:
        wanted = set(keys)
        proofs: list[JoinProof] = []
        seen: set[tuple[str, str]] = set()
        for edge in self.edges:
            pair = tuple(sorted((
                catalog_ident(edge.left_table),
                catalog_ident(edge.right_table),
            )))
            if len(pair) != 2 or pair[0] not in wanted or pair[1] not in wanted:
                continue
            if pair in seen:
                continue
            best = _best_edge(self.edges_between(edge.left_table, edge.right_table))
            if best is None:
                continue
            seen.add(pair)
            proofs.append(_to_proof(
                best,
                self.identity,
                grow=grow,
                left_live=live_by_key.get(catalog_ident(best.left_table), best.left_table),
                right_live=live_by_key.get(catalog_ident(best.right_table), best.right_table),
            ))
        return proofs


def build_join_catalog(
    schema_catalog: QuerySchemaCatalog | None,
    *,
    governed_graph: Any = None,
    governed_edges: Sequence[Mapping[str, Any]] | None = None,
    approved_sql: Sequence[Any] | None = None,
    runtime_edges: Sequence[Mapping[str, Any]] | None = None,
    commitments: Sequence[SchemaCommitment] | None = None,
    column_types: Mapping[tuple[str, str], str] | None = None,
) -> JoinCatalog:
    """Index live FKs + governed / approved-SQL edges.

    When a live catalog slice exists, edges are validated against it. When it
    is missing, named-column governed edges still catalogue as
    ``authority="governed"`` so coverage sets can carry join evidence.
    Name-only payloads cannot prove a predicate.
    """
    built: list[JoinEdge] = []
    seen: set[str] = set()

    def _add(edge: JoinEdge | None) -> None:
        if edge is None or not edge.validated_against_catalog:
            return
        if edge.edge_id in seen:
            return
        seen.add(edge.edge_id)
        built.append(edge)

    identity = (
        schema_catalog.identity
        if schema_catalog is not None
        else CatalogIdentity(company_code="", connection_id=0)
    )
    graph_version = (
        getattr(governed_graph, "graph_version", None)
        or identity.graph_version
        or ""
    )
    type_lookup = _column_type_lookup(column_types)

    if schema_catalog is not None:
        for fk in schema_catalog.foreign_keys:
            _add(_edge_from_fk(fk, schema_catalog, graph_version))
        for edge in _name_aligned_fk_edges(schema_catalog, graph_version):
            _add(edge)

    raw_governed = list(governed_edges or ())
    raw_governed.extend(edges_from_governed_graph(governed_graph))
    for raw in raw_governed:
        _add(_edge_from_governed(
            raw,
            schema_catalog,
            graph_version,
            column_data_type=type_lookup,
        ))

    for sql in approved_sql or ():
        for raw in _approved_sql_edges(sql):
            _add(_edge_from_approved(
                raw,
                schema_catalog,
                graph_version,
                column_data_type=type_lookup,
            ))

    for raw in runtime_edges or ():
        _add(_edge_from_runtime(
            raw,
            schema_catalog,
            graph_version,
            column_data_type=type_lookup,
        ))

    return JoinCatalog(
        identity,
        built,
        commitments=commitments,
    )


async def load_governed_graph(
    company_code: str,
    connection_id: int,
    graph_version: Optional[str] = None,
) -> Any:
    """Wrap ``get_governed_graph``. Does not plan join paths."""
    from nlsql.agent_core.graph_join_planner import get_governed_graph

    return await get_governed_graph(company_code, connection_id, graph_version)


def edges_from_governed_graph(governed_graph: Any) -> list[dict[str, Any]]:
    """Read approved edge payloads from a GovernedGraph. No Steiner / path plan."""
    if governed_graph is None:
        return []
    graph = getattr(governed_graph, "graph", governed_graph)
    graph_version = str(getattr(governed_graph, "graph_version", "") or "")
    if not hasattr(graph, "edges"):
        if isinstance(governed_graph, Mapping):
            return list(governed_graph.get("edges") or [])
        return []

    out: list[dict[str, Any]] = []
    try:
        records = graph.edges(keys=True, data=True)
    except TypeError:
        records = ((u, v, "", d) for u, v, d in graph.edges(data=True))
    for item in records:
        if len(item) == 4:
            left, right, key, data = item
        elif len(item) == 3:
            left, right, data = item
            key = ""
        else:
            continue
        payload = dict(data or {})
        payload.setdefault("left_table", payload.get("left_table") or left)
        payload.setdefault("right_table", payload.get("right_table") or right)
        payload.setdefault("edge_id", payload.get("record_key") or key)
        payload.setdefault("graph_version", graph_version)
        out.append(payload)
    return out


def render_join_sql(
    left_table: str,
    left_columns: Sequence[str],
    right_table: str,
    right_columns: Sequence[str],
) -> str:
    parts = [
        f"{left_table}.{lc} = {right_table}.{rc}"
        for lc, rc in zip(left_columns, right_columns)
        if lc and rc
    ]
    return " AND ".join(parts)


# ── edge construction ─────────────────────────────────────────────────────────


def _name_aligned_fk_edges(
    catalog: QuerySchemaCatalog,
    graph_version: str,
) -> list[JoinEdge]:
    """Catalog-validated ``*_fk`` → parent PK edges when no declared FK exists.

    Views and summary tables often expose ``proposal_fk`` without a database
    constraint. Live introspection timeouts then leave the pair unjoinable
    even though both columns are in the committed catalog slice.
    """
    by_stem: dict[str, list[str]] = defaultdict(list)
    for table in catalog.tables.values():
        key = catalog_ident(table.name)
        if not key:
            continue
        by_stem[key].append(table.name)
        if key.endswith("s") and len(key) > 3:
            by_stem[key[:-1]].append(table.name)

    built: list[JoinEdge] = []
    seen: set[str] = set()
    for child in catalog.tables.values():
        for column in child.columns.values():
            col_name = str(column.name or "")
            if not col_name.lower().endswith("_fk") or len(col_name) <= 3:
                continue
            stem = catalog_ident(col_name[:-3])
            if not stem:
                continue
            parents = by_stem.get(stem) or []
            if len(parents) != 1:
                continue
            parent_name = parents[0]
            if catalog_ident(parent_name) == catalog_ident(child.name):
                continue
            parent = catalog.get_table(parent_name)
            if parent is None:
                continue
            pk = list(parent.primary_key) or [
                col.name for col in parent.columns.values() if col.is_primary_key
            ]
            if len(pk) != 1:
                continue
            pk_alnum = alnum_ident(pk[0])
            if pk_alnum not in {
                alnum_ident(stem) + "id",
                alnum_ident(parent_name) + "id",
                "id",
            }:
                continue
            edge = _validated_edge(
                catalog,
                edge_id=_edge_id(
                    "name_fk", child.name, [col_name], parent_name, [pk[0]],
                ),
                left_table=child.name,
                right_table=parent_name,
                left_columns=[col_name],
                right_columns=[pk[0]],
                join_sql="",
                join_type="INNER",
                authority="live_fk",
                edge_type="FK",
                graph_version=graph_version,
                companion_predicates=[],
                cardinality=None,
            )
            if edge is None or edge.edge_id in seen:
                continue
            seen.add(edge.edge_id)
            built.append(edge)
    return built


def _edge_from_fk(fk: Any, catalog: QuerySchemaCatalog, graph_version: str) -> JoinEdge | None:
    left_table = str(getattr(fk, "left_table", "") or "")
    right_table = str(getattr(fk, "right_table", "") or "")
    left_columns = [str(c) for c in (getattr(fk, "left_columns", None) or []) if c]
    right_columns = [str(c) for c in (getattr(fk, "right_columns", None) or []) if c]
    constraint = getattr(fk, "constraint_name", None)
    edge_id = f"live_fk:{constraint}" if constraint else _edge_id(
        "live_fk", left_table, left_columns, right_table, right_columns
    )
    return _validated_edge(
        catalog,
        edge_id=edge_id,
        left_table=left_table,
        right_table=right_table,
        left_columns=left_columns,
        right_columns=right_columns,
        join_sql="",
        join_type="INNER",
        authority="live_fk",
        edge_type="FK",
        graph_version=graph_version,
        companion_predicates=[],
        cardinality=None,
    )


def extract_governed_join_columns(
    raw: Mapping[str, Any],
) -> tuple[str, list[str], str, list[str]]:
    """Return left/right tables and join columns from a governed-edge payload."""
    left_table = str(raw.get("left_table") or "")
    right_table = str(raw.get("right_table") or "")
    left_columns, right_columns = _columns_from_raw(raw)
    join_sql = str(raw.get("join_sql") or "").strip()
    if not left_columns or not right_columns:
        parsed = parse_join_equalities(join_sql)
        if parsed:
            left_columns = [p[1] for p in parsed]
            right_columns = [p[3] for p in parsed]
            left_table = left_table or parsed[0][0]
            right_table = right_table or parsed[0][2]
    return left_table, left_columns, right_table, right_columns


def governed_payload_is_joinable(
    raw: Mapping[str, Any],
    column_data_type,
    *,
    left_table: str = "",
    right_table: str = "",
) -> bool:
    """False when a named join column is an unbounded free-text blob.

    Name-only payloads (no columns) return True so callers can keep existing
    adjacency behavior; JoinCatalog still refuses those at prove time.
    """
    parsed_left, left_columns, parsed_right, right_columns = (
        extract_governed_join_columns(raw)
    )
    left_table = left_table or parsed_left
    right_table = right_table or parsed_right
    if not left_columns or not right_columns:
        return True
    for left_col, right_col in zip(left_columns, right_columns):
        if _is_unbounded_text_type(column_data_type(left_table, left_col)):
            return False
        if _is_unbounded_text_type(column_data_type(right_table, right_col)):
            return False
    return True


def _edge_from_governed(
    raw: Mapping[str, Any],
    catalog: QuerySchemaCatalog | None,
    graph_version: str,
    *,
    column_data_type=None,
) -> JoinEdge | None:
    left_table, left_columns, right_table, right_columns = (
        extract_governed_join_columns(raw)
    )
    join_sql = str(raw.get("join_sql") or "").strip()
    rel_type = str(
        raw.get("relationship_type") or raw.get("edge_type") or "FK"
    ).upper()
    edge_id = str(raw.get("edge_id") or raw.get("record_key") or "") or _edge_id(
        "governed", left_table, left_columns, right_table, right_columns
    )
    return _validated_edge(
        catalog,
        edge_id=f"governed:{edge_id}",
        left_table=left_table,
        right_table=right_table,
        left_columns=left_columns,
        right_columns=right_columns,
        join_sql=join_sql,
        join_type=str(raw.get("join_type") or "INNER"),
        authority="governed",
        edge_type=rel_type,
        graph_version=str(raw.get("graph_version") or graph_version),
        companion_predicates=_companion_sqls(raw.get("companion_predicates")),
        cardinality=str(raw.get("cardinality") or raw.get("cardinality_ratio") or "") or None,
        column_data_type=column_data_type,
    )


def _edge_from_approved(
    raw: Mapping[str, Any],
    catalog: QuerySchemaCatalog | None,
    graph_version: str,
    *,
    column_data_type=None,
) -> JoinEdge | None:
    left_table = str(raw.get("left_table") or "")
    right_table = str(raw.get("right_table") or "")
    left_columns = list(raw.get("left_columns") or [])
    right_columns = list(raw.get("right_columns") or [])
    join_sql = str(raw.get("join_sql") or "")
    edge_id = _edge_id("approved_sql", left_table, left_columns, right_table, right_columns)
    return _validated_edge(
        catalog,
        edge_id=edge_id,
        left_table=left_table,
        right_table=right_table,
        left_columns=left_columns,
        right_columns=right_columns,
        join_sql=join_sql,
        join_type="INNER",
        authority="approved_sql",
        edge_type="FK",
        graph_version=graph_version,
        companion_predicates=[],
        cardinality=None,
        column_data_type=column_data_type,
    )


def _edge_from_runtime(
    raw: Mapping[str, Any],
    catalog: QuerySchemaCatalog | None,
    graph_version: str,
    *,
    column_data_type=None,
) -> JoinEdge | None:
    """Build a turn-scoped edge that still must pass exact catalog validation."""
    left_table, left_columns, right_table, right_columns = (
        extract_governed_join_columns(raw)
    )
    if not left_columns or not right_columns:
        return None
    edge_id = str(raw.get("edge_id") or "") or _edge_id(
        "runtime_validated", left_table, left_columns, right_table, right_columns
    )
    return _validated_edge(
        catalog,
        edge_id=f"runtime_validated:{edge_id}",
        left_table=left_table,
        right_table=right_table,
        left_columns=left_columns,
        right_columns=right_columns,
        join_sql=str(raw.get("join_sql") or ""),
        join_type=str(raw.get("join_type") or "INNER"),
        authority="runtime_validated",
        edge_type=str(raw.get("edge_type") or "RUNTIME_INFERRED"),
        graph_version=graph_version,
        companion_predicates=[],
        cardinality=None,
        column_data_type=column_data_type,
    )


def _validated_edge(
    catalog: QuerySchemaCatalog | None,
    *,
    edge_id: str,
    left_table: str,
    right_table: str,
    left_columns: Sequence[str],
    right_columns: Sequence[str],
    join_sql: str,
    join_type: str,
    authority: str,
    edge_type: str,
    graph_version: str,
    companion_predicates: list[str],
    cardinality: Optional[str],
    column_data_type=None,
) -> JoinEdge | None:
    left_columns = [str(c) for c in left_columns if c]
    right_columns = [str(c) for c in right_columns if c]
    if not left_table or not right_table:
        return None
    if not left_columns or not right_columns or len(left_columns) != len(right_columns):
        return None
    if catalog is not None:
        if not catalog.has_table(left_table) or not catalog.has_table(right_table):
            return None
        left_specs = [catalog.get_column(left_table, col) for col in left_columns]
        right_specs = [catalog.get_column(right_table, col) for col in right_columns]
        if not all(left_specs) or not all(right_specs):
            return None
        if any(
            _is_unbounded_text_type(spec.data_type)
            for spec in (*left_specs, *right_specs)
            if spec is not None
        ):
            return None
        if any(
            not _type_families_joinable(left_spec.type_family, right_spec.type_family)
            for left_spec, right_spec in zip(left_specs, right_specs)
            if left_spec is not None and right_spec is not None
        ):
            return None
        live_left = catalog.get_table(left_table)
        live_right = catalog.get_table(right_table)
        left_name = live_left.name if live_left else left_table
        right_name = live_right.name if live_right else right_table
    else:
        types = []
        lookup = column_data_type or (lambda _table, _column: "")
        for table, columns in ((left_table, left_columns), (right_table, right_columns)):
            for column in columns:
                types.append(str(lookup(table, column) or ""))
        if any(_is_unbounded_text_type(data_type) for data_type in types):
            return None
        if any(
            not _type_families_joinable(
                infer_type_family(left_type),
                infer_type_family(right_type),
            )
            for left_type, right_type in zip(
                types[:len(left_columns)],
                types[len(left_columns):],
            )
        ):
            return None
        left_name = left_table
        right_name = right_table
    sql = join_sql.strip() or render_join_sql(left_name, left_columns, right_name, right_columns)
    return JoinEdge(
        edge_id=edge_id,
        left_table=left_name,
        right_table=right_name,
        left_columns=list(left_columns),
        right_columns=list(right_columns),
        join_sql=sql,
        join_type=_join_type(join_type),
        authority=authority,  # type: ignore[arg-type]
        edge_type=edge_type,
        graph_version=graph_version,
        companion_predicates=companion_predicates,
        cardinality=cardinality,
        validated_against_catalog=True,
    )


def _approved_sql_edges(sql: Any) -> list[dict[str, Any]]:
    if isinstance(sql, Mapping):
        text = str(sql.get("approved_sql") or sql.get("sql") or sql.get("join_sql") or "")
        if sql.get("left_table") and sql.get("right_table"):
            left_cols, right_cols = _columns_from_raw(sql)
            if left_cols and right_cols:
                return [{
                    "left_table": sql.get("left_table"),
                    "right_table": sql.get("right_table"),
                    "left_columns": left_cols,
                    "right_columns": right_cols,
                    "join_sql": sql.get("join_sql") or render_join_sql(
                        str(sql.get("left_table")),
                        left_cols,
                        str(sql.get("right_table")),
                        right_cols,
                    ),
                }]
    else:
        text = str(sql or "")
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for left_t, left_c, right_t, right_c in parse_join_equalities(text):
        key = (catalog_ident(left_t), catalog_ident(right_t))
        group = grouped.setdefault(
            key,
            {
                "left_table": left_t,
                "right_table": right_t,
                "left_columns": [],
                "right_columns": [],
            },
        )
        if left_c not in group["left_columns"]:
            group["left_columns"].append(left_c)
            group["right_columns"].append(right_c)
    for group in grouped.values():
        group["join_sql"] = render_join_sql(
            group["left_table"],
            group["left_columns"],
            group["right_table"],
            group["right_columns"],
        )
    return list(grouped.values())


def _column_type_lookup(
    column_types: Mapping[tuple[str, str], str] | None,
):
    """Return a (table, column) -> datatype callable from a flat type map."""
    types = {
        (catalog_ident(table), catalog_ident(column)): str(data_type or "")
        for (table, column), data_type in (column_types or {}).items()
    }

    def lookup(table: str, column: str) -> str:
        return types.get((catalog_ident(table), catalog_ident(column)), "")

    return lookup


def _is_unbounded_text_type(data_type: str | None) -> bool:
    base = re.split(r"[\s(]", (data_type or "").strip().lower(), maxsplit=1)[0]
    return base in _UNBOUNDED_TEXT_TYPES


def _type_families_joinable(left_family: Any, right_family: Any) -> bool:
    left = str(left_family or "").lower()
    right = str(right_family or "").lower()
    if not left or not right or left == right:
        return True
    if left in _NUMERIC_FAMILIES and right in _NUMERIC_FAMILIES:
        return True
    if left in _STRING_FAMILIES and right in _STRING_FAMILIES:
        return True
    return False


def parse_join_equalities(sql: str) -> list[tuple[str, str, str, str]]:
    if not sql:
        return []
    return [
        (m.group(1), m.group(2), m.group(3), m.group(4))
        for m in _EQ_RE.finditer(sql)
    ]


def _columns_from_raw(raw: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    left = [str(c) for c in (raw.get("left_columns") or []) if c]
    right = [str(c) for c in (raw.get("right_columns") or []) if c]
    if not left:
        single = raw.get("left_column")
        if single:
            left = [str(single)]
    if not right:
        single = raw.get("right_column")
        if single:
            right = [str(single)]
    return left, right


def _companion_sqls(raw: Any) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, Mapping):
            text = str(item.get("sql") or item.get("predicate") or "").strip()
            if text:
                out.append(text)
    return out


def _join_type(raw: str) -> str:
    text = (raw or "INNER").upper().replace(" JOIN", "").strip()
    return text or "INNER"


def _edge_id(
    prefix: str,
    left_table: str,
    left_columns: Sequence[str],
    right_table: str,
    right_columns: Sequence[str],
) -> str:
    material = (
        f"{catalog_ident(left_table)}:{','.join(canon_ident(c) for c in left_columns)}:"
        f"{catalog_ident(right_table)}:{','.join(canon_ident(c) for c in right_columns)}"
    )
    digest = hashlib.sha256(material.encode()).hexdigest()[:12]
    return f"{prefix}:{digest}"


def _adjacency_from_edges(edges: Sequence[JoinEdge]) -> dict[str, list[str]]:
    neighbors: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        left_key = catalog_ident(edge.left_table)
        right_key = catalog_ident(edge.right_table)
        if right_key and edge.right_table not in neighbors[left_key]:
            neighbors[left_key].append(edge.right_table)
        if left_key and edge.left_table not in neighbors[right_key]:
            neighbors[right_key].append(edge.left_table)
    return dict(neighbors)


def _unique_keys(tables: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for name in tables:
        key = catalog_ident(str(name or ""))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _live_names(edges: Sequence[JoinEdge], tables: Sequence[str]) -> dict[str, str]:
    names = {catalog_ident(t): t for t in tables if t}
    for edge in edges:
        names[catalog_ident(edge.left_table)] = edge.left_table
        names[catalog_ident(edge.right_table)] = edge.right_table
    return names


def _grow_reasons(commitments: Sequence[SchemaCommitment]) -> dict[str, str]:
    out: dict[str, str] = {}
    for commitment in commitments:
        if commitment.commit_reason != "grow":
            continue
        slot = commitment.covers_slots[0] if commitment.covers_slots else None
        if slot:
            out[catalog_ident(commitment.table)] = slot
    return out


def _best_edge(edges: Sequence[JoinEdge]) -> JoinEdge | None:
    if not edges:
        return None
    return min(
        edges,
        key=lambda edge: (_AUTHORITY_RANK.get(edge.authority, 9), edge.edge_id),
    )


def _to_proof(
    edge: JoinEdge,
    identity: CatalogIdentity,
    *,
    grow: Mapping[str, str],
    left_live: str,
    right_live: str,
) -> JoinProof:
    bridge_reason = grow.get(catalog_ident(edge.left_table)) or grow.get(
        catalog_ident(edge.right_table)
    )
    predicates = [
        JoinPredicate(
            left_table=left_live,
            left_column=lc,
            right_table=right_live,
            right_column=rc,
        )
        for lc, rc in zip(edge.left_columns, edge.right_columns)
    ]
    return JoinProof(
        proof_id=f"proof:{edge.edge_id}",
        left_table=left_live,
        right_table=right_live,
        predicates=predicates,
        join_sql=edge.join_sql,
        join_type=edge.join_type,
        authority=edge.authority,
        edge_id=edge.edge_id,
        schema_version=identity.schema_version,
        graph_version=edge.graph_version or identity.graph_version,
        companion_predicates=list(edge.companion_predicates),
        bridge=bool(bridge_reason),
        bridge_reason=bridge_reason,
        authorized=True,
    )


JOIN_BRIDGE_SLOT = "join_bridge"
_MAX_BRIDGE_HOPS = 4


class JoinConnectivity(Protocol):
    """Minimal adjacency surface for bounded bridge planning."""

    def neighbors(self, table: str) -> Sequence[str]:
        """Return directly authorizable neighboring tables."""


def keep_connected_subject(
    tables: Sequence[str],
    join_index: JoinConnectivity,
) -> list[str]:
    """Keep the subject table and its induced component; drop the rest.

    The subject is the first table in *tables* (commitment order). When no
    authorizable path exists, that is a single table so SQL gen can proceed.
    """
    seed = _unique_live_tables(tables)
    if len(seed) <= 1 or _tables_connected(seed, join_index):
        return seed
    components = _induced_components(seed, join_index)
    return list(components[0]) if components else seed[:1]


def plan_join_bridge_tables(
    tables: Sequence[str],
    join_index: JoinConnectivity,
    *,
    allowed_tables: Sequence[str] | None = None,
    max_hops: int = _MAX_BRIDGE_HOPS,
) -> list[str]:
    """Return *tables* plus bounded bridge hops needed to connect components.

    Uses the same bounded BFS strategy as the commitment solver grow pass.
    Bridge tables must appear in ``allowed_tables`` when that list is supplied.
    """
    seed = _unique_live_tables(tables)
    if len(seed) <= 1:
        return seed
    allowed_keys = (
        {catalog_ident(name) for name in allowed_tables if name}
        if allowed_tables is not None
        else None
    )
    expanded = list(seed)
    expanded_keys = {catalog_ident(name) for name in expanded}
    max_rounds = max(len(expanded), 1)
    for _ in range(max_rounds):
        if _tables_connected(expanded, join_index):
            return expanded
        components = _induced_components(expanded, join_index)
        if len(components) < 2:
            return expanded
        path = _shortest_bridge_path(join_index, components, max_hops=max_hops)
        if not path:
            return expanded
        added = False
        for hop in path:
            hop_key = catalog_ident(hop)
            if allowed_keys is not None and hop_key not in allowed_keys:
                continue
            if hop_key in expanded_keys:
                continue
            expanded.append(hop)
            expanded_keys.add(hop_key)
            added = True
        if not added:
            return expanded
    return expanded


def _unique_live_tables(tables: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for name in tables:
        key = catalog_ident(str(name or ""))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(str(name))
    return out


def _tables_connected(tables: Sequence[str], join_index: JoinConnectivity) -> bool:
    keys = [catalog_ident(table) for table in tables if table]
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
        live = next((t for t in tables if catalog_ident(t) == key), key)
        for neighbor in join_index.neighbors(live):
            nkey = catalog_ident(neighbor)
            if nkey in wanted and nkey not in seen:
                pending.append(nkey)
    return seen == wanted


def _induced_components(
    tables: Sequence[str],
    join_index: JoinConnectivity,
) -> list[list[str]]:
    unique = _unique_live_tables(tables)
    assigned: set[str] = set()
    components: list[list[str]] = []
    by_key = {catalog_ident(table): table for table in unique}
    wanted = set(by_key)
    for start in unique:
        start_key = catalog_ident(start)
        if start_key in assigned:
            continue
        members = [start]
        member_keys = {start_key}
        pending = [start]
        while pending:
            current = pending.pop()
            for neighbor in join_index.neighbors(current):
                nkey = catalog_ident(neighbor)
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
    join_index: JoinConnectivity,
    components: Sequence[Sequence[str]],
    *,
    max_hops: int,
) -> list[str] | None:
    if len(components) < 2:
        return None
    base = list(components[0])
    best: list[str] | None = None
    for other in components[1:]:
        for target in other:
            path = _shortest_path(join_index, base, target, max_hops=max_hops)
            if path is None:
                continue
            if best is None or len(path) < len(best):
                best = path
    return best


def _shortest_path(
    join_index: JoinConnectivity,
    sources: Sequence[str],
    target: str,
    *,
    max_hops: int,
) -> list[str] | None:
    """Intermediates plus ``target``, or None if no bounded path exists."""
    target_key = catalog_ident(target)
    if not target_key:
        return None
    source_names = [table for table in sources if table]
    if any(catalog_ident(table) == target_key for table in source_names):
        return []
    if not source_names:
        return [target]

    parent: dict[str, str | None] = {}
    hops: dict[str, int] = {}
    pending: deque[str] = deque()
    for source in source_names:
        key = catalog_ident(source)
        if key in parent:
            continue
        parent[key] = None
        hops[key] = 0
        pending.append(source)

    found: str | None = None
    while pending:
        current = pending.popleft()
        current_key = catalog_ident(current)
        if hops[current_key] >= max_hops:
            continue
        for neighbor in join_index.neighbors(current):
            neighbor_key = catalog_ident(neighbor)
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
        prev = parent.get(catalog_ident(prev))
    chain.reverse()
    return chain[1:]
