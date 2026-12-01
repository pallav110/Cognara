"""Build a frontend-friendly database diagram projection from KB knowledge.

The persisted graph is intentionally optimized for join planning.  This module
adds a read-only presentation projection without changing that planner
contract.  It combines the persisted topology with current governed entities,
relationships, rules, and legacy KB records so existing pipeline artifacts can
be visualized without a rebuild.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional


DIAGRAM_CONTRACT_VERSION = "1.0"


def _value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _json_value(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if value is None:
        return None
    return str(value)


def _text(*values: Any) -> Optional[str]:
    for value in values:
        if value is None:
            continue
        cleaned = str(value).strip()
        if cleaned:
            return cleaned
    return None


def _float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    return [value]


def _unique_strings(values: Iterable[Any]) -> List[str]:
    result: List[str] = []
    seen = set()
    for value in values:
        cleaned = _text(value)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def _table_id(table_name: str) -> str:
    return f"table:{table_name}"


def _column_id(table_name: str, column_name: str) -> str:
    return f"column:{table_name}:{column_name}"


def _stable_id(prefix: str, *parts: Any) -> str:
    raw = ":".join(str(part or "") for part in parts)
    return f"{prefix}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]}"


def _semantic_evidence(item: Any) -> tuple[Dict[str, Any], Dict[str, Any]]:
    evidence = _json_value(_value(item, "evidence_json"), {})
    if not isinstance(evidence, dict):
        evidence = {}
    structured = evidence.get("structureddata") or evidence
    if not isinstance(structured, dict):
        structured = {}
    semantic = evidence.get("semantic_attributes") or structured.get("semantic_attributes") or {}
    if not isinstance(semantic, dict):
        semantic = {}
    # Older governed rows stored the semantic keys directly in structureddata.
    merged = dict(structured)
    merged.update(semantic)
    return evidence, merged


def _governance(item: Any) -> Dict[str, Any]:
    return {
        "approval_status": _value(item, "approval_status"),
        "governance_state": _value(item, "governance_state"),
        "is_current": bool(_value(item, "is_current", False)),
        "version": _value(item, "version"),
        "approved_by": _value(item, "approved_by"),
        "approved_at": _iso(_value(item, "approved_at")),
        "updated_at": _iso(_value(item, "updated_at")),
    }


def _new_column(table_name: str, column_name: str, ordinal: int) -> Dict[str, Any]:
    return {
        "id": _column_id(table_name, column_name),
        "table_id": _table_id(table_name),
        "name": column_name,
        "ordinal_position": ordinal,
        "business_name": None,
        "description": None,
        "data_type": "unknown",
        "nullable": None,
        "default_value": None,
        "role": "regular",
        "semantic_roles": [],
        "aggregation": "NONE",
        "null_handling": None,
        "is_primary_key": False,
        "primary_key_source": None,
        "is_foreign_key": False,
        "is_foreign_key_candidate": False,
        "is_join_key": False,
        "foreign_key_references": [],
        "relationship_ids": [],
        "is_sensitive": False,
        "is_categorical": False,
        "categorical_values": [],
        "values_redacted": False,
        "confidence": None,
        "governance": None,
        "source": "graph",
    }


def _new_table(table_name: str, source: Mapping[str, Any]) -> Dict[str, Any]:
    schema_name = _text(source.get("schema_name"))
    return {
        "id": _table_id(table_name),
        "name": table_name,
        "schema_name": schema_name,
        "qualified_name": f"{schema_name}.{table_name}" if schema_name else table_name,
        "business_name": None,
        "description": None,
        "table_type": "unknown",
        "row_grain": None,
        "confidence": None,
        "primary_key": [],
        "foreign_keys": [],
        "columns": [],
        "relationship_ids": [],
        "neighbour_table_ids": [],
        "knowledge_ids": [],
        "contains_sensitive_columns": False,
        "governance": None,
        "source": "graph",
        "_columns": {},
        "_declared_foreign_keys": [],
    }


def _ensure_table(
    tables: MutableMapping[str, Dict[str, Any]],
    table_name: Any,
    source: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    name = _text(table_name)
    if not name:
        return None
    if name not in tables:
        tables[name] = _new_table(name, source)
    return tables[name]


def _ensure_column(table: Dict[str, Any], column_name: Any) -> Optional[Dict[str, Any]]:
    name = _text(column_name)
    if not name:
        return None
    columns = table["_columns"]
    if name not in columns:
        columns[name] = _new_column(table["name"], name, len(columns) + 1)
    return columns[name]


def _apply_column(
    table: Dict[str, Any],
    raw: Any,
    *,
    source_name: str,
    governed: bool = False,
) -> Optional[Dict[str, Any]]:
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, Mapping):
        return None

    name = _text(raw.get("name"), raw.get("column_name"), raw.get("column"))
    column = _ensure_column(table, name)
    if column is None:
        return None

    data_type = _text(raw.get("data_type"), raw.get("datatype"), raw.get("type"))
    if data_type and (governed or column["data_type"] == "unknown"):
        column["data_type"] = data_type

    simple_fields = {
        "business_name": _text(raw.get("business_name"), raw.get("semantic_label")),
        "description": _text(
            raw.get("description"),
            raw.get("business_meaning"),
            raw.get("business_purpose"),
            raw.get("comment"),
        ),
        "default_value": raw.get("default_value", raw.get("default")),
        "role": _text(raw.get("role")),
        "aggregation": _text(raw.get("aggregation")),
        "null_handling": _text(raw.get("null_handling"), raw.get("nullhandling")),
        "primary_key_source": _text(raw.get("pk_source")),
        "confidence": _float(raw.get("confidence")),
    }
    for field, value in simple_fields.items():
        if value is not None and (governed or column.get(field) in (None, "", "regular", "NONE")):
            column[field] = value

    if raw.get("nullable") is not None and (governed or column["nullable"] is None):
        column["nullable"] = bool(raw.get("nullable"))

    pk_value = raw.get("is_primary_key", raw.get("is_primary", raw.get("primary_key")))
    if pk_value is not None:
        column["is_primary_key"] = bool(pk_value) or column["is_primary_key"]
    fk_value = raw.get("is_foreign_key", raw.get("is_foreign"))
    if fk_value is not None:
        column["is_foreign_key"] = bool(fk_value) or column["is_foreign_key"]

    for field in ("is_sensitive", "is_categorical"):
        if field in raw:
            column[field] = bool(raw.get(field))

    semantic_roles = _unique_strings(_list(raw.get("semantic_roles")))
    if semantic_roles:
        column["semantic_roles"] = semantic_roles

    categorical_values = _json_value(raw.get("categorical_values"), [])
    if not isinstance(categorical_values, list):
        categorical_values = []
    if column["is_sensitive"]:
        had_visible_values = bool(column["categorical_values"])
        column["categorical_values"] = []
        column["values_redacted"] = (
            column["values_redacted"] or had_visible_values or bool(categorical_values)
        )
    elif categorical_values:
        # Keep the presentation payload bounded even if profiling stored more.
        column["categorical_values"] = categorical_values[:20]

    column["source"] = source_name
    return column


def _apply_declared_foreign_keys(
    tables: MutableMapping[str, Dict[str, Any]],
    table: Dict[str, Any],
    foreign_keys: Iterable[Any],
    source: Mapping[str, Any],
) -> None:
    for raw_fk in foreign_keys:
        if not isinstance(raw_fk, Mapping):
            continue
        column_name = _text(raw_fk.get("column"), raw_fk.get("left_column"))
        ref_table_name = _text(raw_fk.get("ref_table"), raw_fk.get("right_table"))
        ref_column_name = _text(raw_fk.get("ref_column"), raw_fk.get("right_column"))
        if not (column_name and ref_table_name and ref_column_name):
            continue
        column = _ensure_column(table, column_name)
        ref_table = _ensure_table(tables, ref_table_name, source)
        if column is None or ref_table is None:
            continue
        _ensure_column(ref_table, ref_column_name)
        reference = {
            "table_id": _table_id(ref_table_name),
            "table_name": ref_table_name,
            "column_id": _column_id(ref_table_name, ref_column_name),
            "column_name": ref_column_name,
            "status": "declared",
            "relationship_id": None,
        }
        if reference not in column["foreign_key_references"]:
            column["foreign_key_references"].append(reference)
        column["is_foreign_key"] = True
        if raw_fk not in table["_declared_foreign_keys"]:
            table["_declared_foreign_keys"].append(dict(raw_fk))


def _apply_graph_tables(
    graph: Mapping[str, Any],
    tables: MutableMapping[str, Dict[str, Any]],
    source: Mapping[str, Any],
) -> None:
    raw_tables = graph.get("tables") or {}
    if isinstance(raw_tables, list):
        raw_tables = {
            _text(item.get("table_name"), item.get("table")): item
            for item in raw_tables
            if isinstance(item, Mapping)
        }
    if not isinstance(raw_tables, Mapping):
        raw_tables = {}

    for table_name, raw_meta in raw_tables.items():
        table = _ensure_table(tables, table_name, source)
        if table is None:
            continue
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
        table["table_type"] = _text(meta.get("table_type"), meta.get("tabletype")) or table["table_type"]
        table["confidence"] = _float(meta.get("confidence"))
        table["description"] = _text(
            meta.get("business_purpose"),
            (meta.get("annotations") or {}).get("businesspurpose") if isinstance(meta.get("annotations"), Mapping) else None,
            meta.get("description"),
            meta.get("embedding_text"),
        )
        table["row_grain"] = meta.get("row_grain") or table["row_grain"]
        for raw_column in _list(meta.get("columns")):
            _apply_column(table, raw_column, source_name="graph")
        for pk_name in _list(meta.get("primary_key", meta.get("primarykey"))):
            column = _ensure_column(table, pk_name)
            if column:
                column["is_primary_key"] = True
                column["primary_key_source"] = _text(meta.get("pk_source")) or "ddl"
        _apply_declared_foreign_keys(
            tables,
            table,
            _list(meta.get("foreign_keys", meta.get("foreignkeys"))),
            source,
        )

    for node in _list(graph.get("nodes")):
        if isinstance(node, Mapping):
            _ensure_table(tables, node.get("table") or node.get("table_name") or node.get("name"), source)


def _apply_legacy_records(
    records: Iterable[Any],
    tables: MutableMapping[str, Dict[str, Any]],
    source: Mapping[str, Any],
) -> None:
    for record in records:
        if not isinstance(record, Mapping):
            continue
        record_type = str(record.get("type") or record.get("record_type") or "").lower()
        structured = record.get("structureddata") or record.get("structured_data") or {}
        if not isinstance(structured, Mapping):
            structured = {}

        if record_type == "table":
            table_name = _text(structured.get("tablename"), structured.get("table_name"), structured.get("table"))
            table = _ensure_table(tables, table_name, source)
            if table is None:
                continue
            annotations = structured.get("annotations") or {}
            table["description"] = _text(
                structured.get("business_purpose"),
                annotations.get("businesspurpose") if isinstance(annotations, Mapping) else None,
                record.get("embeddingtext"),
                table["description"],
            )
            table["table_type"] = _text(structured.get("tabletype"), table["table_type"]) or "unknown"
            table["row_grain"] = structured.get("row_grain") or table["row_grain"]
            table["confidence"] = _float(record.get("confidence")) or table["confidence"]
            for raw_column in _list(structured.get("columns")):
                _apply_column(table, raw_column, source_name="legacy_kb_record")
            for pk_name in _list(structured.get("primarykey")):
                column = _ensure_column(table, pk_name)
                if column:
                    column["is_primary_key"] = True
                    column["primary_key_source"] = _text(structured.get("pk_source")) or "ddl"
            _apply_declared_foreign_keys(tables, table, _list(structured.get("foreignkeys")), source)

        elif record_type == "column":
            table = _ensure_table(tables, structured.get("table"), source)
            if table is None:
                continue
            annotations = structured.get("annotations") or {}
            column_payload = dict(structured)
            column_payload["description"] = _text(
                structured.get("business_meaning"),
                annotations.get("businesspurpose") if isinstance(annotations, Mapping) else None,
                record.get("embeddingtext"),
            )
            column_payload["business_name"] = (
                annotations.get("semanticlabel") if isinstance(annotations, Mapping) else None
            )
            column_payload["confidence"] = record.get("confidence")
            _apply_column(table, column_payload, source_name="legacy_kb_record")


def _apply_governed_entities(
    entities: Iterable[Any],
    tables: MutableMapping[str, Dict[str, Any]],
    source: Mapping[str, Any],
) -> None:
    for entity in entities:
        table = _ensure_table(tables, _value(entity, "table_name"), source)
        if table is None:
            continue
        evidence, semantic = _semantic_evidence(entity)
        entity_type = str(_value(entity, "entity_type", "")).lower()
        from knowledge_base.governance.description_authority import resolve_description

        authority = evidence.get("description_authority") or {}
        authority = authority if isinstance(authority, Mapping) else {}
        physical_name = (
            f"{_value(entity, 'table_name')}.{_value(entity, 'column_name')}"
            if entity_type == "column"
            else str(_value(entity, "table_name", ""))
        )
        description = resolve_description(
            approved_semantic_definition=authority.get("approved_semantic_definition"),
            approved_glossary=authority.get("approved_glossary"),
            approved_business_rule=authority.get("approved_business_rule"),
            approved_business_description=_value(entity, "approved_description"),
            verified_source_description=(
                _value(entity, "source_description") if authority.get("source_verified") else None
            ),
            ai_proposed_description=_value(entity, "ai_proposed_description"),
            physical_name=physical_name,
            allow_proposals=False,
        )
        description_text = description.text

        if entity_type == "table":
            table["business_name"] = _text(_value(entity, "business_name"), table["business_name"])
            table["description"] = description_text or table["description"]
            table["table_type"] = _text(
                semantic.get("tabletype"), semantic.get("table_type"), table["table_type"]
            ) or "unknown"
            table["row_grain"] = semantic.get("row_grain") or table["row_grain"]
            table["governance"] = _governance(entity)
            table["source"] = "governed_entity"
            for raw_column in _list(evidence.get("columns") or semantic.get("columns")):
                _apply_column(table, raw_column, source_name="governed_table_evidence", governed=True)
            primary_keys = semantic.get("primarykey", semantic.get("primary_key", []))
            for pk_name in _list(primary_keys):
                column = _ensure_column(table, pk_name)
                if column:
                    column["is_primary_key"] = True
                    column["primary_key_source"] = _text(semantic.get("pk_source"), _value(entity, "pk_source"))
            _apply_declared_foreign_keys(
                tables,
                table,
                _list(semantic.get("foreignkeys", semantic.get("foreign_keys"))),
                source,
            )
            continue

        if entity_type != "column":
            continue
        annotations = semantic.get("annotations") or {}
        categorical_values = _json_value(_value(entity, "categorical_values"), [])
        column_payload = {
            "name": _value(entity, "column_name"),
            "business_name": _value(entity, "business_name"),
            "description": description_text,
            "data_type": _value(entity, "data_type"),
            "is_primary_key": bool(_value(entity, "is_primary_key", False)),
            "pk_source": _value(entity, "pk_source"),
            "is_sensitive": bool(_value(entity, "is_sensitive", False)),
            "is_categorical": bool(_value(entity, "is_categorical", False)),
            "categorical_values": categorical_values,
            "nullable": semantic.get("nullable") if "nullable" in semantic else None,
            "role": semantic.get("role"),
            "semantic_roles": semantic.get("semantic_roles"),
            "aggregation": semantic.get("aggregation"),
            "null_handling": semantic.get("nullhandling", semantic.get("null_handling")),
            "is_foreign": semantic.get("is_foreign"),
            "semantic_label": annotations.get("semanticlabel") if isinstance(annotations, Mapping) else None,
            "confidence": evidence.get("confidence"),
        }
        column = _apply_column(table, column_payload, source_name="governed_entity", governed=True)
        if column:
            column["governance"] = _governance(entity)


def _relationship_identity(raw: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        _text(raw.get("left_table")) or "",
        _text(raw.get("left_column")) or "",
        _text(raw.get("right_table")) or "",
        _text(raw.get("right_column")) or "",
    )


def _relationship_sources(graph: Mapping[str, Any], governed: Iterable[Any]) -> List[Dict[str, Any]]:
    # Governed schema-v2 edges are preferred over their schema-v1 aliases.
    graph_rows = graph.get("edges") or graph.get("joins") or []
    rows: List[Dict[str, Any]] = [dict(row) for row in graph_rows if isinstance(row, Mapping)]
    indexes: Dict[tuple[str, str, str, str], List[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        indexes[_relationship_identity(row)].append(index)

    for item in governed:
        row = {
            "record_key": _value(item, "record_key"),
            "left_table": _value(item, "left_table"),
            "left_column": _value(item, "left_column"),
            "right_table": _value(item, "right_table"),
            "right_column": _value(item, "right_column"),
            "relationship_type": _value(item, "relationship_type"),
            "join_sql": _value(item, "join_sql"),
            "join_type": _value(item, "join_type"),
            "confidence": _value(item, "confidence_score"),
            "reason": _value(item, "reason"),
            "is_recommended": bool(_value(item, "is_recommended", False)),
            "relationship_semantics": _json_value(
                _value(item, "relationship_semantics_json"), {}
            ),
            "governance": _governance(item),
            "origin": "governed",
        }
        identity = _relationship_identity(row)
        if indexes.get(identity):
            index = indexes[identity][0]
            merged = dict(rows[index])
            merged.update({key: value for key, value in row.items() if value not in (None, "", {})})
            rows[index] = merged
        else:
            indexes[identity].append(len(rows))
            rows.append(row)
    return rows


def _declared_fk_match(source_column: Dict[str, Any], target_table: str, target_column: str) -> bool:
    return any(
        ref.get("table_name") == target_table and ref.get("column_name") == target_column
        for ref in source_column["foreign_key_references"]
    )


def _build_relationships(
    graph: Mapping[str, Any],
    governed: Iterable[Any],
    tables: MutableMapping[str, Dict[str, Any]],
    source: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    used_ids: Dict[str, int] = defaultdict(int)
    for raw in _relationship_sources(graph, governed):
        left_table, left_column, right_table, right_column = _relationship_identity(raw)
        if not all((left_table, left_column, right_table, right_column)):
            continue
        source_table = _ensure_table(tables, left_table, source)
        target_table = _ensure_table(tables, right_table, source)
        if source_table is None or target_table is None:
            continue
        source_column = _ensure_column(source_table, left_column)
        target_column = _ensure_column(target_table, right_column)
        if source_column is None or target_column is None:
            continue

        semantics = raw.get("relationship_semantics") or {}
        if not isinstance(semantics, Mapping):
            semantics = {}
        relationship_type = _text(raw.get("relationship_type"), raw.get("edge_type"), "inferred") or "inferred"
        edge_type = _text(raw.get("edge_type"), relationship_type) or "inferred"
        reason = _text(raw.get("reason"), raw.get("confidence_reason"))
        origin = _text(raw.get("origin"), "unknown") or "unknown"
        declared_fk = (
            edge_type.lower() == "fk"
            or relationship_type.lower() in {"fk", "foreign_key"}
            or "foreign_key" in (reason or "").lower()
            or _declared_fk_match(source_column, right_table, right_column)
        )

        base_id = _text(raw.get("record_key"), raw.get("join_id")) or _stable_id(
            "relationship", left_table, left_column, right_table, right_column, relationship_type
        )
        used_ids[base_id] += 1
        relationship_id = base_id if used_ids[base_id] == 1 else f"{base_id}:{used_ids[base_id]}"

        confidence = _float(raw.get("confidence"))
        if confidence is None:
            # Governed schema-v2 currently stores confidence in planning_cost.
            confidence = _float(raw.get("planning_cost"))
        cardinality = _text(semantics.get("cardinality"))
        if not cardinality and any(token in relationship_type.upper() for token in ("ONE", "MANY")):
            cardinality = relationship_type.upper()

        relationship = {
            "id": relationship_id,
            "source": {
                "table_id": source_table["id"],
                "table_name": left_table,
                "column_id": source_column["id"],
                "column_name": left_column,
            },
            "target": {
                "table_id": target_table["id"],
                "table_name": right_table,
                "column_id": target_column["id"],
                "column_name": right_column,
            },
            "relationship_type": relationship_type,
            "cardinality": cardinality,
            "constraint_kind": "foreign_key" if declared_fk else (
                "semantic_join" if edge_type.lower() == "semantic" else "inferred_join"
            ),
            "is_declared_foreign_key": declared_fk,
            "join_type": _text(raw.get("join_type"), "INNER") or "INNER",
            "join_sql": _text(
                raw.get("join_sql"), raw.get("joinsql"), f"{left_table}.{left_column} = {right_table}.{right_column}"
            ),
            "condition": _text(
                raw.get("condition"), f"{left_table}.{left_column} = {right_table}.{right_column}"
            ),
            "confidence": confidence,
            "reason": reason,
            "origin": origin,
            "edge_type": edge_type,
            "is_recommended": bool(raw.get("is_recommended", raw.get("is_best_for_pair", False))),
            "is_best_for_pair": bool(raw.get("is_best_for_pair", False)),
            "governance": raw.get("governance"),
        }
        result.append(relationship)

        for column in (source_column, target_column):
            column["is_join_key"] = True
            if relationship_id not in column["relationship_ids"]:
                column["relationship_ids"].append(relationship_id)
        if declared_fk:
            source_column["is_foreign_key"] = True
            matched = False
            for reference in source_column["foreign_key_references"]:
                if reference["table_name"] == right_table and reference["column_name"] == right_column:
                    reference["relationship_id"] = relationship_id
                    matched = True
            if not matched:
                source_column["foreign_key_references"].append({
                    "table_id": target_table["id"],
                    "table_name": right_table,
                    "column_id": target_column["id"],
                    "column_name": right_column,
                    "status": "declared",
                    "relationship_id": relationship_id,
                })
        elif relationship_type.upper() == "MANY_TO_ONE":
            source_column["is_foreign_key_candidate"] = True

        for table, neighbour in ((source_table, target_table), (target_table, source_table)):
            if relationship_id not in table["relationship_ids"]:
                table["relationship_ids"].append(relationship_id)
            if neighbour["id"] not in table["neighbour_table_ids"]:
                table["neighbour_table_ids"].append(neighbour["id"])
    return result


_KNOWLEDGE_NAME_FIELDS = (
    "metric_name", "kpi_name", "rule_name", "flow_name", "role_name",
    "logic_id", "constraint_name", "name", "description",
)


def _legacy_knowledge(records: Iterable[Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        kind = str(record.get("type") or record.get("record_type") or "").lower()
        if kind in {"", "table", "column", "join", "relationship"}:
            continue
        structured = record.get("structureddata") or {}
        metadata = record.get("metadata") or {}
        if not isinstance(structured, Mapping):
            structured = {}
        if not isinstance(metadata, Mapping):
            metadata = {}
        name = next((_text(structured.get(field)) for field in _KNOWLEDGE_NAME_FIELDS if _text(structured.get(field))), None)
        tables = _unique_strings(
            _list(metadata.get("tables"))
            + _list(structured.get("table"))
            + _list(structured.get("table_context"))
            + _list(structured.get("affected_tables"))
        )
        columns = _unique_strings(
            _list(metadata.get("columns"))
            + _list(structured.get("column"))
            + _list(structured.get("affected_columns"))
        )
        item_id = _text(record.get("id")) or _stable_id("knowledge", kind, name, *tables, *columns)
        items.append({
            "id": item_id,
            "kind": kind,
            "name": name or kind.replace("_", " ").title(),
            "description": _text(structured.get("description"), record.get("embeddingtext")),
            "tables": tables,
            "columns": columns,
            "formula_sql": _text(
                structured.get("formula_sql"), structured.get("formula"),
                structured.get("sql_fragment"), structured.get("sql_case_when"),
            ),
            "aggregation": _text(structured.get("aggregation")),
            "business_context": _text(structured.get("business_context")),
            "confidence": _float(record.get("confidence")),
            "source": _text(record.get("sourceagent"), "legacy_kb_record"),
            "governance": None,
        })
    return items


def _build_knowledge(rules: Iterable[Any], records: Iterable[Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen = set()
    for rule in rules:
        kind = _text(_value(rule, "rule_type"), "business_rule") or "business_rule"
        name = _text(_value(rule, "rule_name"), kind.replace("_", " ").title()) or kind
        tables = _unique_strings([_value(rule, "target_table")])
        columns = _unique_strings([_value(rule, "target_column")])
        item = {
            "id": _text(_value(rule, "record_key")) or _stable_id("knowledge", kind, name, *tables, *columns),
            "kind": kind,
            "name": name,
            "description": _text(_value(rule, "description")),
            "tables": tables,
            "columns": columns,
            "formula_sql": _text(_value(rule, "formula_sql")),
            "aggregation": _text(_value(rule, "aggregation")),
            "business_context": _text(_value(rule, "business_context")),
            "confidence": None,
            "source": "governed_rule",
            "governance": _governance(rule),
        }
        key = (kind.lower(), name.lower(), tuple(tables), tuple(columns))
        seen.add(key)
        items.append(item)

    for item in _legacy_knowledge(records):
        key = (
            item["kind"].lower(), item["name"].lower(),
            tuple(item["tables"]), tuple(item["columns"]),
        )
        if key not in seen:
            seen.add(key)
            items.append(item)
    return items


def _finish_tables(
    tables: MutableMapping[str, Dict[str, Any]],
    knowledge: Iterable[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    for item in knowledge:
        for table_name in item.get("tables", []):
            table = tables.get(table_name)
            if table and item["id"] not in table["knowledge_ids"]:
                table["knowledge_ids"].append(item["id"])

    result = []
    for table_name in sorted(tables, key=str.lower):
        table = tables[table_name]
        columns = list(table.pop("_columns").values())
        table.pop("_declared_foreign_keys", None)
        columns.sort(key=lambda column: (column["ordinal_position"], column["name"].lower()))
        # PKs first is a frontend concern. Preserve schema order and expose key lists.
        table["columns"] = columns
        table["primary_key"] = [column["name"] for column in columns if column["is_primary_key"]]
        foreign_keys = []
        for column in columns:
            for reference in column["foreign_key_references"]:
                foreign_keys.append({
                    "column": column["name"],
                    "ref_table": reference["table_name"],
                    "ref_column": reference["column_name"],
                    "status": reference["status"],
                    "relationship_id": reference["relationship_id"],
                })
        table["foreign_keys"] = foreign_keys
        table["contains_sensitive_columns"] = any(column["is_sensitive"] for column in columns)
        result.append(table)
    return result


def build_database_diagram_payload(
    *,
    graph: Mapping[str, Any],
    entities: Iterable[Any] = (),
    relationships: Iterable[Any] = (),
    rules: Iterable[Any] = (),
    kb_records: Iterable[Any] = (),
    source: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Return the additive ``diagram`` object used by database diagram UIs."""
    source_payload = dict(source or {})
    source_payload.setdefault("graph_version", graph.get("graph_version"))
    source_payload.setdefault("graph_checksum", graph.get("graph_checksum"))
    meta = graph.get("_meta") or {}
    if isinstance(meta, Mapping):
        source_payload.setdefault("generated_at", meta.get("generated_at"))

    entities = list(entities)
    relationships = list(relationships)
    rules = list(rules)
    kb_records = list(kb_records)

    table_map: Dict[str, Dict[str, Any]] = {}
    _apply_graph_tables(graph, table_map, source_payload)
    _apply_legacy_records(kb_records, table_map, source_payload)
    _apply_governed_entities(entities, table_map, source_payload)
    relationship_rows = _build_relationships(
        graph, relationships, table_map, source_payload
    )
    knowledge = _build_knowledge(rules, kb_records)
    table_rows = _finish_tables(table_map, knowledge)

    columns = [column for table in table_rows for column in table["columns"]]
    missing_type_count = sum(1 for column in columns if column["data_type"] == "unknown")
    missing_description_count = sum(1 for table in table_rows if not table["description"])
    tables_without_pk = sum(1 for table in table_rows if not table["primary_key"])
    isolated_tables = sum(1 for table in table_rows if not table["relationship_ids"])

    warnings = []
    for code, count, message in (
        ("tables_without_primary_key", tables_without_pk, "Tables without known primary keys"),
        ("columns_without_data_type", missing_type_count, "Columns with unknown data types"),
        ("tables_without_business_description", missing_description_count, "Tables without business descriptions"),
    ):
        if count:
            warnings.append({"code": code, "count": count, "message": message})

    return {
        "contract_version": DIAGRAM_CONTRACT_VERSION,
        "source": source_payload,
        "summary": {
            "table_count": len(table_rows),
            "column_count": len(columns),
            "relationship_count": len(relationship_rows),
            "primary_key_column_count": sum(1 for column in columns if column["is_primary_key"]),
            "foreign_key_column_count": sum(1 for column in columns if column["is_foreign_key"]),
            "join_key_column_count": sum(1 for column in columns if column["is_join_key"]),
            "isolated_table_count": isolated_tables,
            "sensitive_column_count": sum(1 for column in columns if column["is_sensitive"]),
            "knowledge_item_count": len(knowledge),
        },
        "tables": table_rows,
        "relationships": relationship_rows,
        "knowledge": knowledge,
        "warnings": warnings,
        "capabilities": {
            "column_level_relationships": True,
            "primary_and_foreign_keys": True,
            "business_descriptions": True,
            "governance_metadata": True,
            "sensitive_values_redacted": True,
        },
    }
