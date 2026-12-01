"""MetaKB-backed search_schema and read_schema implementation (Phase 2B)."""

from __future__ import annotations

import re
from typing import Iterable, Optional

from metakb.query.types import (
    CatalogField,
    CatalogRelationship,
    CatalogTable,
    PublishedCatalogSnapshot,
    table_matches_effective_scope,
)
from simple_nlsql.schema_explorer.contracts import (
    ParsedColumnSummary,
    ReadRelationship,
    ReadResponse,
    SafeValueHint,
    SearchField,
    SearchHit,
)
from simple_nlsql.schema_explorer.fingerprints import make_evidence_id
from simple_nlsql.schema_explorer.ranking import (
    _column_matches_abbreviation,
    apply_homonym_table_penalty,
    pin_priority_header_hits,
    score_search_hit,
)
from simple_nlsql.schema_explorer.snapshot.table_index import (
    canonical_table_name,
    classify_lifecycle,
)
_SNIPPET_MAX_LEN = 160
_QUALIFIED_MATCH_BONUS = 6
_PHYSICAL_MATCH_BONUS = 5
_DISPLAY_MATCH_BONUS = 4
_COLUMN_MATCH_BONUS = 3
_DESCRIPTION_MATCH_BONUS = 2
_TYPE_MATCH_BONUS = 1


def build_catalog_table_index(
    catalog: PublishedCatalogSnapshot,
    effective_tables: Iterable[str],
) -> dict[str, dict[str, str]]:
    """Build explorer table_index entries keyed by qualified table name."""
    scope = list(effective_tables)
    index: dict[str, dict[str, str]] = {}
    for table in catalog.tables:
        if scope and not table_matches_effective_scope(
            table.schema_name,
            table.name,
            scope,
        ):
            continue
        entry = {
            "lifecycle": classify_lifecycle(table.name),
            "display_name": str(table.display_name or ""),
            "bare_name": table.name,
        }
        index[table.qualified_name] = entry
        bare = canonical_table_name(table.name)
        if bare and bare not in index:
            index[bare] = entry
    return index


def resolve_catalog_table(
    catalog: PublishedCatalogSnapshot,
    table_name: str,
) -> CatalogTable | None:
    """Resolve a bare or qualified table name within the pinned catalog."""
    raw = (table_name or "").strip()
    if not raw:
        return None

    direct = catalog.table_by_qualified_name(raw)
    if direct is not None:
        return direct

    lowered = raw.lower()
    bare = canonical_table_name(raw).lower()
    for table in catalog.tables:
        qualified = table.qualified_name
        if qualified.lower() == lowered:
            return table
        if table.name.lower() == bare:
            return table
        if canonical_table_name(qualified).lower() == bare:
            return table
    return None


def _make_snippet(text: str) -> str:
    stripped = text.strip()
    if len(stripped) <= _SNIPPET_MAX_LEN:
        return stripped
    return stripped[: _SNIPPET_MAX_LEN - 3] + "..."


def _field_data_type(field: CatalogField) -> str:
    return str(field.database_type or field.effective_type or field.base_type or "unknown")


def _field_matches(pattern: re.Pattern[str], raw_pattern: str, *texts: str | None) -> bool:
    for text in texts:
        if not text:
            continue
        if pattern.search(text):
            return True
    return False


def _column_field_type(field: CatalogField) -> SearchField:
    dtype = _field_data_type(field).lower()
    if "enum" in dtype:
        return "enum"
    if field.description:
        return "comment"
    return "column"


def _relationships_for_table(
    catalog: PublishedCatalogSnapshot,
    table_qualified: str,
) -> list[CatalogRelationship]:
    return [
        relationship
        for relationship in catalog.relationships
        if relationship.source_table == table_qualified
    ]


def synthesize_create_ddl(
    table: CatalogTable,
    relationships: list[CatalogRelationship],
) -> str:
    """Synthesize a minimal CREATE TABLE block for merge/sql_from_evidence compatibility."""
    lines = [f"CREATE TABLE `{table.qualified_name}` ("]
    column_lines: list[str] = []
    for field in table.fields:
        dtype = _field_data_type(field)
        nullable = ""
        if field.database_is_nullable is False:
            nullable = " NOT NULL"
        elif field.database_is_nullable is True:
            nullable = " NULL"
        comment = ""
        if field.description:
            comment = f" COMMENT '{field.description.replace(chr(39), chr(92) + chr(39))}'"
        column_lines.append(f"  `{field.name}` {dtype}{nullable}{comment}")

    pk_cols = [field.name for field in table.fields if field.database_is_pk]
    if pk_cols:
        column_lines.append(f"  PRIMARY KEY (`{'`, `'.join(pk_cols)}`)")

    for relationship in relationships:
        if not relationship.pairs:
            continue
        local_cols = [pair.source_field for pair in relationship.pairs]
        remote_cols = [pair.target_field for pair in relationship.pairs]
        lines_fk = (
            f"  CONSTRAINT `{relationship.constraint_name}` FOREIGN KEY "
            f"(`{'`, `'.join(local_cols)}`) REFERENCES `{relationship.target_table}` "
            f"(`{'`, `'.join(remote_cols)}`)"
        )
        column_lines.append(lines_fk)

    lines.append(",\n".join(column_lines))
    lines.append(");")
    return "\n".join(lines)


def _catalog_search_tier_bonus(
    *,
    table: CatalogTable,
    field: CatalogField | None,
    pattern: re.Pattern[str],
    raw_pattern: str,
) -> tuple[int, list[str], SearchField]:
    reasons: list[str] = []
    score = 0
    search_field: SearchField = "table"

    qualified = table.qualified_name
    bare = table.name
    display = str(table.display_name or "")

    if _field_matches(pattern, raw_pattern, qualified):
        score += _QUALIFIED_MATCH_BONUS
        reasons.append("qualified_name_match")
        search_field = "table"
    elif _field_matches(pattern, raw_pattern, bare):
        score += _PHYSICAL_MATCH_BONUS
        reasons.append("physical_name_match")
        search_field = "table"
    elif display and _field_matches(pattern, raw_pattern, display):
        score += _DISPLAY_MATCH_BONUS
        reasons.append("display_name_match")
        search_field = "table"

    if field is not None:
        if _field_matches(pattern, raw_pattern, field.name):
            score += _COLUMN_MATCH_BONUS
            reasons.append("column_name_match")
            search_field = "column"
        elif field.display_name and _field_matches(pattern, raw_pattern, field.display_name):
            score += _COLUMN_MATCH_BONUS
            reasons.append("column_display_match")
            search_field = "column"
        elif field.description and _field_matches(pattern, raw_pattern, field.description):
            score += _DESCRIPTION_MATCH_BONUS
            reasons.append("description_match")
            search_field = "comment"
        elif _field_matches(pattern, raw_pattern, _field_data_type(field)):
            score += _TYPE_MATCH_BONUS
            reasons.append("type_match")
            search_field = "type"

        if _column_matches_abbreviation(field.name, raw_pattern):
            score += _COLUMN_MATCH_BONUS
            reasons.append("abbreviation_column_match")
            search_field = "column"

    return score, reasons, search_field


def _hit_key(hit: SearchHit) -> tuple[str, str, str, int]:
    return (hit.table, hit.column or "", hit.field, hit.line_number)


def collect_catalog_search_hits(
    *,
    catalog: PublishedCatalogSnapshot,
    table_index: dict[str, dict[str, str]],
    pattern: re.Pattern[str],
    snapshot_id: str,
    raw_pattern: str,
    question: str = "",
    structured_intent: dict | None = None,
) -> list[SearchHit]:
    hits: list[SearchHit] = []
    seen: set[tuple[str, str, str, int]] = set()
    line_base = 1

    for table in catalog.tables:
        if table.qualified_name not in table_index:
            continue
        entry = table_index[table.qualified_name]
        lifecycle = str(entry.get("lifecycle") or "production")
        display = str(table.display_name or table.name)
        table_snippet = _make_snippet(f"{table.qualified_name} ({display})")

        table_tier, table_reasons, table_field = _catalog_search_tier_bonus(
            table=table,
            field=None,
            pattern=pattern,
            raw_pattern=raw_pattern,
        )
        if table_tier > 0 or pattern.search(table.qualified_name) or pattern.search(table.name):
            score, reasons = score_search_hit(
                table=table.qualified_name,
                column=None,
                field="table",
                line=table_snippet,
                lifecycle=lifecycle,
                pattern=pattern,
                raw_pattern=raw_pattern,
                question=question,
            )
            score += table_tier
            reasons.extend(table_reasons)
            hit = SearchHit(
                table=table.qualified_name,
                column=None,
                field=table_field,
                snippet=table_snippet,
                score=score,
                reasons=reasons,
                evidence_id=make_evidence_id(snapshot_id, "search", table.qualified_name, "table"),
                line_number=line_base,
            )
            key = _hit_key(hit)
            if key not in seen:
                seen.add(key)
                hits.append(hit)

        for field_offset, field in enumerate(table.fields, start=1):
            tier, tier_reasons, field_kind = _catalog_search_tier_bonus(
                table=table,
                field=field,
                pattern=pattern,
                raw_pattern=raw_pattern,
            )
            dtype = _field_data_type(field)
            snippet = _make_snippet(f"{field.name} {dtype} — {field.display_name or field.name}")
            if tier <= 0 and not pattern.search(field.name):
                if not (field.description and pattern.search(field.description)):
                    if not pattern.search(dtype):
                        continue

            score, reasons = score_search_hit(
                table=table.qualified_name,
                column=field.name,
                field=field_kind,
                line=snippet,
                lifecycle=lifecycle,
                pattern=pattern,
                raw_pattern=raw_pattern,
                question=question,
            )
            score += tier
            reasons.extend(tier_reasons)
            hit = SearchHit(
                table=table.qualified_name,
                column=field.name,
                field=field_kind if field_kind != "table" else _column_field_type(field),
                snippet=snippet,
                score=score,
                reasons=reasons,
                evidence_id=make_evidence_id(
                    snapshot_id,
                    "search",
                    table.qualified_name,
                    field.name,
                    field_kind,
                ),
                line_number=line_base + field_offset,
            )
            key = _hit_key(hit)
            if key in seen:
                continue
            seen.add(key)
            hits.append(hit)

        line_base += len(table.fields) + 1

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


def _build_read_relationships(
    relationships: list[CatalogRelationship],
) -> list[ReadRelationship]:
    return [
        ReadRelationship(
            constraint=relationship.constraint_name,
            to_table=relationship.target_table,
            pairs=[[pair.source_field, pair.target_field] for pair in relationship.pairs],
            authority="declared_fk",
        )
        for relationship in relationships
    ]


def _build_safe_value_hints(table: CatalogTable) -> list[SafeValueHint]:
    hints: list[SafeValueHint] = []
    for field in table.fields:
        status = str(field.sensitivity_status or "unknown").strip().lower()
        if status != "safe":
            continue
        if field.safe_values is None or not field.safe_values.values:
            continue
        hints.append(
            SafeValueHint(
                column=field.name,
                values=[str(value) for value in field.safe_values.values],
                has_more=field.safe_values.has_more,
            )
        )
    return hints


def _build_columns(table: CatalogTable) -> list[ParsedColumnSummary]:
    columns: list[ParsedColumnSummary] = []
    for field in table.fields:
        if field.database_is_nullable is None:
            nullable = True
        else:
            nullable = bool(field.database_is_nullable)
        columns.append(
            ParsedColumnSummary(
                name=field.name,
                data_type=_field_data_type(field),
                nullable=nullable,
                comment=field.description,
            )
        )
    return columns


def read_catalog_table(
    table_name: str,
    *,
    catalog: PublishedCatalogSnapshot,
    effective_tables: frozenset[str],
    table_index: dict[str, dict[str, str]],
    snapshot_id: str,
) -> ReadResponse:
    """Return a typed catalog read for one authorized table."""
    raw_table = (table_name or "").strip()
    if not raw_table:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="invalid_table",
            message="table must be a non-empty string",
        )

    table = resolve_catalog_table(catalog, raw_table)
    if table is None:
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="not_found",
            message=f"Table '{raw_table}' was not found in the pinned catalog snapshot.",
        )

    if table.qualified_name not in table_index or not table_matches_effective_scope(
        table.schema_name,
        table.name,
        list(effective_tables),
    ):
        return ReadResponse(
            ok=False,
            table=raw_table,
            snapshot_id=snapshot_id,
            error_code="unauthorized",
            message=f"Table '{raw_table}' is not in the authorized scope for this user.",
        )

    relationships = _relationships_for_table(catalog, table.qualified_name)
    create_ddl = synthesize_create_ddl(table, relationships)
    primary_key = [field.name for field in table.fields if field.database_is_pk]

    return ReadResponse(
        ok=True,
        table=table.qualified_name,
        display_name=table.display_name,
        create_ddl=create_ddl,
        typed=True,
        evidence_id=make_evidence_id(snapshot_id, "read", table.qualified_name),
        snapshot_id=snapshot_id,
        primary_key=primary_key,
        columns=_build_columns(table),
        relationships=_build_read_relationships(relationships),
        safe_value_hints=_build_safe_value_hints(table),
    )
