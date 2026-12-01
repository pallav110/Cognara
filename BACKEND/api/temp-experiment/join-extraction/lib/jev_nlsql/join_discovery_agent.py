"""Layer 3 prototype: constrained Luna agent with catalog tools for unsettled FK columns.

Runs after the deterministic join compiler (and optionally schema_ranker). The agent
may only propose joins that pass catalog validation; skipping (null) is always valid.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool

from jev_nlsql.identifiers import has_structural_token
from jev_nlsql.join_compiler import compile_join_graph, extend_graph
from jev_nlsql.schema_ranker import build_rank_queries, get_luna
from jev_nlsql.types import CatalogSnapshot, JoinEdge, JoinGraph, Table

_AGENT_SYSTEM = """You resolve foreign-key-like columns the deterministic join compiler left unsettled.

Workflow:
1. Call get_unsettled_columns to see what needs work (or use the batch given in the user message).
2. For each column, call get_name_match_candidates first.
3. Use search_columns / read_table when comments or table names need semantic context.
4. Call propose_join(child_table, column, parent_table) when confident, or skip when not.
5. Call finalize_graph when done.

Rules:
- Only use table and column names from tool responses.
- propose_join rejects invalid parents; a missing join is better than a wrong one.
- Prefer name-match candidates with kind=name over kind=hub when both fit.
- Modifier FK columns (bill_to_contact_fk vs ship_to_contact_fk) need table context — read_table helps.
"""


@dataclass(frozen=True)
class UnsettledColumn:
    table: str
    column: str
    type_family: str
    comment: str

    def label(self) -> str:
        return f"{self.table}.{self.column}"


@dataclass
class JoinDiscoverySession:
    catalog: CatalogSnapshot
    base_edges: list[JoinEdge]
    agent_edges: list[JoinEdge] = field(default_factory=list)
    tool_log: list[str] = field(default_factory=list)

    @property
    def settled(self) -> set[tuple[str, str]]:
        keys = {(e.left_table, e.left_columns[0]) for e in self.base_edges if e.left_columns}
        keys.update((e.left_table, e.left_columns[0]) for e in self.agent_edges if e.left_columns)
        return keys

    def list_unsettled(self, limit: int = 100) -> list[UnsettledColumn]:
        return list_unsettled_columns(self.catalog, self.settled, limit=limit)

    def list_tables(self) -> str:
        names = sorted(self.catalog.tables)
        self._log("list_tables", f"{len(names)} tables")
        return json.dumps({"tables": names, "count": len(names)})

    def read_table(self, table: str) -> str:
        table_obj = self.catalog.tables.get(table)
        if table_obj is None:
            return json.dumps({"error": f"unknown table: {table}"})
        payload = _table_payload(table_obj)
        self._log("read_table", table)
        return json.dumps(payload, indent=2)

    def search_columns(self, pattern: str) -> str:
        hits: list[dict[str, str]] = []
        regex: re.Pattern[str] | None = None
        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error:
            regex = None
        for table_name, table in self.catalog.tables.items():
            for col_name, column in table.columns.items():
                haystack = f"{table_name}.{col_name}"
                matched = False
                if regex is not None:
                    matched = bool(regex.search(haystack) or regex.search(col_name))
                else:
                    matched = fnmatch.fnmatch(col_name.lower(), pattern.lower()) or fnmatch.fnmatch(
                        haystack.lower(), pattern.lower()
                    )
                if not matched:
                    continue
                hits.append(
                    {
                        "table": table_name,
                        "column": col_name,
                        "type": column.type_family,
                        "comment": column.comment or "",
                    }
                )
                if len(hits) >= 40:
                    break
            if len(hits) >= 40:
                break
        self._log("search_columns", f"{pattern!r} -> {len(hits)} hits")
        return json.dumps({"pattern": pattern, "hits": hits, "truncated": len(hits) >= 40})

    def get_declared_fks(self) -> str:
        rows = [
            {
                "child": fk.left_table,
                "child_columns": list(fk.left_columns),
                "parent": fk.right_table,
                "parent_columns": list(fk.right_columns),
                "constraint": fk.constraint_name,
            }
            for fk in self.catalog.declared_foreign_keys
        ]
        self._log("get_declared_fks", str(len(rows)))
        return json.dumps({"declared_foreign_keys": rows, "count": len(rows)})

    def get_name_match_candidates(self, child_table: str, column: str) -> str:
        err = self._validate_child_column(child_table, column)
        if err:
            return json.dumps({"error": err})
        col = self.catalog.tables[child_table].columns[column]
        query = _rank_query_for(self.catalog, self.all_edges, column, col.type_family)
        if query is None:
            return json.dumps(
                {
                    "child_table": child_table,
                    "column": column,
                    "candidates": [],
                    "note": "no lexical candidates for this column name/type",
                }
            )
        candidates = [
            {
                "index": index,
                "parent_table": candidate.table,
                "parent_pk": candidate.pk_column,
                "kind": "hub" if candidate.residual >= 50 else "name",
                "residual": candidate.residual,
            }
            for index, candidate in enumerate(query.candidates)
        ]
        self._log("get_name_match_candidates", f"{child_table}.{column} -> {len(candidates)}")
        return json.dumps(
            {
                "child_table": child_table,
                "column": column,
                "type_family": col.type_family,
                "comment": col.comment or "",
                "candidates": candidates,
            }
        )

    def propose_join(
        self,
        child_table: str,
        column: str,
        parent_table: str,
        parent_column: str | None = None,
    ) -> str:
        err = self._validate_child_column(child_table, column)
        if err:
            return json.dumps({"ok": False, "error": err})
        if (child_table, column) in self.settled:
            return json.dumps({"ok": False, "error": "column already settled"})

        parent = self.catalog.tables.get(parent_table)
        if parent is None:
            return json.dumps({"ok": False, "error": f"unknown parent table: {parent_table}"})

        pk_col = parent_column
        if pk_col is None:
            if len(parent.primary_key) != 1:
                return json.dumps({"ok": False, "error": "parent must have a single-column primary key"})
            pk_col = parent.primary_key[0]
        if pk_col not in parent.columns:
            return json.dumps({"ok": False, "error": f"unknown parent column: {parent_table}.{pk_col}"})

        child_col = self.catalog.tables[child_table].columns[column]
        parent_col = parent.columns[pk_col]
        if child_col.type_family != parent_col.type_family:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"type mismatch: {child_col.type_family} != {parent_col.type_family}",
                }
            )

        edge = JoinEdge(
            left_table=child_table,
            left_columns=(column,),
            right_table=parent_table,
            right_columns=(pk_col,),
            evidence="agent",
            comment=child_col.comment or None,
        )
        self.agent_edges.append(edge)
        self._log("propose_join", edge.predicate())
        return json.dumps({"ok": True, "edge": edge.predicate(), "evidence": "agent"})

    def get_unsettled_columns(self, limit: int = 50) -> str:
        rows = [col.__dict__ for col in self.list_unsettled(limit=limit)]
        self._log("get_unsettled_columns", str(len(rows)))
        return json.dumps({"unsettled": rows, "count": len(rows)})

    def finalize_graph(self) -> str:
        combined = self.all_edges
        evidence: dict[str, int] = {}
        for edge in combined:
            evidence[edge.evidence] = evidence.get(edge.evidence, 0) + 1
        payload = {
            "total_edges": len(combined),
            "agent_edges_added": len(self.agent_edges),
            "unsettled_remaining": len(self.list_unsettled(limit=10_000)),
            "evidence": evidence,
            "sample_agent_edges": [e.predicate() for e in self.agent_edges[:20]],
        }
        self._log("finalize_graph", json.dumps(payload))
        return json.dumps(payload, indent=2)

    @property
    def all_edges(self) -> list[JoinEdge]:
        return list(self.base_edges) + list(self.agent_edges)

    def _validate_child_column(self, child_table: str, column: str) -> str | None:
        table = self.catalog.tables.get(child_table)
        if table is None:
            return f"unknown child table: {child_table}"
        if column not in table.columns:
            return f"unknown column: {child_table}.{column}"
        return None

    def _log(self, tool: str, detail: str) -> None:
        self.tool_log.append(f"{tool}: {detail}")


def list_unsettled_columns(
    catalog: CatalogSnapshot,
    settled: set[tuple[str, str]],
    *,
    limit: int = 10_000,
) -> list[UnsettledColumn]:
    rows: list[UnsettledColumn] = []
    for table_name, table in catalog.tables.items():
        pk_cols = set(table.primary_key)
        for col_name, column in table.columns.items():
            if col_name in pk_cols or column.is_pk:
                continue
            if column.type_family == "bool":
                continue
            if (table_name, col_name) in settled:
                continue
            if not has_structural_token(col_name):
                continue
            rows.append(
                UnsettledColumn(
                    table=table_name,
                    column=col_name,
                    type_family=column.type_family,
                    comment=column.comment or "",
                )
            )
            if len(rows) >= limit:
                return sorted(rows, key=lambda item: item.label())
    return sorted(rows, key=lambda item: item.label())


def _table_payload(table: Table) -> dict[str, Any]:
    columns = [
        {
            "name": name,
            "type": col.type_family,
            "nullable": col.nullable,
            "comment": col.comment or "",
            "is_pk": col.is_pk or name in table.primary_key,
        }
        for name, col in table.columns.items()
    ]
    return {
        "table": table.name,
        "comment": table.comment or "",
        "primary_key": list(table.primary_key),
        "columns": columns,
    }


def _rank_query_for(
    catalog: CatalogSnapshot,
    edges: list[JoinEdge],
    column_name: str,
    type_family: str,
):
    for query in build_rank_queries(catalog, edges):
        if query.column_name == column_name and query.type_family == type_family:
            return query
    return None


def build_join_discovery_tools(session: JoinDiscoverySession) -> list[StructuredTool]:
    return [
        StructuredTool.from_function(
            session.list_tables,
            name="list_tables",
            description="List every table name in the catalog.",
        ),
        StructuredTool.from_function(
            session.read_table,
            name="read_table",
            description="Read columns, types, primary key, and comments for one table.",
        ),
        StructuredTool.from_function(
            session.search_columns,
            name="search_columns",
            description="Search column names (regex or glob like *_fk) across the catalog.",
        ),
        StructuredTool.from_function(
            session.get_declared_fks,
            name="get_declared_fks",
            description="Return foreign keys declared in the DDL / information_schema.",
        ),
        StructuredTool.from_function(
            session.get_name_match_candidates,
            name="get_name_match_candidates",
            description="Deterministic shortlist of parent tables for a child FK column.",
        ),
        StructuredTool.from_function(
            session.propose_join,
            name="propose_join",
            description=(
                "Propose a validated join edge. parent_column defaults to the parent table PK."
            ),
        ),
        StructuredTool.from_function(
            session.get_unsettled_columns,
            name="get_unsettled_columns",
            description="List structural FK-like columns not yet mapped to a parent.",
        ),
        StructuredTool.from_function(
            session.finalize_graph,
            name="finalize_graph",
            description="Finish discovery and return graph summary statistics.",
        ),
    ]


def _tool_map(tools: list[StructuredTool]) -> dict[str, Callable[..., str]]:
    return {tool.name: tool.invoke for tool in tools}


def _render_batch_prompt(columns: list[UnsettledColumn]) -> str:
    lines = [
        "Resolve as many of these unsettled FK columns as you can using the tools.",
        "Call finalize_graph when finished.",
        "",
        "Batch:",
    ]
    for col in columns:
        comment = f' comment="{col.comment}"' if col.comment else ""
        lines.append(f"- {col.label()} type={col.type_family}{comment}")
    return "\n".join(lines)


def run_agent_loop(
    session: JoinDiscoverySession,
    columns: list[UnsettledColumn],
    *,
    max_model_calls: int = 12,
) -> list[JoinEdge]:
    if not columns:
        return []
    tools = build_join_discovery_tools(session)
    tool_by_name = _tool_map(tools)
    llm = get_luna().bind_tools(tools)
    messages: list[Any] = [
        SystemMessage(content=_AGENT_SYSTEM),
        HumanMessage(content=_render_batch_prompt(columns)),
    ]
    for _ in range(max_model_calls):
        response = llm.invoke(messages)
        if not isinstance(response, AIMessage):
            response = AIMessage(content=str(response))
        messages.append(response)
        if not response.tool_calls:
            break
        for call in response.tool_calls:
            name = call["name"]
            args = call.get("args") or {}
            try:
                result = tool_by_name[name](args)
            except Exception as exc:  # noqa: BLE001 — surface tool errors to the model
                result = json.dumps({"error": str(exc)})
            messages.append(
                ToolMessage(content=str(result), tool_call_id=call["id"], name=name)
            )
    return list(session.agent_edges)


def discover_joins_with_agent(
    catalog: CatalogSnapshot,
    *,
    run_compiler: bool = True,
    run_luna_rank: bool = False,
    unsettled_limit: int = 20,
    max_model_calls: int = 12,
    target_columns: list[str] | None = None,
) -> tuple[JoinGraph, JoinDiscoverySession]:
    """Hybrid pipeline: compiler → optional ranker → agent on unsettled subset."""
    if run_compiler:
        graph = compile_join_graph(
            catalog,
            inclusion_ratio=None,
            enable_inclusion=False,
            confirm_name_with_inclusion=False,
        )
    else:
        graph = JoinGraph(edges=[], adj={})

    base_edges = list(graph.edges)
    if run_luna_rank:
        from jev_nlsql.schema_ranker import rank_unresolved_with_luna

        base_edges = extend_graph(graph, rank_unresolved_with_luna(catalog, base_edges)).edges

    session = JoinDiscoverySession(catalog=catalog, base_edges=base_edges)

    if target_columns:
        by_label = {col.label(): col for col in session.list_unsettled(limit=10_000)}
        batch = [by_label[token] for token in target_columns if token in by_label]
    else:
        batch = session.list_unsettled(limit=unsettled_limit)

    run_agent_loop(session, batch, max_model_calls=max_model_calls)
    combined = session.all_edges
    return JoinGraph(edges=combined, adj=_build_adjacency(combined)), session


def _build_adjacency(edges: list[JoinEdge]) -> dict[str, list[JoinEdge]]:
    from collections import defaultdict

    adj: dict[str, list[JoinEdge]] = defaultdict(list)
    for edge in edges:
        adj[edge.left_table].append(edge)
        adj[edge.right_table].append(edge)
    return dict(adj)


def format_tool_demo(session: JoinDiscoverySession, sample_column: str | None = None) -> str:
    """Exercise tools without calling the LLM (for dry-run / smoke tests)."""
    lines = [
        session.list_tables()[:200] + "...",
        session.get_declared_fks()[:300] + "...",
        session.get_unsettled_columns(limit=5),
    ]
    unsettled = session.list_unsettled(limit=1)
    probe = sample_column or (unsettled[0].label() if unsettled else None)
    if probe and "." in probe:
        child_table, column = probe.split(".", 1)
        lines.append(session.get_name_match_candidates(child_table, column))
        lines.append(session.search_columns(f"*{column}*"))
    return "\n".join(lines)
