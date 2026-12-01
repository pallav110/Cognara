"""Orchestrate pre-relatedness → relatedness → MetaKB ensure for connection groups."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models import (
    Company,
    CompanyConfig,
    Connection,
    ConnectionGroup,
    ConnectionGroupJoinEdge,
    ConnectionGroupMember,
    OrganizationOnboardingProfile,
    UserDepartmentAssignment,
)
from services.connection_groups.metakb_ensure import ensure_group_metakb, statuses_to_dict
from services.connection_groups.pre_relatedness import CompanyContext, score_pre_relatedness
from services.connection_groups.relatedness import (
    T_LOW,
    SchemaField,
    load_schema_fields,
    score_manual_pair,
    score_relatedness,
)

logger = logging.getLogger(__name__)


async def _load_company_context(
    db: AsyncSession,
    *,
    company_code: Optional[str],
    owner_user_ids: Sequence[int],
) -> Optional[CompanyContext]:
    code = str(company_code or "").strip()
    if not code:
        return None

    company = (
        await db.execute(select(Company).where(Company.code == code))
    ).scalar_one_or_none()
    config = (
        await db.execute(select(CompanyConfig).where(CompanyConfig.company_code == code))
    ).scalar_one_or_none()
    onboarding = (
        await db.execute(
            select(OrganizationOnboardingProfile).where(
                OrganizationOnboardingProfile.company_code == code
            )
        )
    ).scalar_one_or_none()

    dept_ids: List[int] = []
    if owner_user_ids:
        rows = (
            await db.execute(
                select(UserDepartmentAssignment.department_id).where(
                    UserDepartmentAssignment.company_code == code,
                    UserDepartmentAssignment.user_id.in_(list(owner_user_ids)),
                )
            )
        ).scalars().all()
        dept_ids = [int(d) for d in rows if d is not None]

    return CompanyContext(
        company_code=code,
        company_name=getattr(company, "name", None) if company else None,
        industry_name=getattr(config, "industry_name", None) if config else None,
        website=getattr(config, "website", None) if config else None,
        organization_description=(
            getattr(onboarding, "organization_description", None) if onboarding else None
        ),
        owner_department_ids=dept_ids,
    )


def _edge_to_model(group_id: int, candidate, *, method: str, status: str) -> ConnectionGroupJoinEdge:
    return ConnectionGroupJoinEdge(
        group_id=group_id,
        from_connection_id=candidate.from_connection_id,
        from_table=candidate.from_table,
        from_field=candidate.from_field,
        to_connection_id=candidate.to_connection_id,
        to_table=candidate.to_table,
        to_field=candidate.to_field,
        direction=candidate.direction,
        confidence=float(candidate.confidence),
        method=method,
        status=status,
        evidence_json=json.dumps(candidate.evidence or {}),
    )


async def _replace_auto_edges(
    db: AsyncSession,
    group: ConnectionGroup,
    candidates,
    *,
    status: str,
) -> None:
    # Drop previous auto/proposed edges; keep user_confirmed / rejected / manual history lightly
    existing = (
        await db.execute(
            select(ConnectionGroupJoinEdge).where(
                ConnectionGroupJoinEdge.group_id == group.id,
                ConnectionGroupJoinEdge.method == "auto",
                ConnectionGroupJoinEdge.status.in_(["proposed", "auto_approved", "stale"]),
            )
        )
    ).scalars().all()
    for row in existing:
        await db.delete(row)

    for cand in candidates:
        db.add(_edge_to_model(group.id, cand, method="auto", status=status))


def _is_document(connection: Optional[Connection]) -> bool:
    return str(getattr(connection, "type", "") or "").lower() == "document"


def apply_member_metakb_readiness(members, mkb) -> None:
    """Set each member from its own MetaKB status.

    A group-level boolean used to overwrite every member, so one pending
    catalog made a ready member look blocked (and a document member look
    like it needed MetaKB). Documents do not use MetaKB.
    """
    ready_map = {
        int(status.connection_id): bool(status.metadata_ready)
        for status in (getattr(mkb, "members", None) or [])
        if getattr(status, "connection_id", None) is not None
    }
    for member in members:
        connection = getattr(member, "connection", None)
        if _is_document(connection):
            member.member_status = "active"
            continue
        try:
            connection_id = int(member.connection_id)
        except (TypeError, ValueError):
            member.member_status = "pending_metakb"
            continue
        member.member_status = "active" if ready_map.get(connection_id) else "pending_metakb"


async def evaluate_group(
    db: AsyncSession,
    group: ConnectionGroup,
    *,
    skip_metakb: bool = False,
) -> Dict[str, Any]:
    """Evaluate data members (Stage 1–3); document connectors are always active
    members — their readiness is ingest status, not joinability or MetaKB."""
    report = await _evaluate_data_members(db, group, skip_metakb=skip_metakb)
    members = (
        await db.execute(
            select(ConnectionGroupMember)
            .where(ConnectionGroupMember.group_id == group.id)
            .options(selectinload(ConnectionGroupMember.connection))
        )
    ).scalars().all()
    doc_members = [m for m in members if _is_document(m.connection)]
    for m in doc_members:
        m.member_status = "active"
    if doc_members:
        report["document_members"] = [int(m.connection_id) for m in doc_members]
    await db.flush()
    return report


async def _evaluate_data_members(
    db: AsyncSession,
    group: ConnectionGroup,
    *,
    skip_metakb: bool = False,
) -> Dict[str, Any]:
    result = await db.execute(
        select(ConnectionGroup)
        .where(ConnectionGroup.id == group.id)
        .options(
            selectinload(ConnectionGroup.members).selectinload(ConnectionGroupMember.connection),
            selectinload(ConnectionGroup.join_edges),
        )
    )
    group = result.scalar_one()

    live = [
        m.connection
        for m in group.members
        if m.connection is not None and int(getattr(m.connection, "is_deleted", 0) or 0) == 0
    ]
    connections = [c for c in live if not _is_document(c)]

    report: Dict[str, Any] = {
        "stages": {},
        "tier": None,
        "message": None,
    }

    if len(connections) < 1:
        if live:
            group.status = "active"
            report.update(tier="pass", message="Document-only group")
        else:
            group.status = "draft"
            report["message"] = "No members"
        group.last_report_json = json.dumps(report)
        await db.flush()
        return report

    if len(connections) == 1:
        # Single member: the relatedness gate does not apply. Report it as
        # skipped, not as a perfect score -- a hard-coded 100.0 was surfaced
        # in the UI and the API as "pre 100 · relatedness 100", which read as
        # "this group passed the relatedness check with perfect confidence".
        group.pre_score = None
        group.relatedness_score = None
        report["stages"]["pre_relatedness"] = {
            "passed": True,
            "score": None,
            "applicable": False,
            "reason": "single_member",
        }
        report["stages"]["relatedness"] = {
            "tier": "not_applicable",
            "score": None,
            "applicable": False,
            "reason": "single_member",
        }
        report["tier"] = "pass"
        if skip_metakb:
            group.status = "active"
            group.last_report_json = json.dumps(report)
            await db.flush()
            return report
        mkb = await ensure_group_metakb(db, connections)
        report["stages"]["metakb"] = statuses_to_dict(mkb)
        group.status = "active" if mkb.all_ready else "pending_metakb"
        apply_member_metakb_readiness(group.members, mkb)
        group.last_report_json = json.dumps(report)
        await db.flush()
        return report

    company_code = group.company_code or next(
        (str(c.company_code) for c in connections if c.company_code),
        None,
    )
    company_ctx = await _load_company_context(
        db,
        company_code=company_code,
        owner_user_ids=[int(c.user_id) for c in connections],
    )

    group.status = "pending_relatedness"
    await db.flush()

    # --- Stage 1 ---
    pre = score_pre_relatedness(connections, company_ctx=company_ctx)
    group.pre_score = float(pre.score)
    report["stages"]["pre_relatedness"] = {
        "passed": pre.passed,
        "score": pre.score,
        "vetoes": pre.vetoes,
        "signals": pre.signals,
        "message": pre.message,
    }
    if not pre.passed:
        group.status = "rejected"
        report["tier"] = "reject"
        report["message"] = pre.message
        group.last_report_json = json.dumps(report)
        for m in group.members:
            m.member_status = "rejected"
        await db.flush()
        return report

    # --- Stage 2 ---
    rel = await score_relatedness(db, connections)
    group.relatedness_score = float(rel.score)
    report["stages"]["relatedness"] = {
        "tier": rel.tier,
        "score": rel.score,
        "vetoes": rel.vetoes,
        "signals": rel.signals,
        "message": rel.message,
        "candidates": [
            {
                "from_connection_id": c.from_connection_id,
                "from_table": c.from_table,
                "from_field": c.from_field,
                "to_connection_id": c.to_connection_id,
                "to_table": c.to_table,
                "to_field": c.to_field,
                "direction": c.direction,
                "confidence": c.confidence,
                "name_similarity": c.name_similarity,
                "type_compatible": c.type_compatible,
                "evidence": c.evidence,
            }
            for c in rel.candidates
        ],
    }

    if rel.tier == "reject":
        group.status = "rejected"
        report["tier"] = "reject"
        report["message"] = rel.message
        await _replace_auto_edges(db, group, rel.candidates, status="proposed")
        for m in group.members:
            m.member_status = "rejected"
        group.last_report_json = json.dumps(report)
        await db.flush()
        return report

    if rel.tier == "ambiguous":
        group.status = "pending_confirm"
        report["tier"] = "ambiguous"
        report["message"] = rel.message
        await _replace_auto_edges(db, group, rel.candidates, status="proposed")
        for m in group.members:
            m.member_status = "pending"
        group.last_report_json = json.dumps(report)
        await db.flush()
        return report

    # pass
    await _replace_auto_edges(db, group, rel.candidates, status="auto_approved")
    report["tier"] = "pass"
    report["message"] = rel.message

    if skip_metakb:
        group.status = "active"
        for m in group.members:
            m.member_status = "active"
        group.last_report_json = json.dumps(report)
        await db.flush()
        return report

    # --- Stage 3 ---
    mkb = await ensure_group_metakb(db, connections)
    report["stages"]["metakb"] = statuses_to_dict(mkb)
    group.status = "active" if mkb.all_ready else "pending_metakb"
    apply_member_metakb_readiness(group.members, mkb)

    group.last_report_json = json.dumps(report)
    await db.flush()
    return report


async def confirm_edge(db: AsyncSession, group: ConnectionGroup, edge_id: int) -> ConnectionGroupJoinEdge:
    edge = (
        await db.execute(
            select(ConnectionGroupJoinEdge).where(
                ConnectionGroupJoinEdge.id == edge_id,
                ConnectionGroupJoinEdge.group_id == group.id,
            )
        )
    ).scalar_one_or_none()
    if edge is None:
        raise ValueError("Join edge not found")
    edge.status = "user_confirmed"
    edge.method = edge.method or "auto"
    await db.flush()

    # If at least one confirmed/auto_approved edge exists linking members, advance
    approved = (
        await db.execute(
            select(ConnectionGroupJoinEdge).where(
                ConnectionGroupJoinEdge.group_id == group.id,
                ConnectionGroupJoinEdge.status.in_(["auto_approved", "user_confirmed"]),
            )
        )
    ).scalars().all()
    if approved:
        # Reject remaining proposed
        proposed = (
            await db.execute(
                select(ConnectionGroupJoinEdge).where(
                    ConnectionGroupJoinEdge.group_id == group.id,
                    ConnectionGroupJoinEdge.status == "proposed",
                )
            )
        ).scalars().all()
        for p in proposed:
            if p.id != edge.id:
                p.status = "rejected"

        members = (
            await db.execute(
                select(ConnectionGroupMember)
                .where(ConnectionGroupMember.group_id == group.id)
                .options(selectinload(ConnectionGroupMember.connection))
            )
        ).scalars().all()
        connections = [m.connection for m in members if m.connection is not None]
        mkb = await ensure_group_metakb(db, connections)
        report = {}
        if group.last_report_json:
            try:
                report = json.loads(group.last_report_json)
            except json.JSONDecodeError:
                report = {}
        report["stages"] = report.get("stages") or {}
        report["stages"]["metakb"] = statuses_to_dict(mkb)
        report["tier"] = "pass"
        report["message"] = "Join edge confirmed by user"
        group.relatedness_score = max(float(group.relatedness_score or 0), float(edge.confidence or 0))
        group.status = "active" if mkb.all_ready else "pending_metakb"
        apply_member_metakb_readiness(members, mkb)
        group.last_report_json = json.dumps(report)
        await db.flush()
    return edge


async def reject_edge(db: AsyncSession, group: ConnectionGroup, edge_id: int) -> ConnectionGroupJoinEdge:
    edge = (
        await db.execute(
            select(ConnectionGroupJoinEdge).where(
                ConnectionGroupJoinEdge.id == edge_id,
                ConnectionGroupJoinEdge.group_id == group.id,
            )
        )
    ).scalar_one_or_none()
    if edge is None:
        raise ValueError("Join edge not found")
    edge.status = "rejected"
    await db.flush()

    remaining = (
        await db.execute(
            select(ConnectionGroupJoinEdge).where(
                ConnectionGroupJoinEdge.group_id == group.id,
                ConnectionGroupJoinEdge.status.in_(
                    ["proposed", "auto_approved", "user_confirmed"]
                ),
            )
        )
    ).scalars().all()
    if not remaining:
        group.status = "rejected"
        for m in (
            await db.execute(
                select(ConnectionGroupMember).where(ConnectionGroupMember.group_id == group.id)
            )
        ).scalars().all():
            m.member_status = "rejected"
        await db.flush()
    return edge


async def add_manual_edge(
    db: AsyncSession,
    group: ConnectionGroup,
    *,
    from_connection_id: int,
    from_table: str,
    from_field: str,
    to_connection_id: int,
    to_table: str,
    to_field: str,
) -> ConnectionGroupJoinEdge:
    members = (
        await db.execute(
            select(ConnectionGroupMember)
            .where(ConnectionGroupMember.group_id == group.id)
            .options(selectinload(ConnectionGroupMember.connection))
        )
    ).scalars().all()
    conn_map = {int(m.connection_id): m.connection for m in members if m.connection is not None}
    if from_connection_id not in conn_map or to_connection_id not in conn_map:
        raise ValueError("Both connections must be members of the group")

    from_fields = await load_schema_fields(db, conn_map[from_connection_id])
    to_fields = await load_schema_fields(db, conn_map[to_connection_id])

    def find(fields, table, field) -> SchemaField:
        t = table.lower()
        f = field.lower()
        for row in fields:
            if row.table.lower() == t and row.field.lower() == f:
                return row
        # Allow manual even if schema missing the column yet
        return SchemaField(
            connection_id=0,
            table=table,
            field=field,
            base_type="unknown",
            is_pk=field.lower() in {"id", "_id"},
            source="manual",
        )

    frm = find(from_fields, from_table, from_field)
    frm.connection_id = from_connection_id
    to = find(to_fields, to_table, to_field)
    to.connection_id = to_connection_id

    candidate = score_manual_pair(frm, to)
    status = "user_confirmed" if candidate.confidence >= T_LOW else "proposed"
    edge = _edge_to_model(group.id, candidate, method="manual", status=status)
    if candidate.confidence < T_LOW:
        evidence = dict(candidate.evidence or {})
        evidence["warning"] = (
            "Declared join key has weak metadata similarity — are you sure these match?"
        )
        edge.evidence_json = json.dumps(evidence)
        edge.status = "user_confirmed"  # user explicitly declared; warn but accept
    db.add(edge)
    await db.flush()

    connections = list(conn_map.values())
    mkb = await ensure_group_metakb(db, connections)
    report: Dict[str, Any] = {}
    if group.last_report_json:
        try:
            report = json.loads(group.last_report_json)
        except json.JSONDecodeError:
            report = {}
    report["stages"] = report.get("stages") or {}
    report["stages"]["metakb"] = statuses_to_dict(mkb)
    report["tier"] = "pass"
    report["message"] = "Manual join key accepted"
    group.status = "active" if mkb.all_ready else "pending_metakb"
    group.relatedness_score = max(float(group.relatedness_score or 0), float(candidate.confidence))
    apply_member_metakb_readiness(members, mkb)
    group.last_report_json = json.dumps(report)
    await db.flush()
    return edge
