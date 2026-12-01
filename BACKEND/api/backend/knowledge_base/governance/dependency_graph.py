"""
In-Memory Dependency Graph for KB Pipeline Segment 2.

Builds a directed graph over record_keys from staged KBKnowledgeRule rows
to determine post-answer recompute scoping.
"""

from collections import deque
from typing import Any, Dict, List, Optional, Set
from sqlalchemy import select, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession

from models import KBHitlQueue, KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule
from knowledge_base.governance.utils import generate_entity_key, safe_json_loads


class DependencyGraph:
    """
    Directed graph over record_keys.
    - forward: dependency_key -> set of dependent record_keys
    - reverse: dependent record_key -> set of dependency_keys
    """

    def __init__(
        self,
        forward: Optional[Dict[str, Set[str]]] = None,
        reverse: Optional[Dict[str, Set[str]]] = None,
    ) -> None:
        self.forward: Dict[str, Set[str]] = forward if forward is not None else {}
        self.reverse: Dict[str, Set[str]] = reverse if reverse is not None else {}

    def add_edge(self, dependency_key: str, dependent_record_key: str) -> None:
        """Add a directed edge from dependency_key to dependent_record_key."""
        if not dependency_key or not dependent_record_key:
            return
        if dependency_key not in self.forward:
            self.forward[dependency_key] = set()
        self.forward[dependency_key].add(dependent_record_key)

        if dependent_record_key not in self.reverse:
            self.reverse[dependent_record_key] = set()
        self.reverse[dependent_record_key].add(dependency_key)

    def descendants(self, changed_keys: Set[str]) -> Set[str]:
        """
        BFS traversal over forward edges.
        Returns changed_keys ∪ all transitive dependents.
        """
        if not changed_keys:
            return set()

        result: Set[str] = set(changed_keys)
        queue: deque[str] = deque(changed_keys)
        visited: Set[str] = set(changed_keys)

        while queue:
            current = queue.popleft()
            dependents = self.forward.get(current, set())
            for dep in dependents:
                if dep not in visited:
                    visited.add(dep)
                    result.add(dep)
                    queue.append(dep)

        return result


async def get_changed_keys_from_answered_queue(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    round: Optional[int] = None,
) -> Set[str]:
    """
    Extracts changed record_key strings from answered queue items in KBHitlQueue.
    If round is provided, filters by round.
    Checks subject_key first, or resolves linked_kind + linked_id.
    """
    stmt = select(KBHitlQueue).where(
        KBHitlQueue.company_code == company_code,
        KBHitlQueue.connection_id == connection_id,
        KBHitlQueue.run_id == run_id,
        or_(KBHitlQueue.answered_at.isnot(None), KBHitlQueue.status == "answered"),
    )
    if round is not None:
        stmt = stmt.where(KBHitlQueue.round == round)
    res = await db.execute(stmt)
    rows = res.scalars().all()

    keys: Set[str] = set()
    rule_ids: List[int] = []
    rel_ids: List[int] = []
    ent_ids: List[int] = []

    for row in rows:
        if row.subject_key:
            keys.add(row.subject_key)
        elif row.linked_kind and row.linked_id:
            if row.linked_kind == "rule":
                rule_ids.append(row.linked_id)
            elif row.linked_kind in ("relationship", "join"):
                rel_ids.append(row.linked_id)
            elif row.linked_kind == "entity":
                ent_ids.append(row.linked_id)

    if rule_ids:
        r_stmt = select(KBKnowledgeRule.record_key).where(KBKnowledgeRule.id.in_(rule_ids))
        r_res = await db.execute(r_stmt)
        keys.update({k for (k,) in r_res.all() if k})

    if rel_ids:
        rel_stmt = select(KBKnowledgeRelationship.record_key).where(KBKnowledgeRelationship.id.in_(rel_ids))
        rel_res = await db.execute(rel_stmt)
        keys.update({k for (k,) in rel_res.all() if k})

    if ent_ids:
        ent_stmt = select(KBKnowledgeEntity.record_key).where(KBKnowledgeEntity.id.in_(ent_ids))
        ent_res = await db.execute(ent_stmt)
        keys.update({k for (k,) in ent_res.all() if k})

    return keys


async def load_dependency_graph(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> DependencyGraph:
    """
    Loads dependencies across staged and approved current KB records:
    - KBKnowledgeEntity (staged or is_current=1)
    - KBKnowledgeRelationship (staged or is_current=1)
    - KBKnowledgeRule (staged or is_current=1)
    Populates forward and reverse edges in DependencyGraph.
    """
    graph = DependencyGraph()

    # 1. Load entities (staged for run OR current approved)
    ent_stmt = select(KBKnowledgeEntity).where(
        KBKnowledgeEntity.company_code == company_code,
        KBKnowledgeEntity.connection_id == connection_id,
        or_(
            and_(
                KBKnowledgeEntity.run_id == run_id,
                or_(KBKnowledgeEntity.approval_status != "rejected", KBKnowledgeEntity.approval_status.is_(None)),
                or_(KBKnowledgeEntity.governance_state != "rejected", KBKnowledgeEntity.governance_state.is_(None)),
            ),
            and_(
                KBKnowledgeEntity.is_current == 1,
                KBKnowledgeEntity.approval_status == "approved",
                KBKnowledgeEntity.governance_state == "approved",
            ),
        ),
    )
    ent_res = await db.execute(ent_stmt)
    entities = ent_res.scalars().all()
    for ent in entities:
        # Table level record_key if entity is table
        if ent.entity_type == "table" and ent.table_name:
            t_key = generate_entity_key("table", ent.table_name)
            if ent.record_key and ent.record_key != t_key:
                graph.add_edge(t_key, ent.record_key)
        elif ent.entity_type == "column" and ent.table_name and ent.column_name:
            c_key = generate_entity_key("column", ent.table_name, ent.column_name)
            t_key = generate_entity_key("table", ent.table_name)
            graph.add_edge(t_key, c_key)
            if ent.record_key and ent.record_key != c_key:
                graph.add_edge(c_key, ent.record_key)

    # 2. Load relationships (staged for run OR current approved)
    rel_stmt = select(KBKnowledgeRelationship).where(
        KBKnowledgeRelationship.company_code == company_code,
        KBKnowledgeRelationship.connection_id == connection_id,
        or_(
            and_(
                KBKnowledgeRelationship.run_id == run_id,
                or_(KBKnowledgeRelationship.approval_status != "rejected", KBKnowledgeRelationship.approval_status.is_(None)),
                or_(KBKnowledgeRelationship.governance_state != "rejected", KBKnowledgeRelationship.governance_state.is_(None)),
            ),
            and_(
                KBKnowledgeRelationship.is_current == 1,
                KBKnowledgeRelationship.approval_status == "approved",
                KBKnowledgeRelationship.governance_state == "approved",
            ),
        ),
    )
    rel_res = await db.execute(rel_stmt)
    relationships = rel_res.scalars().all()
    for rel in relationships:
        if not rel.record_key:
            continue

        # Left endpoint dependency edges
        if rel.left_table:
            graph.add_edge(generate_entity_key("table", rel.left_table), rel.record_key)
            if rel.left_column:
                graph.add_edge(
                    generate_entity_key("column", rel.left_table, rel.left_column),
                    rel.record_key,
                )

        # Right endpoint dependency edges
        if rel.right_table:
            graph.add_edge(generate_entity_key("table", rel.right_table), rel.record_key)
            if rel.right_column:
                graph.add_edge(
                    generate_entity_key("column", rel.right_table, rel.right_column),
                    rel.record_key,
                )

        # Companion predicates / semantics dependencies
        if rel.relationship_semantics_json:
            sem = safe_json_loads(rel.relationship_semantics_json)
            if isinstance(sem, dict):
                dep_cols = sem.get("dependent_columns") or sem.get("companion_columns") or []
                if isinstance(dep_cols, list):
                    for col in dep_cols:
                        if isinstance(col, str) and col:
                            graph.add_edge(col, rel.record_key)

    # 3. Load rules (staged for run OR current approved)
    rule_stmt = select(KBKnowledgeRule).where(
        KBKnowledgeRule.company_code == company_code,
        KBKnowledgeRule.connection_id == connection_id,
        or_(
            and_(
                KBKnowledgeRule.run_id == run_id,
                or_(KBKnowledgeRule.approval_status != "rejected", KBKnowledgeRule.approval_status.is_(None)),
                or_(KBKnowledgeRule.governance_state != "rejected", KBKnowledgeRule.governance_state.is_(None)),
            ),
            and_(
                KBKnowledgeRule.is_current == 1,
                KBKnowledgeRule.approval_status == "approved",
                KBKnowledgeRule.governance_state == "approved",
            ),
        ),
    )
    rule_res = await db.execute(rule_stmt)
    rules = rule_res.scalars().all()
    for rule in rules:
        if not rule.record_key:
            continue

        # Target table / column dependencies
        if rule.target_table:
            graph.add_edge(generate_entity_key("table", rule.target_table), rule.record_key)
            if rule.target_column:
                graph.add_edge(
                    generate_entity_key("column", rule.target_table, rule.target_column),
                    rule.record_key,
                )

        # Explicit dependency keys in JSON (general-purpose)
        if rule.dependency_keys_json:
            deps = safe_json_loads(rule.dependency_keys_json)
            if isinstance(deps, list):
                for dep_key in deps:
                    if isinstance(dep_key, str) and dep_key:
                        graph.add_edge(dep_key, rule.record_key)

        # Domain-specific edges from description JSON:
        # KPI → linked metric record_key (written by _patch_kpi_answer)
        if rule.rule_type == "kpi" and rule.description:
            desc = safe_json_loads(rule.description, default={}) or {}
            linked_metric = desc.get("linked_metric_record_key") if isinstance(desc, dict) else None
            if isinstance(linked_metric, str) and linked_metric:
                graph.add_edge(linked_metric, rule.record_key)

        # derived_logic → referenced_keys (written by _patch_derived_logic_answer)
        if rule.rule_type == "derived_logic" and rule.description:
            desc = safe_json_loads(rule.description, default={}) or {}
            referenced_keys = desc.get("referenced_keys") if isinstance(desc, dict) else None
            if isinstance(referenced_keys, list):
                for ref_key in referenced_keys:
                    if isinstance(ref_key, str) and ref_key:
                        graph.add_edge(ref_key, rule.record_key)

    return graph


async def affected_records(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    changed_keys: Set[str],
    round: Optional[int] = None,
) -> Set[str]:
    """
    Returns changed_keys | graph.descendants(changed_keys).
    If changed_keys is empty, automatically infers changed_keys from answered queue rows.
    """
    if not changed_keys:
        changed_keys = await get_changed_keys_from_answered_queue(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            round=round,
        )

    if not changed_keys:
        return set()

    graph = await load_dependency_graph(
        db,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )
    return changed_keys | graph.descendants(changed_keys)
