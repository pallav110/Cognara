"""
Publication Service for Segment C of the KB Pipeline.

Manages promotion of approved staged knowledge items to current version,
demotion of prior current versions to stale, deterministic graph projection
building & checksumming, and enqueuing vector outbox entries.

Qdrant is NEVER called inside MySQL transactions in this module.
"""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    KBPipelineArtifact,
    KBPipelineRun,
    KBPipelineState,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
    KBVectorOutbox,
)
from knowledge_base.governance.constants import (
    ApprovalStatus,
    GovernanceState,
    VectorOutboxStatus,
    WorkflowState,
)
from knowledge_base.governance.relationship_flags import extract_flags
from knowledge_base.governance.rule_validation import rule_is_review_ready
from knowledge_base.governance.description_authority import resolve_description
from knowledge_base.governance.run_service import lock_scoped_run, transition_locked
from knowledge_base.governance.utils import (
    canonical_json,
    safe_json_dumps,
    safe_json_loads,
    utcnow,
)
from knowledge_base.governance.vector_outbox_worker import (
    derive_point_id,
    update_vector_index_run_checkpoint,
)
from knowledge_base.storage.qdrant_kb_store import get_kb_collection_name
from knowledge_base.kb_logger import get_existing_kb_run_log
from knowledge_base.governance.record_field_contract import (
    audit_orm_rows,
    missing_required_fields,
    orm_entity_to_dict,
    orm_relationship_to_dict,
    orm_rule_to_dict,
)

logger = logging.getLogger(__name__)


def _identity_gaps(item: Any) -> List[str]:
    if isinstance(item, KBKnowledgeEntity):
        kind, rec = orm_entity_to_dict(item)
    elif isinstance(item, KBKnowledgeRelationship):
        kind, rec = orm_relationship_to_dict(item)
    elif isinstance(item, KBKnowledgeRule):
        kind, rec = orm_rule_to_dict(item)
    else:
        return []
    return missing_required_fields(kind, rec, identity_only=True)


class PublicationError(Exception):
    """Raised when publication cannot proceed due to invalid state or validation errors."""
    pass


class PublicationConflictError(Exception):
    """Raised when run is in an invalid state for publication."""
    pass


@dataclass
class GraphProjection:
    schema_version: int = 2
    graph_version: str = ""
    graph_checksum: str = ""
    nodes: List[Dict[str, Any]] = field(default_factory=list)
    edges: List[Dict[str, Any]] = field(default_factory=list)
    # 1.0-schema compat aliases (populated by build_graph_projection)
    tables_v1: Dict[str, Any] = field(default_factory=dict)
    joins_v1: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """
        Emit graph artifact with DUAL schema support:
        - schema_version 2.0 keys: ``nodes``, ``edges``
        - schema_version 1.0 alias keys: ``tables`` (dict keyed by table name),
          ``joins`` (list of edge dicts with join_id/weight/etc.)

        Both key sets describe the same topology so legacy patchers (_graph_patch.py)
        and new governed endpoints can consume the same artifact without conversion.
        """
        return {
            "schema_version": self.schema_version,
            "graph_version": self.graph_version,
            "graph_checksum": self.graph_checksum,
            # --- Schema 2.0 keys (governed pipeline) ---
            "nodes": self.nodes,
            "edges": self.edges,
            # --- Schema 1.0 alias keys (legacy patchers / visualizers) ---
            "tables": self.tables_v1,
            "joins": self.joins_v1,
        }


@dataclass
class PublicationResult:
    status: str  # "success" | "already_completed"
    run_id: str
    company_code: str
    connection_id: int
    promoted_count: int
    stale_count: int
    rejected_count: int
    outbox_count: int
    graph_version: str
    graph_checksum: str
    completed_at: datetime


def _build_v1_weight(confidence: float, edge_type: str) -> float:
    """Mirror of build_graph.py / _graph_patch.py _weight(): lower = higher planning preference."""
    base = {"fk": 0.05, "inferred": 0.20, "semantic": 0.50}.get(
        (edge_type or "").lower(), 0.40
    )
    return round(base + (1.0 - max(0.0, min(1.0, confidence))), 4)


def _build_v1_tables_and_joins(
    table_names: Set[str],
    relationships: List[Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Build 1.0-schema ``tables`` dict and ``joins`` list from the same set of approved
    relationships used for the 2.0 projection.

    The ``tables`` dict is keyed by table name and contains join-participation fields
    (joins_as_left, joins_as_right, join_count, neighbour_tables) that _graph_patch.py
    uses when recomputing indexes after a join mutation.

    The ``joins`` list matches the structure produced by build_graph.py / _to_graph_entry()
    so _graph_patch.py can iterate, filter, and replace entries without modification.
    """
    import hashlib as _hashlib

    # Initialise table nodes
    tables_v1: Dict[str, Any] = {}
    for t in sorted(table_names):
        tables_v1[t] = {
            "table_name": t,
            "join_count": 0,
            "joins_as_left": [],
            "joins_as_right": [],
            "neighbour_tables": [],
        }

    joins_v1: List[Dict[str, Any]] = []
    for rel in relationships:
        lt = rel.left_table or ""
        lc = rel.left_column or ""
        rt = rel.right_table or ""
        rc = rel.right_column or ""

        # Derive join_id with same md5 formula as build_graph.py so IDs are consistent
        join_id = _hashlib.md5(f"{lt}:{lc}:{rt}:{rc}".encode()).hexdigest()

        edge_type = (rel.relationship_type or "inferred").lower()
        join_type = rel.join_type or "INNER"
        join_sql = rel.join_sql or f"{lt}.{lc} = {rt}.{rc}"
        confidence = float(rel.confidence_score) if rel.confidence_score is not None else 1.0
        w = _build_v1_weight(confidence, edge_type)

        join_obj = {
            "join_id": join_id,
            "agent3_id": rel.record_key or join_id,
            "left_table": lt,
            "left_column": lc,
            "right_table": rt,
            "right_column": rc,
            "join_type": join_type,
            "join_sql": join_sql,
            "condition": f"{lt}.{lc} = {rt}.{rc}",
            "edge_type": edge_type,
            "origin": "governed",
            "nullable": False,
            "confidence": confidence,
            "weight": w,
            "confidence_reason": rel.reason or "",
            "is_best_for_pair": False,  # recomputed below
            "embedding_text": (
                f"join: {lt}.{lc} → {rt}.{rc} [{edge_type.upper()}]"
            ),
        }
        joins_v1.append(join_obj)

        # Update table participation
        if lt in tables_v1:
            tables_v1[lt]["joins_as_left"].append(join_id)
            if rt not in tables_v1[lt]["neighbour_tables"]:
                tables_v1[lt]["neighbour_tables"].append(rt)
        if rt in tables_v1:
            tables_v1[rt]["joins_as_right"].append(join_id)
            if lt not in tables_v1[rt]["neighbour_tables"]:
                tables_v1[rt]["neighbour_tables"].append(lt)

    # Recompute join_count and is_best_for_pair
    for t in tables_v1:
        tables_v1[t]["join_count"] = (
            len(tables_v1[t]["joins_as_left"]) + len(tables_v1[t]["joins_as_right"])
        )

    best_w: Dict[str, float] = {}
    best_id: Dict[str, str] = {}
    for j in joins_v1:
        dir_key = f"{j['left_table']}||{j['right_table']}"
        if dir_key not in best_w or j["weight"] < best_w[dir_key]:
            best_w[dir_key] = j["weight"]
            best_id[dir_key] = j["join_id"]
    best_ids = set(best_id.values())
    for j in joins_v1:
        j["is_best_for_pair"] = j["join_id"] in best_ids

    return tables_v1, joins_v1


async def build_graph_projection(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> GraphProjection:
    """
    Project deterministic JSON graph (schema_version: 2) from approved, is_current = 1
    relationships and entities.  Emits both 2.0 (nodes/edges) and 1.0 (tables/joins)
    representations so the artifact is compatible with both legacy patchers and the
    governed pipeline.
    """
    # 1. Fetch current approved relationships
    stmt_rel = (
        select(KBKnowledgeRelationship)
        .where(
            KBKnowledgeRelationship.company_code == company_code,
            KBKnowledgeRelationship.connection_id == connection_id,
            KBKnowledgeRelationship.is_current == 1,
            KBKnowledgeRelationship.approval_status == ApprovalStatus.APPROVED.value,
            KBKnowledgeRelationship.governance_state == GovernanceState.APPROVED.value,
        )
        .order_by(KBKnowledgeRelationship.record_key)
    )
    rel_res = await db.execute(stmt_rel)
    relationships = rel_res.scalars().all()

    # 2. Fetch current approved entities
    stmt_ent = (
        select(KBKnowledgeEntity)
        .where(
            KBKnowledgeEntity.company_code == company_code,
            KBKnowledgeEntity.connection_id == connection_id,
            KBKnowledgeEntity.is_current == 1,
            KBKnowledgeEntity.approval_status == ApprovalStatus.APPROVED.value,
            KBKnowledgeEntity.governance_state == GovernanceState.APPROVED.value,
        )
        .order_by(KBKnowledgeEntity.record_key)
    )
    ent_res = await db.execute(stmt_ent)
    entities = ent_res.scalars().all()

    # Collect table names from entities and relationship endpoints
    table_names: Set[str] = set()
    for ent in entities:
        if ent.entity_type == "table" and ent.table_name:
            table_names.add(ent.table_name)

    for rel in relationships:
        if rel.left_table:
            table_names.add(rel.left_table)
        if rel.right_table:
            table_names.add(rel.right_table)

    # --- Schema 2.0: nodes list + edges list ---
    nodes = [{"table": t} for t in sorted(table_names)]

    edges: List[Dict[str, Any]] = []
    for rel in relationships:
        semantics = safe_json_loads(rel.relationship_semantics_json, default={}) or {}
        edge = {
            "record_key": rel.record_key,
            "left_table": rel.left_table,
            "left_column": rel.left_column,
            "right_table": rel.right_table,
            "right_column": rel.right_column,
            "relationship_type": rel.relationship_type,
            "join_sql": rel.join_sql,
            "join_type": rel.join_type,
            "relationship_semantics": semantics,
            "version": rel.version,
            "planning_cost": float(rel.confidence_score) if rel.confidence_score is not None else 1.0,
        }
        edges.append(edge)

    # --- Schema 1.0: tables dict + joins list (for _graph_patch.py / legacy consumers) ---
    tables_v1, joins_v1 = _build_v1_tables_and_joins(table_names, relationships)

    # Calculate checksum and graph version deterministically (based on 2.0 representation)
    checksum_payload = {
        "schema_version": 2,
        "nodes": nodes,
        "edges": edges,
    }
    canonical_str = canonical_json(checksum_payload)
    checksum = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
    graph_version = f"g_{run_id}_{checksum[:12]}"

    return GraphProjection(
        schema_version=2,
        graph_version=graph_version,
        graph_checksum=checksum,
        nodes=nodes,
        edges=edges,
        tables_v1=tables_v1,
        joins_v1=joins_v1,
    )


async def rebuild_graph_projection(
    db: AsyncSession,
    *,
    run: Any,
    update_pipeline_artifact_status: bool = True,
) -> tuple[str, str]:
    """Rebuild and persist the governed graph projection for auxiliary writers."""
    graph_projection = await build_graph_projection(
        db,
        company_code=run.company_code,
        connection_id=run.connection_id,
        run_id=run.run_id,
    )
    artifact = (
        await db.execute(
            select(KBPipelineArtifact).where(
                KBPipelineArtifact.company_code == run.company_code,
                KBPipelineArtifact.connection_id == run.connection_id,
            )
        )
    ).scalar_one_or_none()
    if artifact is None:
        artifact = KBPipelineArtifact(
            company_code=run.company_code,
            connection_id=run.connection_id,
            created_at=utcnow(),
        )
        db.add(artifact)
    if update_pipeline_artifact_status:
        artifact.run_id = run.run_id
        artifact.pipeline_status = "success"
        artifact.current_gate = None
    artifact.graph_data = safe_json_dumps(graph_projection.to_dict())
    artifact.graph_version = graph_projection.graph_version
    artifact.graph_checksum = graph_projection.graph_checksum
    artifact.schema_version = "2.0"
    artifact.updated_at = utcnow()
    if hasattr(run, "graph_version"):
        run.graph_version = graph_projection.graph_version
    await db.flush()
    return graph_projection.graph_version, graph_projection.graph_checksum


def _generate_vector_payload(item: Any, company_code: str, connection_id: int, run_id: str, operation: str) -> Tuple[str, Dict[str, Any]]:
    """Helper to derive vector_text and metadata dict for a promoted/stale KB row."""
    if isinstance(item, KBKnowledgeEntity):
        evidence = safe_json_loads(item.evidence_json, default={}) or {}
        if not isinstance(evidence, dict):
            evidence = {}
        authority = evidence.get("description_authority") or {}
        if not isinstance(authority, dict):
            authority = {}
        physical_name = (
            f"{item.table_name}.{item.column_name}"
            if item.entity_type == "column"
            else str(item.table_name or "")
        )
        resolution = resolve_description(
            approved_semantic_definition=authority.get("approved_semantic_definition"),
            approved_glossary=authority.get("approved_glossary"),
            approved_business_rule=authority.get("approved_business_rule"),
            approved_business_description=item.approved_description,
            verified_source_description=(
                item.source_description if authority.get("source_verified") else None
            ),
            ai_proposed_description=item.ai_proposed_description,
            physical_name=physical_name,
            llm_hypothesis=authority.get("llm_hypothesis"),
            ai_confidence=item.description_confidence,
            evidence_ids=safe_json_loads(item.evidence_ids_json, default=[]) or [],
            # Published vectors represent approved relational truth. An AI-only
            # proposal or hypothesis must never become searchable authority.
            allow_proposals=False,
        )
        desc = resolution.text
        v_text = desc
        semantic_attributes = evidence.get("semantic_attributes") or {}
        if not isinstance(semantic_attributes, dict):
            semantic_attributes = {}
        evidence_structured = evidence.get("structureddata") or evidence
        if not isinstance(evidence_structured, dict):
            evidence_structured = {}

        def _semantic_value(key: str, default: Any = None) -> Any:
            value = semantic_attributes.get(key)
            if value is None:
                value = evidence_structured.get(key)
            if value is None:
                value = evidence.get(key)
            return default if value is None else value

        col_names: List[str] = []
        col_details: List[Dict[str, Any]] = []

        if item.entity_type == "table":
            try:
                import json as _json
                ev_data = evidence
                cols_in_ev = ev_data.get("columns") or []
                if isinstance(cols_in_ev, list):
                    for c in cols_in_ev:
                        if isinstance(c, dict):
                            cn = c.get("name") or c.get("column_name")
                            dt = c.get("type") or c.get("data_type") or "unknown"
                            pk = bool(c.get("is_primary_key") or c.get("is_pk"))
                            if cn:
                                col_names.append(cn)
                                col_details.append({"column_name": cn, "data_type": dt, "is_primary_key": pk})
                        elif isinstance(c, str) and c.strip():
                            col_names.append(c.strip())
                            col_details.append({"column_name": c.strip(), "data_type": "unknown", "is_primary_key": False})
            except Exception:
                pass

            if col_details:
                col_str = ", ".join(f"{c['column_name']} ({c['data_type']})" for c in col_details[:30])
                if col_str and "Columns:" not in v_text:
                    v_text += f" | Columns: {col_str}"

        # For columns: append categorical values if stored and not already in the description
        if item.entity_type == "column" and item.categorical_values:
            import json as _json
            try:
                cat_vals = _json.loads(item.categorical_values) if isinstance(item.categorical_values, str) else item.categorical_values
                if isinstance(cat_vals, list) and cat_vals:
                    cat_str = f" [Categorical values: {', '.join(str(v) for v in cat_vals[:20])}]"
                    if "Categorical values" not in v_text:
                        v_text += cat_str
            except Exception:
                pass

        tables = [item.table_name] if item.table_name else []
        columns = col_names if (item.entity_type == "table" and col_names) else ([item.column_name] if item.column_name else [])
        conf = resolution.confidence

        semantic_roles = _semantic_value("semantic_roles", [])
        if not isinstance(semantic_roles, list):
            semantic_roles = [str(semantic_roles)] if semantic_roles else []
        role = str(_semantic_value("role", "regular") or "regular")
        if role != "regular" and role not in semantic_roles:
            semantic_roles.insert(0, role)
        annotations = _semantic_value("annotations", {})
        if not isinstance(annotations, dict):
            annotations = {}
        semantic_label = (
            annotations.get("semanticlabel")
            or _semantic_value("semanticlabel")
            or item.business_name
            or ""
        )
        currency_like = bool(
            annotations.get("currencylike")
            or _semantic_value("currencylike", False)
            or "currency" in semantic_roles
        )

        meta = {
            # Legacy & Search filter fields expected by Qdrant search consumers / kb_adapter
            "type": item.entity_type,  # "table" or "column"
            "status": "accepted",
            "confidence": conf,
            "tables": tables,
            "columns": columns,
            # Detail fields
            "entity_type": item.entity_type,
            "table_name": item.table_name or "",
            "table": item.table_name or "",
            "column_name": item.column_name or "",
            "column": item.column_name or "",
            "data_type": item.data_type or "",
            "datatype": item.data_type or "",
            "record_kind": "entity",
            "is_primary_key": bool(item.is_primary_key),
            "is_categorical": bool(item.is_categorical),
            "is_sensitive": bool(item.is_sensitive),
            "business_name": item.business_name or "",
            "business_purpose": desc,
            "description_source": resolution.source,
            "description_confidence": resolution.confidence,
            "evidence_ids": list(resolution.evidence_ids),
            "column_details": col_details if item.entity_type == "table" else [],
            "structureddata": {
                "tablename": item.table_name or "",
                "table": item.table_name or "",
                "column": item.column_name or "",
                "datatype": item.data_type or "",
                "role": role,
                "semantic_roles": semantic_roles,
                "aggregation": str(_semantic_value("aggregation", "NONE") or "NONE"),
                "nullhandling": str(
                    _semantic_value(
                        "nullhandling",
                        _semantic_value("null_handling", "IGNORE"),
                    )
                    or "IGNORE"
                ),
                "is_primary": bool(item.is_primary_key or _semantic_value("is_primary", False)),
                "is_foreign": bool(_semantic_value("is_foreign", False)),
                "nullable": bool(_semantic_value("nullable", True)),
                # Phase 2 statistical fingerprint (services/fingerprinter.py) —
                # stamped into structureddata by Segment B1, surfaced by kb_adapter
                "fingerprint": (
                    evidence_structured.get("fingerprint")
                    if isinstance(evidence_structured, dict)
                    else {}
                ) or {},
                "business_purpose": desc,
                "columns": col_details if item.entity_type == "table" else [],
                "annotations": {
                    "businesspurpose": desc,
                    "semanticlabel": semantic_label,
                    "currencylike": currency_like,
                },
            },
        }
        if item.entity_type == "table":
            primary_key = _semantic_value("primarykey", _semantic_value("primary_key", []))
            foreign_keys = _semantic_value("foreignkeys", _semantic_value("foreign_keys", []))
            row_grain = _semantic_value("row_grain", {})
            meta["structureddata"].update({
                "primarykey": primary_key if isinstance(primary_key, list) else [],
                "pk_source": str(_semantic_value("pk_source", "ddl") or "ddl"),
                "foreignkeys": foreign_keys if isinstance(foreign_keys, list) else [],
                "tabletype": str(_semantic_value("tabletype", _semantic_value("table_type", "unknown")) or "unknown"),
                # Phase 3 business entity type (agent1_tables.infer_entity_type) and
                # Phase 5 cruft flag (agent1_tables.is_cruft_table) must survive
                # publication so kb_adapter / rich DDL can consume them at query time.
                "entitytype": str(
                    _semantic_value("entitytype", _semantic_value("entity_type", "GenericTable") or "GenericTable")
                    or "GenericTable"
                ),
                "iscruft": bool(_semantic_value("iscruft", _semantic_value("is_cruft", False))),
                "hasstatuscolumn": bool(
                    _semantic_value("hasstatuscolumn", _semantic_value("has_status_column", False))
                ),
                "hastimecolumns": bool(
                    _semantic_value("hastimecolumns", _semantic_value("has_time_columns", False))
                ),
                "row_grain": row_grain if isinstance(row_grain, dict) else {},
            })
    elif isinstance(item, KBKnowledgeRelationship):
        v_text = f"relationship: {item.left_table}.{item.left_column} {item.relationship_type} {item.right_table}.{item.right_column} ({item.join_type})"
        if item.reason:
            v_text += f" - {item.reason}"

        tables = list(dict.fromkeys([t for t in [item.left_table, item.right_table] if t]))
        columns = list(dict.fromkeys([c for c in [item.left_column, item.right_column] if c]))
        conf = float(getattr(item, "confidence_score", getattr(item, "confidence", 1.0)) or 1.0)
        join_sql = getattr(item, "join_sql", None) or f"{item.left_table}.{item.left_column} = {item.right_table}.{item.right_column}"

        meta = {
            # Legacy & Search filter fields expected by Qdrant search consumers / kb_adapter
            "type": "join",
            "status": "accepted",
            "confidence": conf,
            "tables": tables,
            "columns": columns,
            # Detail fields
            "left_table": item.left_table or "",
            "left_column": item.left_column or "",
            "right_table": item.right_table or "",
            "right_column": item.right_column or "",
            "relationship_type": item.relationship_type or "INFERRED",
            "join_type": item.join_type or "INNER",
            "join_sql": join_sql,
            "joinsql": join_sql,
            "record_kind": "relationship",
            "structureddata": {
                "left_table": item.left_table or "",
                "left_column": item.left_column or "",
                "right_table": item.right_table or "",
                "right_column": item.right_column or "",
                "relationship_type": item.relationship_type or "INFERRED",
                "join_type": item.join_type or "INNER",
                "join_sql": join_sql,
                "joinsql": join_sql,
            },
        }
    elif isinstance(item, KBKnowledgeRule):
        ev_data = {}
        if item.evidence_json:
            import json as _json
            try:
                ev_data = _json.loads(item.evidence_json) if isinstance(item.evidence_json, str) else (item.evidence_json or {})
            except Exception:
                ev_data = {}

        desc = ""
        if isinstance(ev_data, dict):
            desc = (
                ev_data.get("embeddingtext")
                or ev_data.get("embedding_text")
                or ev_data.get("description")
                or ev_data.get("business_context")
                or ev_data.get("business_purpose")
                or ""
            )
        if not desc:
            desc = item.description or item.business_context or ""

        rule_type = item.rule_type or "business_rule"

        if desc:
            v_text = desc
            if item.rule_name and item.rule_name.lower() not in desc.lower():
                v_text = f"rule [{rule_type}]: {item.rule_name} - {desc}"
        else:
            v_text = f"rule [{rule_type}]: {item.rule_name}"
            if item.description:
                v_text += f" - {item.description}"
            if item.formula_sql:
                v_text += f" | formula: {item.formula_sql}"

        tables = []
        if item.target_table:
            tables = [t.strip() for t in item.target_table.split(",") if t.strip()]

        columns = []
        if item.target_column:
            columns = [c.strip() for c in item.target_column.split(",") if c.strip()]

        conf = float(getattr(item, "confidence_score", getattr(item, "confidence", 1.0)) or 1.0)

        meta = {
            # Legacy & Search filter fields expected by Qdrant search consumers / kb_adapter
            "type": rule_type,  # e.g., "metric", "constraint", "derived_logic", "business_rule", etc.
            "status": "accepted",
            "confidence": conf,
            "tables": tables,
            "columns": columns,
            # Detail fields
            "rule_type": rule_type,
            "rule_name": item.rule_name or "",
            "rule_id": item.rule_name or getattr(item, "record_key", "rule"),
            "metric_name": item.rule_name if rule_type in ("metric", "kpi") else "",
            "target_table": item.target_table or "",
            "table": (tables[0] if tables else ""),
            "target_column": item.target_column or "",
            "column": (columns[0] if columns else ""),
            "description": desc or item.description or "",
            "formula_sql": item.formula_sql or "",
            "formula": item.formula_sql or "",
            "sql_hint": item.formula_sql or "",
            "sql_fragment": item.formula_sql or "",
            "aggregation": getattr(item, "aggregation", None) or "",
            "null_handling": getattr(item, "null_handling", None) or "COALESCE",
            "synonyms": safe_json_loads(getattr(item, "synonyms_json", None), default=[]),
            "base_entity": getattr(item, "base_entity", None) or "",
            "entity_grain": getattr(item, "entity_grain", None) or "",
            "valid_dimensions": safe_json_loads(getattr(item, "valid_dimensions_json", None), default=[]),
            "default_filters": safe_json_loads(getattr(item, "default_filters_json", None), default=[]),
            "exclusions": safe_json_loads(getattr(item, "exclusions_json", None), default=[]),
            "time_field": getattr(item, "time_field", None) or "",
            "time_basis": getattr(item, "time_basis", None) or "",
            "currency": getattr(item, "currency", None) or "",
            "unit": getattr(item, "unit", None) or "",
            "duplicate_handling": getattr(item, "duplicate_handling", None) or "",
            "definition_owner": getattr(item, "definition_owner", None) or "",
            "validation_cases": safe_json_loads(getattr(item, "validation_cases_json", None), default=[]),
            "evidence_ids": safe_json_loads(getattr(item, "source_claim_ids_json", None), default=[]),
            "definition_version": getattr(item, "version", 1) or 1,
            "business_context": getattr(item, "business_context", None) or (ev_data.get("business_context") if isinstance(ev_data, dict) else "") or "",
            "record_kind": "rule",
            "structureddata": {
                "rule_type": rule_type,
                "rule_name": item.rule_name or "",
                "metric_name": item.rule_name if rule_type in ("metric", "kpi") else "",
                "description": desc or item.description or "",
                "formula_sql": item.formula_sql or "",
                "target_table": item.target_table or "",
                "target_column": item.target_column or "",
                "table": (tables[0] if tables else ""),
                "column": (columns[0] if columns else ""),
                "aggregation": getattr(item, "aggregation", None) or "",
                "null_handling": getattr(item, "null_handling", None) or "COALESCE",
                "synonyms": safe_json_loads(getattr(item, "synonyms_json", None), default=[]),
                "base_entity": getattr(item, "base_entity", None) or "",
                "entity_grain": getattr(item, "entity_grain", None) or "",
                "valid_dimensions": safe_json_loads(getattr(item, "valid_dimensions_json", None), default=[]),
                "default_filters": safe_json_loads(getattr(item, "default_filters_json", None), default=[]),
                "exclusions": safe_json_loads(getattr(item, "exclusions_json", None), default=[]),
                "time_field": getattr(item, "time_field", None) or "",
                "time_basis": getattr(item, "time_basis", None) or "",
                "currency": getattr(item, "currency", None) or "",
                "unit": getattr(item, "unit", None) or "",
                "duplicate_handling": getattr(item, "duplicate_handling", None) or "",
                "definition_owner": getattr(item, "definition_owner", None) or "",
                "validation_cases": safe_json_loads(getattr(item, "validation_cases_json", None), default=[]),
                "evidence_ids": safe_json_loads(getattr(item, "source_claim_ids_json", None), default=[]),
                "definition_version": getattr(item, "version", 1) or 1,
                "business_context": getattr(item, "business_context", None) or "",
                "formula": item.formula_sql or "",
                "bound": bool(tables and columns),
            },
        }
    else:
        v_text = f"record: {getattr(item, 'record_key', '')}"
        meta = {
            "type": "unknown",
            "status": "accepted",
            "confidence": 1.0,
            "tables": [],
            "columns": [],
            "record_kind": "unknown",
            "structureddata": {},
        }

    rec_key = getattr(item, "record_key", "")
    rec_ver = getattr(item, "version", 1)
    point_id = derive_point_id(company_code, connection_id, rec_key, rec_ver)

    meta.update({
        "company_code": company_code,
        "connection_id": connection_id,
        "run_id": run_id,
        "record_key": rec_key,
        "version": rec_ver,
        "point_id": point_id,
    })

    return v_text, meta


async def enqueue_vector_outbox_for_promoted_rows(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    promoted_rows: List[Any],
    stale_rows: List[Any],
    graph_version: str = "",
) -> int:
    """
    Insert KBVectorOutbox entries for approved upserts and stale deletes.
    Checks existing idempotency_keys to ensure safe retryability without unique constraint violations.
    Updates KBVectorIndexRun checkpoint.
    """
    outbox_entries: List[KBVectorOutbox] = []
    now = utcnow()

    # Collect idempotency keys to query existing
    idempotency_keys: List[str] = []
    pending_items: List[Tuple[Any, str]] = []  # (item, operation)

    for item in promoted_rows:
        if not getattr(item, "record_key", None):
            continue
        key_str = f"{company_code}:{connection_id}:{run_id}:{item.record_key}:v{item.version}:upsert"
        idem_key = hashlib.sha256(key_str.encode("utf-8")).hexdigest()
        idempotency_keys.append(idem_key)
        pending_items.append((item, "upsert"))

    for item in stale_rows:
        if not getattr(item, "record_key", None):
            continue
        key_str = f"{company_code}:{connection_id}:{run_id}:{item.record_key}:v{item.version}:delete"
        idem_key = hashlib.sha256(key_str.encode("utf-8")).hexdigest()
        idempotency_keys.append(idem_key)
        pending_items.append((item, "delete"))

    collection_name = get_kb_collection_name(company_code, connection_id)
    inserted_count = 0

    if idempotency_keys:
        # Query already existing idempotency keys
        stmt_existing = select(KBVectorOutbox.idempotency_key).where(
            KBVectorOutbox.idempotency_key.in_(idempotency_keys)
        )
        existing_res = await db.execute(stmt_existing)
        existing_set = set(existing_res.scalars().all())

        for item, operation in pending_items:
            key_str = f"{company_code}:{connection_id}:{run_id}:{item.record_key}:v{item.version}:{operation}"
            idem_key = hashlib.sha256(key_str.encode("utf-8")).hexdigest()

            if idem_key in existing_set:
                continue

            v_text, meta = _generate_vector_payload(item, company_code, connection_id, run_id, operation)
            point_id = derive_point_id(company_code, connection_id, item.record_key, item.version)
            record_type = meta.get("record_kind", "unknown")

            payload = {
                "company_code": company_code,
                "connection_id": connection_id,
                "run_id": run_id,
                "collection_name": collection_name,
                "point_id": point_id,
                "graph_version": graph_version,
                "operation": operation,
                "record_type": record_type,
                "record_key": item.record_key,
                "record_version": item.version,
                "vector_text": v_text,
                "metadata": meta,
                "payload": {
                    "vector_text": v_text,
                    "metadata": meta,
                },
            }

            outbox_row = KBVectorOutbox(
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                record_key=item.record_key,
                record_version=item.version,
                operation=operation,
                idempotency_key=idem_key,
                payload_json=safe_json_dumps(payload),
                status=VectorOutboxStatus.PENDING.value,
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            db.add(outbox_row)
            inserted_count += 1

    # Persist inserted rows first, then derive the checkpoint from the complete
    # run-scoped outbox. This also repairs a missing/stale checkpoint on retry.
    await db.flush()
    await update_vector_index_run_checkpoint(
        db,
        company_code,
        connection_id,
        run_id,
        phase="vector_queued",
    )

    return inserted_count



async def promote_run(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    actor_id: Optional[int] = None,
) -> PublicationResult:
    """
    Promote a governed run from 'publishing' to 'completed'.
    - Locks staged and current rows.
    - Sets approved staged rows to is_current = 1, governance_state = approved.
    - Demotes prior current rows to is_current = 0, approval_status = stale, governance_state = stale.
    - Enqueues vector outbox entries for promoted rows and demoted stale rows.
    - Projects graph data and persists KBPipelineArtifact and KBPipelineState.
    - Qdrant is NEVER called inside this transaction.
    """
    run = await lock_scoped_run(db, company_code=company_code, connection_id=connection_id, run_id=run_id)

    if run.workflow_state == WorkflowState.COMPLETED.value:
        logger.info("[PUBLICATION] Run '%s' is already completed.", run_id)
        # Fetch artifact graph info if present
        stmt_art = select(KBPipelineArtifact).where(
            KBPipelineArtifact.company_code == company_code,
            KBPipelineArtifact.connection_id == connection_id,
        )
        art_res = await db.execute(stmt_art)
        art = art_res.scalar_one_or_none()
        g_ver = art.graph_version if art and art.graph_version else (run.graph_version or "")
        g_chk = art.graph_checksum if art and art.graph_checksum else ""
        return PublicationResult(
            status="already_completed",
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            promoted_count=0,
            stale_count=0,
            rejected_count=0,
            outbox_count=0,
            graph_version=g_ver,
            graph_checksum=g_chk,
            completed_at=run.completed_at or utcnow(),
        )

    if run.workflow_state != WorkflowState.PUBLISHING.value:
        raise PublicationConflictError(
            f"Run '{run_id}' is in state '{run.workflow_state}', expected '{WorkflowState.PUBLISHING.value}'"
        )

    # ── Narrative log: Segment C START ────────────────────────────────────
    try:
        rl_c = get_existing_kb_run_log(run_id)
        if rl_c:
            rl_c.section("SEGMENT C — PUBLICATION & MASTER TABLE PROMOTION")
            rl_c.info("Locking staged entities, relationships, and rules for atomic promotion...")
    except Exception as _le:
        logger.debug("[KBRunLog] Segment C start log error: %s", _le)
        rl_c = None

    # Lock staged entities, relationships, rules
    stmt_e = (
        select(KBKnowledgeEntity)
        .where(
            KBKnowledgeEntity.company_code == company_code,
            KBKnowledgeEntity.connection_id == connection_id,
            KBKnowledgeEntity.run_id == run_id,
        )
        .with_for_update()
    )
    res_e = await db.execute(stmt_e)
    entities = res_e.scalars().all()

    stmt_r = (
        select(KBKnowledgeRelationship)
        .where(
            KBKnowledgeRelationship.company_code == company_code,
            KBKnowledgeRelationship.connection_id == connection_id,
            KBKnowledgeRelationship.run_id == run_id,
        )
        .with_for_update()
    )
    res_r = await db.execute(stmt_r)
    relationships = res_r.scalars().all()

    stmt_ru = (
        select(KBKnowledgeRule)
        .where(
            KBKnowledgeRule.company_code == company_code,
            KBKnowledgeRule.connection_id == connection_id,
            KBKnowledgeRule.run_id == run_id,
        )
        .with_for_update()
    )
    res_ru = await db.execute(stmt_ru)
    rules = res_ru.scalars().all()

    all_staged: List[Any] = list(entities) + list(relationships) + list(rules)

    # Verify no row is still pending_clarification or unreviewed/pending_approval
    for item in all_staged:
        gov_st = getattr(item, "governance_state", None)
        app_st = getattr(item, "approval_status", None)
        if gov_st == GovernanceState.PENDING_CLARIFICATION.value:
            try:
                if rl_c:
                    rl_c.section("SEGMENT C — BLOCKED")
                    rl_c.error(f"Staged record '{item.record_key}' is still in pending_clarification state.")
                    rl_c.error("Publication ABORTED — resolve all Gate 2 questions before publishing.")
            except Exception:
                pass
            raise PublicationError(f"Staged record '{item.record_key}' is still in pending_clarification state.")
        if gov_st == GovernanceState.PENDING_APPROVAL.value or app_st == ApprovalStatus.PENDING_REVIEW.value:
            try:
                if rl_c:
                    rl_c.section("SEGMENT C — BLOCKED")
                    rl_c.error(f"Staged record '{item.record_key}' is still pending approval/review.")
                    rl_c.error("Publication ABORTED — complete final review before publishing.")
            except Exception:
                pass
            raise PublicationError(f"Staged record '{item.record_key}' is still pending approval/review.")

    try:
        if rl_c:
            rl_c.contract_audit(audit_orm_rows(entities, relationships, rules))
    except Exception as _le:
        logger.debug("[KBRunLog] Segment C contract audit log error: %s", _le)

    promoted_rows: List[Any] = []
    stale_rows: List[Any] = []
    rejected_count = 0
    quarantined_count = 0
    now = utcnow()

    for staged_list in [entities, relationships, rules]:
        for item in staged_list:
            if not item.record_key:
                continue

            is_approved = (
                item.approval_status == ApprovalStatus.APPROVED.value
                or item.governance_state == GovernanceState.APPROVED.value
            )
            is_rejected = (
                item.approval_status == ApprovalStatus.REJECTED.value
                or item.governance_state == GovernanceState.REJECTED.value
            )

            if is_approved:
                if isinstance(item, KBKnowledgeRule) and not rule_is_review_ready(item):
                    quarantined_count += 1
                    logger.warning(
                        "[PUBLICATION] Quarantined rule %s — accepted validation missing",
                        item.record_key,
                    )
                    continue
                if isinstance(item, KBKnowledgeRule) and item.rule_type == "metric":
                    kind, record = orm_rule_to_dict(item)
                    gaps = missing_required_fields(kind, record)
                elif isinstance(item, KBKnowledgeEntity) and any((
                    item.technical_description,
                    item.business_description,
                    item.description_source,
                )):
                    kind, record = orm_entity_to_dict(item)
                    gaps = missing_required_fields(kind, record)
                else:
                    gaps = _identity_gaps(item)
                if gaps:
                    quarantined_count += 1
                    logger.warning(
                        "[PUBLICATION] Quarantined %s — missing identity fields %s",
                        item.record_key,
                        gaps,
                    )
                    try:
                        if rl_c:
                            rl_c.warning(
                                f"Quarantined '{item.record_key}' (not promoted): missing {', '.join(gaps)}"
                            )
                    except Exception:
                        pass
                    continue

                # Relationships must be sql_safe before publication
                if isinstance(item, KBKnowledgeRelationship):
                    val = safe_json_loads(getattr(item, "validation_json", None), default={}) or {}
                    flags = extract_flags(val)
                    # Legacy rows without flags: require structural+semantic inferred from status
                    if "flags" not in val:
                        status = str(val.get("status") or "").lower()
                        code = str(val.get("finding_code") or "")
                        from knowledge_base.governance.relationship_flags import (
                            flags_for_finding,
                            is_non_overridable,
                        )
                        if is_non_overridable(code, status) or status == "invalid":
                            quarantined_count += 1
                            logger.warning(
                                "[PUBLICATION] Quarantined relationship %s — not sql_safe (%s)",
                                item.record_key,
                                code or status,
                            )
                            continue
                        flags = flags_for_finding(status="accepted", finding_code=code or "inferred", approved=True)
                    if not flags.sql_safe:
                        # Final review should have set approved; recompute once
                        flags.approved = flags.structural_valid and flags.semantic_valid
                        flags.recompute()
                    if not flags.sql_safe:
                        quarantined_count += 1
                        logger.warning(
                            "[PUBLICATION] Quarantined relationship %s — sql_safe=false flags=%s",
                            item.record_key,
                            flags.model_dump(),
                        )
                        try:
                            if rl_c:
                                rl_c.warning(
                                    f"Quarantined '{item.record_key}' (not promoted): sql_safe=false"
                                )
                        except Exception:
                            pass
                        continue

                model_cls = type(item)

                # Lock and demote existing current rows for this record_key
                stmt_curr = (
                    select(model_cls)
                    .where(
                        model_cls.company_code == company_code,
                        model_cls.connection_id == connection_id,
                        model_cls.record_key == item.record_key,
                        model_cls.is_current == 1,
                        model_cls.id != item.id,
                    )
                    .with_for_update()
                )
                curr_res = await db.execute(stmt_curr)
                prior_current_rows = curr_res.scalars().all()

                # Determine max version across all rows for this record_key
                stmt_max_v = select(model_cls.version).where(
                    model_cls.company_code == company_code,
                    model_cls.connection_id == connection_id,
                    model_cls.record_key == item.record_key,
                )
                v_res = await db.execute(stmt_max_v)
                all_versions = v_res.scalars().all()
                max_v = max(all_versions) if all_versions else 0

                for prior_row in prior_current_rows:
                    prior_row.is_current = 0
                    prior_row.approval_status = ApprovalStatus.STALE.value
                    prior_row.governance_state = GovernanceState.STALE.value
                    stale_rows.append(prior_row)

                item.is_current = 1
                item.approval_status = ApprovalStatus.APPROVED.value
                item.governance_state = GovernanceState.APPROVED.value
                if max_v is not None and item.version <= max_v:
                    item.version = max_v + 1
                if getattr(item, "approved_by", None) is None:
                    item.approved_by = actor_id
                if getattr(item, "approved_at", None) is None:
                    item.approved_at = now
                promoted_rows.append(item)

            elif is_rejected:
                item.is_current = 0
                item.approval_status = ApprovalStatus.REJECTED.value
                item.governance_state = GovernanceState.REJECTED.value
                rejected_count += 1

    # Build Graph Projection & Checksum FIRST so graph_version is available
    graph_proj = await build_graph_projection(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )

    # ── Narrative log: promotion results ──────────────────────────────────
    try:
        if rl_c:
            rl_c.banner("Promotion Results")
            # Count by model type
            n_promoted_entities = sum(1 for r in promoted_rows if isinstance(r, KBKnowledgeEntity))
            n_promoted_rels = sum(1 for r in promoted_rows if isinstance(r, KBKnowledgeRelationship))
            n_promoted_rules = sum(1 for r in promoted_rows if isinstance(r, KBKnowledgeRule))
            rl_c.stat("Items promoted to master (APPROVED → is_current=1)", len(promoted_rows))
            rl_c.stat("  Entities promoted", n_promoted_entities)
            rl_c.stat("  Relationships promoted", n_promoted_rels)
            rl_c.stat("  Rules promoted", n_promoted_rules)
            rl_c.stat("Prior items demoted to stale", len(stale_rows))
            rl_c.stat("Items rejected (not published)", rejected_count)
            rl_c.stat("Items quarantined (missing identity fields)", quarantined_count)
            rl_c.blank()
            rl_c.banner("Graph Projection")
            rl_c.stat("Graph version", graph_proj.graph_version)
            rl_c.stat("Graph nodes", len(graph_proj.nodes))
            rl_c.stat("Graph edges", len(graph_proj.edges))
            rl_c.stat("Graph checksum", graph_proj.graph_checksum[:16] + "..." if graph_proj.graph_checksum else "n/a")
    except Exception as _le:
        logger.debug("[KBRunLog] Segment C promotion log error: %s", _le)

    # Enqueue vector outbox entries with complete payload contract
    outbox_count = await enqueue_vector_outbox_for_promoted_rows(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        promoted_rows=promoted_rows,
        stale_rows=stale_rows,
        graph_version=graph_proj.graph_version,
    )

    # ── Narrative log: outbox enqueued ────────────────────────────────────
    try:
        if rl_c:
            rl_c.banner("Vector Outbox")
            rl_c.stat("Outbox entries enqueued for Qdrant upsert", outbox_count)
            rl_c.stat(
                "Outbox entries for stale deletes",
                max(0, outbox_count - len(promoted_rows))
            )
            if outbox_count > 0:
                rl_c.ok("Vector outbox populated — worker will begin Qdrant upsert asynchronously")
            else:
                rl_c.info("No vector outbox entries needed (all records may be no-op)")
    except Exception as _le:
        logger.debug("[KBRunLog] Segment C outbox log error: %s", _le)

    # Persist or update KBPipelineArtifact
    stmt_art = select(KBPipelineArtifact).where(
        KBPipelineArtifact.company_code == company_code,
        KBPipelineArtifact.connection_id == connection_id,
    )
    art_res = await db.execute(stmt_art)
    art = art_res.scalar_one_or_none()

    if art is None:
        art = KBPipelineArtifact(
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            current_gate=None,
            graph_data=safe_json_dumps(graph_proj.to_dict()),
            graph_version=graph_proj.graph_version,
            graph_checksum=graph_proj.graph_checksum,
            record_count=len(promoted_rows),
            rejected_count=rejected_count,
            pipeline_status="success",
            schema_version="2.0",
            created_at=now,
            updated_at=now,
            completed_at=now,
        )
        db.add(art)
    else:
        art.run_id = run_id
        art.current_gate = None
        art.graph_data = safe_json_dumps(graph_proj.to_dict())
        art.graph_version = graph_proj.graph_version
        art.graph_checksum = graph_proj.graph_checksum
        art.record_count = len(promoted_rows)
        art.rejected_count = rejected_count
        art.pipeline_status = "success"
        art.schema_version = "2.0"
        art.completed_at = now
        art.updated_at = now

    # Update KBPipelineRun state to COMPLETED
    run.graph_version = graph_proj.graph_version
    await transition_locked(
        db,
        run,
        target=WorkflowState.COMPLETED,
        clear_gate=True,
    )
    run.completed_at = now

    # Update KBPipelineState
    stmt_pst = select(KBPipelineState).where(
        KBPipelineState.company_code == company_code,
        KBPipelineState.connection_id == connection_id,
    )
    pst_res = await db.execute(stmt_pst)
    pst = pst_res.scalar_one_or_none()

    snapshot_data = safe_json_loads(run.schema_snapshot_json, default=None) if run.schema_snapshot_json else None
    doc_manifest_data = safe_json_loads(run.document_manifest_json, default=None) if run.document_manifest_json else None
    doc_hashes_data = doc_manifest_data.get("doc_hashes") if isinstance(doc_manifest_data, dict) else None
    doc_record_map_data = doc_manifest_data.get("doc_record_map") if isinstance(doc_manifest_data, dict) else None

    rec_counts = {
        "promoted_total": len(promoted_rows),
        "stale_demoted": len(stale_rows),
        "rejected": rejected_count,
        "outbox_enqueued": outbox_count,
        "graph_version": graph_proj.graph_version,
    }

    if pst is None:
        pst = KBPipelineState(
            company_code=company_code,
            connection_id=connection_id,
            snapshot=snapshot_data,
            doc_hashes=doc_hashes_data,
            record_counts=rec_counts,
            doc_record_map=doc_record_map_data,
            updated_at=now,
        )
        db.add(pst)
    else:
        if snapshot_data is not None:
            pst.snapshot = snapshot_data
        if doc_hashes_data is not None:
            pst.doc_hashes = doc_hashes_data
        if doc_record_map_data is not None:
            pst.doc_record_map = doc_record_map_data
        existing_counts = pst.record_counts or {}
        if isinstance(existing_counts, dict):
            updated_c = dict(existing_counts)
            updated_c.update(rec_counts)
            pst.record_counts = updated_c
        else:
            pst.record_counts = rec_counts
        pst.updated_at = now

    await db.flush()

    # Persist NL-SQL readiness contract after relational promote
    try:
        from knowledge_base.governance.readiness_service import (
            compute_connection_readiness,
            persist_connection_readiness,
        )
        readiness = await compute_connection_readiness(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
        )
        stage2 = safe_json_loads(getattr(run, "stage2_output_json", None), default={}) or {}
        has_sop = bool(stage2.get("has_sop", True)) if isinstance(stage2, dict) else True
        unresolved = int(stage2.get("unresolved_ambiguous_joins") or 0) if isinstance(stage2, dict) else 0
        await persist_connection_readiness(
            db,
            company_code=company_code,
            connection_id=connection_id,
            readiness=readiness,
            has_sop=has_sop,
            unresolved_ambiguous_joins=unresolved,
        )
        if rl_c:
            rl_c.banner("NL-SQL readiness contract")
            rl_c.stat("schema_ready", readiness.schema_ready)
            rl_c.stat("analytics_ready", readiness.analytics_ready)
            rl_c.stat("join_ready", readiness.join_ready)
            rl_c.stat("vector_ready", readiness.vector_ready)
            rl_c.stat("nlsql_ready", readiness.nlsql_ready)
            if readiness.blocking_reasons:
                rl_c.warning(f"blocking_reasons={readiness.blocking_reasons}")
    except Exception as _le:
        logger.warning("[PUBLICATION] readiness persist failed: %s", _le)

    # ── Narrative log: Segment C COMPLETE ───────────────────────────────────
    try:
        if rl_c:
            rl_c.section("SEGMENT C COMPLETE — RUN IS NOW COMPLETED")
            rl_c.stat("Run status", "COMPLETED")
            rl_c.stat("Promoted to master", len(promoted_rows))
            rl_c.stat("Outbox entries for Qdrant", outbox_count)
            rl_c.stat("Graph version", graph_proj.graph_version)
            rl_c.ok("Relational promotion complete. Vector upsert will proceed in background.")
    except Exception as _le:
        logger.debug("[KBRunLog] Segment C complete log error: %s", _le)

    return PublicationResult(
        status="success",
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        promoted_count=len(promoted_rows),
        stale_count=len(stale_rows),
        rejected_count=rejected_count,
        outbox_count=outbox_count,
        graph_version=graph_proj.graph_version,
        graph_checksum=graph_proj.graph_checksum,
        completed_at=now,
    )
