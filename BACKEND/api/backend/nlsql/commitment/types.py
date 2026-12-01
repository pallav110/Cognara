"""Pydantic contracts for schema commitment.

These contracts are used by grounding and projected into NLSQLState as
dict/list payloads (the same pattern as ``structured_intent``).

Reuses the KB governance type system (``ColumnSpec``, ``ForeignKeySpec``,
``TypeFamily``, ``canon_ident``) so query-time catalogs do not invent a
second identifier/column/FK model.
"""
from __future__ import annotations

import hashlib
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from knowledge_base.governance.schema_catalog import (
    ColumnSpec,
    ForeignKeySpec,
    TypeFamily,
)
from knowledge_base.governance.utils import canon_ident
from nlsql.commitment.identity import alnum_ident, catalog_ident, match_ident

# Same truncation as planner fingerprints (planner.py).
_SLOT_ID_HASH_LEN = 16

SlotType = Literal["entity", "metric", "dimension", "filter", "time", "display"]
SlotHardness = Literal["hard", "soft"]
SlotSource = Literal[
    "structured_intent",
    "mandatory_filter",
    "hint",
    "glossary",
    "feedback",
    "metric_definition",
    "schema_explorer",
]
SlotStatus = Literal["uncovered", "covered", "blocked"]

CandidateOrigin = Literal[
    "retrieval",
    "table_hint",
    "glossary",
    "feedback_sql",
    "query_token",
    "prior_entity",
    "fk_neighbor",
    "mandatory_join",
    "metric_definition",
    "schema_explorer",
]
CandidateStatus = Literal["candidate", "committed", "pruned"]

CommitReason = Literal[
    "hard_precommit", "coverage", "grow", "mandatory_join", "label_adjunct"
]
PromotionAction = Literal["precommit", "commit", "grow", "demote", "mandatory"]

JoinAuthority = Literal["live_fk", "governed", "approved_sql", "runtime_validated"]
JoinProofSetStatus = Literal["success", "not_needed", "unproved_join"]
CommitmentStatus = Literal["success", "clarify", "abstain", "unproved_join"]
CatalogObjectType = Literal["BASE TABLE", "VIEW"]


def stable_short_hash(text: str) -> str:
    """Deterministic short digest for filter slot ids."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_SLOT_ID_HASH_LEN]


# ── Requirement slots ─────────────────────────────────────────────────────────


class RequirementSlot(BaseModel):
    """A schema obligation the committed table set must cover."""

    slot_id: str = ""
    slot_type: SlotType
    value: str
    normalized: str
    hardness: SlotHardness = "hard"
    source: SlotSource = "structured_intent"
    source_ref: Optional[str] = None
    table_hint: Optional[str] = None
    column_hint: Optional[str] = None
    owner_entity: Optional[str] = None
    aggregation_hint: Optional[str] = None
    binding_authority: Optional[str] = None
    sql_fragment: Optional[str] = None
    requires_join: bool = False
    join_table: Optional[str] = None
    join_condition: Optional[str] = None
    status: SlotStatus = "uncovered"
    covered_by: Optional[str] = None
    covered_column: Optional[str] = None

    @staticmethod
    def make_slot_id(
        slot_type: SlotType,
        normalized: str,
        *,
        table_hint: Optional[str] = None,
        join_table: Optional[str] = None,
        sql_fragment: Optional[str] = None,
    ) -> str:
        """``{slot_type}:{normalized}``, or ``filter:{table}:{hash}`` when SQL is present."""
        norm = (normalized or "").strip().lower()
        if slot_type == "filter" and sql_fragment:
            primary = table_hint or join_table or "unknown"
            return f"filter:{primary}:{stable_short_hash(sql_fragment.strip())}"
        return f"{slot_type}:{norm}"

    @model_validator(mode="after")
    def _ensure_slot_id(self) -> RequirementSlot:
        if not self.slot_id:
            self.slot_id = self.make_slot_id(
                self.slot_type,
                self.normalized,
                table_hint=self.table_hint,
                join_table=self.join_table,
                sql_fragment=self.sql_fragment,
            )
        return self


# ── Candidates ────────────────────────────────────────────────────────────────


class ColumnHit(BaseModel):
    """Column payload already on a retrieval hit (do not drop it)."""

    column: str
    role: str = ""
    datatype: str = ""
    aggregation: str = ""
    is_primary: bool = False
    is_foreign: bool = False
    semantic_label: str = ""


class SchemaCandidate(BaseModel):
    """A recalled table hypothesis. Not a membership grant."""

    table: str
    rrf_score: float = 0.0
    likelihood: Optional[float] = None
    arm_hits: list[str] = Field(default_factory=list)
    phrase_rank: Optional[int] = None
    qdrant_scores: dict[str, float] = Field(default_factory=dict)
    origins: list[CandidateOrigin] = Field(default_factory=list)
    business_purpose: str = ""
    table_type: str = ""
    has_time_columns: bool = False
    has_status_column: bool = False
    primary_key: list[str] = Field(default_factory=list)
    foreign_keys: list[dict[str, Any]] = Field(default_factory=list)
    row_grain: dict[str, Any] = Field(default_factory=dict)
    column_hits: list[ColumnHit] = Field(default_factory=list)
    slots_coverable: list[str] = Field(default_factory=list)
    cover_evidence: dict[str, list[str]] = Field(default_factory=dict)
    entity_type: str = ""
    is_cruft: bool = False
    status: CandidateStatus = "candidate"
    demotion_reason: Optional[str] = None


# ── Commitments ───────────────────────────────────────────────────────────────


class SchemaCommitment(BaseModel):
    """One table in the authoritative committed set."""

    table: str
    covers_slots: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    hard: bool = False
    commit_reason: CommitReason = "coverage"


class PromotionEvent(BaseModel):
    """Append-only trace of commit / grow / demote decisions."""

    table: str
    action: PromotionAction
    reason: str
    slots_closed: list[str] = Field(default_factory=list)


# ── Query-time SchemaCatalog slice ────────────────────────────────────────────


class CatalogIdentity(BaseModel):
    company_code: str
    connection_id: int
    user_id: Optional[int] = None
    dialect: str = "mysql"
    schema_version: str = ""
    rbac_scope_hash: str = ""
    graph_version: str = ""


class CatalogColumn(ColumnSpec):
    """Live column plus optional KB overlay. Same type system as ColumnSpec."""

    role: Optional[str] = None
    aggregation: Optional[str] = None
    semantic_label: Optional[str] = None
    currency_like: Optional[bool] = None
    description: Optional[str] = None
    fingerprint: Optional[dict[str, Any]] = None
    distinct_count: Optional[int] = None
    numeric_range: Optional[list[float]] = None
    numeric_avg: Optional[float] = None
    sample_values: Optional[list[str]] = None


class CatalogTable(BaseModel):
    name: str
    object_type: CatalogObjectType = "BASE TABLE"
    comment: Optional[str] = None
    columns: dict[str, CatalogColumn] = Field(default_factory=dict)
    primary_key: list[str] = Field(default_factory=list)
    unique_keys: list[list[str]] = Field(default_factory=list)

    @model_validator(mode="after")
    def _rekey_columns(self) -> CatalogTable:
        self.columns = {canon_ident(col.name): col for col in self.columns.values()}
        return self

    def get_column(self, col_name: str) -> Optional[CatalogColumn]:
        hit = match_ident(col_name, self.columns)
        if hit is None:
            return None
        return self.columns.get(canon_ident(hit)) or self.columns.get(hit)


class QuerySchemaCatalog(BaseModel):
    """In-memory catalog for the committed slice. No live introspection here."""

    identity: CatalogIdentity
    committed_tables: list[str] = Field(default_factory=list)
    tables: dict[str, CatalogTable] = Field(default_factory=dict)
    foreign_keys: list[ForeignKeySpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _rekey_tables(self) -> QuerySchemaCatalog:
        self.tables = {
            catalog_ident(tbl.name): tbl for tbl in self.tables.values()
        }
        return self

    def get_table(self, table_name: str) -> Optional[CatalogTable]:
        key = catalog_ident(table_name)
        found = self.tables.get(key) or self.tables.get(canon_ident(table_name))
        if found is not None:
            return found
        want = alnum_ident(table_name)
        if not want:
            return None
        matches = [
            tbl for tbl in self.tables.values() if alnum_ident(tbl.name) == want
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def has_table(self, table_name: str) -> bool:
        return self.get_table(table_name) is not None

    def get_column(self, table_name: str, column_name: str) -> Optional[CatalogColumn]:
        tbl = self.get_table(table_name)
        if tbl is None:
            return None
        return tbl.get_column(column_name)

    def require_column(self, table_name: str, column_name: str) -> CatalogColumn:
        tbl = self.get_table(table_name)
        if tbl is None:
            raise KeyError(f"Table '{table_name}' does not exist in schema catalog")
        col = tbl.get_column(column_name)
        if col is None:
            raise KeyError(
                f"Column '{column_name}' does not exist in catalog table '{table_name}'"
            )
        return col

    def fks_involving(self, table: str) -> list[ForeignKeySpec]:
        key = catalog_ident(table)
        return [
            fk
            for fk in self.foreign_keys
            if catalog_ident(fk.left_table) == key
            or catalog_ident(fk.right_table) == key
        ]

    def render_ddl(self, tables: list[str]) -> str:
        """Prompt projection only. Identifiers quoted like the ingestion catalog."""
        matching: list[CatalogTable] = []
        seen: set[str] = set()
        for name in tables:
            tbl = self.get_table(name)
            key = catalog_ident(name)
            if tbl is None or key in seen:
                continue
            seen.add(key)
            matching.append(tbl)
        return _render_catalog_ddl(matching)


def _render_catalog_ddl(specs: list[CatalogTable]) -> str:
    ddl_lines: list[str] = []
    for t_spec in specs:
        ddl_lines.append(f"CREATE TABLE `{t_spec.name}` (")
        col_defs: list[str] = []
        pks = list(t_spec.primary_key)
        for c_spec in t_spec.columns.values():
            null_str = "" if c_spec.nullable else " NOT NULL"
            col_defs.append(f"  `{c_spec.name}` {c_spec.data_type}{null_str}")
            if c_spec.is_primary_key and c_spec.name not in pks:
                pks.append(c_spec.name)
        if pks:
            col_defs.append(f"  PRIMARY KEY ({', '.join(f'`{c}`' for c in pks)})")
        ddl_lines.append(",\n".join(col_defs))
        ddl_lines.append(");\n")
    return "\n".join(ddl_lines)


# ── Join proofs ───────────────────────────────────────────────────────────────


class JoinPredicate(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str


class JoinEdge(BaseModel):
    edge_id: str
    left_table: str
    right_table: str
    left_columns: list[str]
    right_columns: list[str]
    join_sql: str
    join_type: str = "INNER"
    authority: JoinAuthority
    edge_type: str = "FK"
    graph_version: str = ""
    companion_predicates: list[str] = Field(default_factory=list)
    cardinality: Optional[str] = None
    validated_against_catalog: bool = False


class JoinProof(BaseModel):
    proof_id: str
    left_table: str
    right_table: str
    predicates: list[JoinPredicate] = Field(default_factory=list)
    join_sql: str
    join_type: str = "INNER"
    authority: JoinAuthority
    edge_id: str
    schema_version: str = ""
    graph_version: str = ""
    companion_predicates: list[str] = Field(default_factory=list)
    bridge: bool = False
    bridge_reason: Optional[str] = None
    authorized: bool = False


class JoinProofSet(BaseModel):
    status: JoinProofSetStatus
    proofs: list[JoinProof] = Field(default_factory=list)


__all__ = [
    "CatalogColumn",
    "CatalogIdentity",
    "CatalogObjectType",
    "CatalogTable",
    "CandidateOrigin",
    "CandidateStatus",
    "ColumnHit",
    "ColumnSpec",
    "CommitReason",
    "CommitmentStatus",
    "ForeignKeySpec",
    "JoinAuthority",
    "JoinEdge",
    "JoinPredicate",
    "JoinProof",
    "JoinProofSet",
    "JoinProofSetStatus",
    "PromotionAction",
    "PromotionEvent",
    "QuerySchemaCatalog",
    "RequirementSlot",
    "SchemaCandidate",
    "SchemaCommitment",
    "SlotHardness",
    "SlotSource",
    "SlotStatus",
    "SlotType",
    "TypeFamily",
    "canon_ident",
    "stable_short_hash",
]
