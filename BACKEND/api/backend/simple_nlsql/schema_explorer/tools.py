"""Deterministic search_schema and read_schema tools (Phase 1 + MetaKB Phase 2B)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Literal, Optional

from metakb.query.types import PublishedCatalogSnapshot

from simple_nlsql.schema_explorer.contracts import (
    MAX_SEARCH_HITS,
    MAX_SEARCH_PAYLOAD_BYTES,
    ParsedColumnSummary,
    ReadResponse,
    SearchField,
    SearchHit,
    SearchResponse,
)
from simple_nlsql.schema_explorer.fingerprints import (
    compile_search_pattern,
    duplicate_search_message,
    is_duplicate_search,
    make_evidence_id,
    register_search_fingerprint,
)
from simple_nlsql.schema_explorer.ranking import (
    _column_matches_abbreviation,
    apply_homonym_table_penalty,
    pin_priority_header_hits,
    score_search_hit,
)
from simple_nlsql.schema_explorer.metakb_tools import (
    build_catalog_table_index,
    collect_catalog_search_hits,
    read_catalog_table,
)
from simple_nlsql.schema_explorer.snapshot.parse_create import parse_create_table
from simple_nlsql.schema_explorer.snapshot.store import SchemaSnapshot, slice_table_index
from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name

_COLUMN_NAME_RE = re.compile(r"^\s*(?:`([^`]+)`|\"([^\"]+)\"|([^\s]+))")
_SNIPPET_MAX_LEN = 160


@dataclass
class ExplorerToolContext:
    """Server-owned context for tool calls (snapshot, RBAC, fingerprint state)."""

    effective_tables: frozenset[str]
    table_index: dict
    snapshot: SchemaSnapshot | None = None
    catalog: PublishedCatalogSnapshot | None = None
    catalog_source: Literal["ddl", "metakb"] = "ddl"
    search_fingerprints: set[str] = field(default_factory=set)
    observed_tables: set[str] = field(default_factory=set)
    seen_search_tables: set[str] = field(default_factory=set)

    @property
    def snapshot_id(self) -> str:
        if self.catalog is not None:
            return self.catalog.snapshot_fingerprint[:12]
        if self.snapshot is not None:
            return self.snapshot.meta.snapshot_id
        return ""

    @classmethod
    def from_snapshot(
        cls,
        snapshot: SchemaSnapshot,
        effective_tables: Iterable[str],
    ) -> "ExplorerToolContext":
        allowed = frozenset(str(name) for name in effective_tables)
        return cls(
            snapshot=snapshot,
            catalog=None,
            catalog_source="ddl",
            effective_tables=allowed,
            table_index=slice_table_index(snapshot.table_index, allowed),
        )

    @classmethod
    def from_catalog(
        cls,
        catalog: PublishedCatalogSnapshot,
        effective_tables: Iterable[str],
    ) -> "ExplorerToolContext":
        allowed = frozenset(str(name) for name in effective_tables)
        return cls(
            snapshot=None,
            catalog=catalog,
            catalog_source="metakb",
            effective_tables=allowed,
            table_index=build_catalog_table_index(catalog, allowed),
        )


def build_tool_context(
    *,
    effective_tables: Iterable[str],
    snapshot: SchemaSnapshot | None = None,
    catalog: PublishedCatalogSnapshot | None = None,
) -> ExplorerToolContext:
    """Build server-owned tool context from a pinned DDL snapshot or MetaKB catalog."""
    if catalog is not None:
        return ExplorerToolContext.from_catalog(catalog, effective_tables)
    if snapshot is not None:
        return ExplorerToolContext.from_snapshot(snapshot, effective_tables)
    raise ValueError("build_tool_context requires snapshot or catalog")


def _extract_column_name(line: str) -> Optional[str]:
    match = _COLUMN_NAME_RE.match(line)
    if not match:
        return None
    return next(group for group in match.groups() if group)


def _classify_field(line: str, column: Optional[str]) -> SearchField:
    upper = line.upper()
    if "CREATE TABLE" in upper:
        return "table"
    if "COMMENT" in upper:
        return "comment"
    if "ENUM(" in upper:
        return "enum"
    if "FOREIGN KEY" in upper or "REFERENCES" in upper:
        return "constraint"
    if any(token in upper for token in ("PRIMARY KEY", " UNIQUE ", " KEY ", "INDEX ", "CONSTRAINT ")):
        return "index"
    if column:
        return "column"
    return "type"


def _make_snippet(line: str) -> str:
    stripped = line.strip()
    if len(stripped) <= _SNIPPET_MAX_LEN:
        return stripped
    return stripped[: _SNIPPET_MAX_LEN - 3] + "..."


def _hit_key(hit: SearchHit) -> tuple[str, str, str, int]:
    return (hit.table, hit.column or "", hit.field, hit.line_number)


def _line_matches_search(
    *,
    line: str,
    column: Optional[str],
    pattern: re.Pattern[str],
    raw_pattern: str,
) -> bool:
    if pattern.search(line):
        return True
    if column and _column_matches_abbreviation(column, raw_pattern):
        return True
    return False


def _collect_search_hits(
    *,
    schema_lines: list[str],
    table_index: dict,
    pattern: re.Pattern[str],
    snapshot_id: str,
    raw_pattern: str,
    question: str = "",
    structured_intent: dict | None = None,
) -> list[SearchHit]:
    hits: list[SearchHit] = []
    seen: set[tuple[str, str, str, int]] = set()

    for table_name, entry in table_index.items():
        start = int(entry["start_line"]) - 1
        end = int(entry["end_line"])
        lifecycle = str(entry.get("lifecycle") or "production")
        block_lines = schema_lines[start:end]

        if pattern.search(table_name):
            line_no = int(entry["start_line"])
            snippet = f"CREATE TABLE `{table_name}`"
            score, reasons = score_search_hit(
                table=table_name,
                column=None,
                field="table",
                line=snippet,
                lifecycle=lifecycle,
                pattern=pattern,
                raw_pattern=raw_pattern,
                question=question,
            )
            hit = SearchHit(
                table=table_name,
                column=None,
                field="table",
                snippet=snippet,
                score=score,
                reasons=reasons,
                evidence_id=make_evidence_id(snapshot_id, "search", table_name, "table", str(line_no)),
                line_number=line_no,
            )
            key = _hit_key(hit)
            if key not in seen:
                seen.add(key)
                hits.append(hit)

        for offset, line in enumerate(block_lines):
            column = _extract_column_name(line)
            if not _line_matches_search(
                line=line,
                column=column,
                pattern=pattern,
                raw_pattern=raw_pattern,
            ):
                continue
            line_no = int(entry["start_line"]) + offset
            field = _classify_field(line, column)
            score, reasons = score_search_hit(
                table=table_name,
                column=column,
                field=field,
                line=line,
                lifecycle=lifecycle,
                pattern=pattern,
                raw_pattern=raw_pattern,
                question=question,
            )
            hit = SearchHit(
                table=table_name,
                column=column,
                field=field,
                snippet=_make_snippet(line),
                score=score,
                reasons=reasons,
                evidence_id=make_evidence_id(
                    snapshot_id,
                    "search",
                    table_name,
                    column or "",
                    field,
                    str(line_no),
                ),
                line_number=line_no,
            )
            key = _hit_key(hit)
            if key in seen:
                continue
            seen.add(key)
            hits.append(hit)

    apply_homonym_table_penalty(
        hits,
        raw_pattern,
        question,
        structured_intent=structured_intent,
    )
    hits = pin_priority_header_hits(
        hits,
        raw_pattern,
        question,
        structured_intent=structured_intent,
    )
    hits.sort(
        key=lambda item: (-item.score, len(item.table), item.table, item.column or "", item.line_number)
    )
    return hits


def _collapse_best_hit_per_table(hits: list[SearchHit]) -> list[SearchHit]:
    """Keep the highest-scoring hit per table so the cap covers distinct tables."""
    seen_tables: set[str] = set()
    collapsed: list[SearchHit] = []
    for hit in hits:
        if hit.table in seen_tables:
            continue
        seen_tables.add(hit.table)
        collapsed.append(hit)
    return collapsed


def _apply_hit_limits(hits: list[SearchHit], limit: int) -> tuple[list[SearchHit], bool]:
    selected: list[SearchHit] = []
    truncated = False
    payload_size = 2  # account for JSON list brackets

    for hit in hits:
        if len(selected) >= limit:
            truncated = True
            break
        hit_bytes = len(hit.model_dump_json().encode("utf-8")) + 1
        if payload_size + hit_bytes > MAX_SEARCH_PAYLOAD_BYTES and selected:
            truncated = True
            break
        selected.append(hit)
        payload_size += hit_bytes

    if len(selected) < len(hits):
        truncated = True
    return selected, truncated


def search_schema(
    pattern: str,
    context: ExplorerToolContext,
    *,
    fields: Optional[list[SearchField]] = None,
    limit: int = MAX_SEARCH_HITS,
    register_fingerprint: bool = True,
    question: str = "",
    structured_intent: dict | None = None,
) -> SearchResponse:
    """Search the pinned schema snapshot with RBAC, ranking, caps, and dedup."""
    raw_pattern = (pattern or "").strip()
    if not raw_pattern:
        return SearchResponse(
            ok=False,
            pattern=raw_pattern,
            error_code="invalid_pattern",
            message="pattern must be a non-empty string",
        )

    snapshot_id = context.snapshot_id
    is_dup, fingerprint = is_duplicate_search(
        raw_pattern,
        snapshot_id,
        context.search_fingerprints,
    )
    if register_fingerprint and is_dup:
        return SearchResponse(
            ok=False,
            pattern=raw_pattern,
            error_code="duplicate_search",
            message=duplicate_search_message(),
            fingerprint=fingerprint,
        )

    clamped_limit = max(1, min(int(limit), MAX_SEARCH_HITS))
    compiled = compile_search_pattern(raw_pattern)
    if context.catalog is not None:
        hits = collect_catalog_search_hits(
            catalog=context.catalog,
            table_index=context.table_index,
            pattern=compiled,
            snapshot_id=snapshot_id,
            raw_pattern=raw_pattern,
            question=question,
            structured_intent=structured_intent,
        )
    else:
        if context.snapshot is None:
            return SearchResponse(
                ok=False,
                pattern=raw_pattern,
                error_code="schema_unavailable",
                message="No pinned schema snapshot is available for search.",
            )
        schema_lines = context.snapshot.schema_text.splitlines()
        hits = _collect_search_hits(
            schema_lines=schema_lines,
            table_index=context.table_index,
            pattern=compiled,
            snapshot_id=snapshot_id,
            raw_pattern=raw_pattern,
            question=question,
            structured_intent=structured_intent,
        )

    if fields:
        allowed = set(fields)
        hits = [hit for hit in hits if hit.field in allowed]

    hits = _collapse_best_hit_per_table(hits)
    hits, truncated = _apply_hit_limits(hits, clamped_limit)
    if register_fingerprint:
        register_search_fingerprint(fingerprint, context.search_fingerprints)
    for hit in hits:
        context.seen_search_tables.add(hit.table)

    return SearchResponse(
        ok=True,
        pattern=raw_pattern,
        hits=hits,
        truncated=truncated,
        fingerprint=fingerprint,
    )


def read_schema(table: str, context: ExplorerToolContext) -> ReadResponse:
    """Return schema details for an authorized table (DDL or typed MetaKB resource)."""
    raw_table = (table or "").strip()
    snapshot_id = context.snapshot_id

    if context.catalog is not None:
        response = read_catalog_table(
            raw_table,
            catalog=context.catalog,
            effective_tables=context.effective_tables,
            table_index=context.table_index,
            snapshot_id=snapshot_id,
        )
        if response.ok:
            context.observed_tables.add(response.table)
        return response

    table_name = canonical_table_name(raw_table)
    allowed_canonical = {canonical_table_name(name) for name in context.effective_tables}

    if not table_name:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="invalid_table",
            message="table must be a non-empty string",
        )

    if context.snapshot is None or context.snapshot.read_table_block(raw_table) is None:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="not_found",
            message=f"Table '{raw_table}' was not found in the pinned schema snapshot.",
        )

    if table_name not in allowed_canonical:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="unauthorized",
            message=f"Table '{raw_table}' is not in the authorized scope for this user.",
        )

    if table_name not in context.table_index:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="not_found",
            message=f"Table '{raw_table}' was not found in the pinned schema snapshot.",
        )

    create_ddl = context.snapshot.read_table_block(raw_table)
    if not create_ddl:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="not_found",
            message=f"Could not read CREATE block for table '{raw_table}'.",
        )

    parsed = parse_create_table(create_ddl)
    columns = [
        ParsedColumnSummary(
            name=col.name,
            data_type=col.data_type,
            nullable=col.nullable,
            comment=col.comment,
        )
        for col in (parsed.columns if parsed else [])
    ]
    primary_key = list(parsed.primary_key) if parsed else []
    context.observed_tables.add(table_name)

    return ReadResponse(
        ok=True,
        table=table_name,
        create_ddl=create_ddl,
        evidence_id=make_evidence_id(snapshot_id, "read", table_name),
        snapshot_id=snapshot_id,
        primary_key=primary_key,
        columns=columns,
    )
