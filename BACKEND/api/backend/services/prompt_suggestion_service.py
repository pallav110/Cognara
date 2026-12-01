"""
Prompt Suggestion Service

Generates AI-powered suggestions for:
- technical_prompt  (behavior instructions)
- general_prompt    (system instructions)
- user_persona      (persona based on user role)

Each suggestion is built from a different combination of company context:
  technical  -> company knowledge + company config + DB schema
  general    -> company knowledge + industry
  persona    -> company knowledge + company config + user role
"""

from __future__ import annotations

import json
import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import CompanyConfig, Connection, TableInfo, OrganizationOnboardingProfile
from services.document_context import get_company_context_block
from services.persona_service import get_primary_company_category
from routers.superadmin import _to_company_industry_response

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# DB schema helpers
# ---------------------------------------------------------------------------

async def _get_db_schema_summary(db: AsyncSession, company_code: str) -> str:
    """
    Fetch table names and schema_info for all connections belonging to this company.
    Returns a compact text block suitable for an LLM prompt.
    """
    conn_result = await db.execute(
        select(Connection).where(
            Connection.company_code == company_code,
            Connection.is_deleted == 0,
        )
    )
    connections = conn_result.scalars().all()
    if not connections:
        return ""

    connection_ids = [c.id for c in connections]
    tables_result = await db.execute(
        select(TableInfo).where(TableInfo.connection_id.in_(connection_ids))
    )
    tables = tables_result.scalars().all()
    if not tables:
        return ""

    lines = ["DATABASE SCHEMA SUMMARY:"]
    for t in tables[:30]:  # cap at 30 tables to avoid oversized prompts
        schema = ""
        try:
            schema_data = json.loads(t.schema_info) if t.schema_info else {}
            columns = schema_data.get("columns", [])
            if columns:
                col_names = [c.get("name", "") for c in columns[:10]]
                schema = f"  columns: {', '.join(col_names)}"
        except Exception:
            pass
        desc = f"  desc: {t.description}" if t.description else ""
        lines.append(f"- {t.table_name}{desc}{schema}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Company config helper
# ---------------------------------------------------------------------------

async def _get_company_config_summary(db: AsyncSession, company_code: str, include_summary: bool = False) -> str:
    """
    Return a text block with key company config fields.
    include_summary=True adds the organization description (used only for technical prompt).
    If description is not found, it is simply omitted — the prompt is still generated.
    """
    config_result = await db.execute(
        select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    )
    config = config_result.scalar_one_or_none()
    if not config:
        return ""

    lines = ["COMPANY CONFIGURATION:"]

    if include_summary:
        onboarding_result = await db.execute(
            select(OrganizationOnboardingProfile).where(
                OrganizationOnboardingProfile.company_code == company_code
            )
        )
        onboarding = onboarding_result.scalar_one_or_none()
        if onboarding and onboarding.organization_description:
            lines.append(f"- Company summary: {onboarding.organization_description}")

    if config.general_prompt:
        lines.append(f"- Existing general prompt: {config.general_prompt[:300]}")
    if config.technical_prompt:
        lines.append(f"- Existing technical prompt: {config.technical_prompt[:300]}")

    return "\n".join(lines) if len(lines) > 1 else ""


# ---------------------------------------------------------------------------
# Suggestion generators
# ---------------------------------------------------------------------------

async def suggest_technical_prompt(
    db: AsyncSession,
    company_code: str,
    llm,
) -> str:
    """
    Generate a technical prompt suggestion using:
    - Company knowledge (from Qdrant)
    - Company config (with organization description as summary)
    - DB schema
    """
    company_knowledge = await get_company_context_block(
        db, company_code, query_text="database technical behavior data analysis SQL"
    )
    company_config = await _get_company_config_summary(db, company_code, include_summary=True)
    db_schema = await _get_db_schema_summary(db, company_code)

    context_parts = [p for p in [company_knowledge, company_config, db_schema] if p]
    context = "\n\n".join(context_parts) if context_parts else "No company context available."

    prompt = f"""You are helping an admin configure an AI data assistant for their company.
Based on the company context below, write a concise technical prompt (behavior instructions)
that tells the AI how to behave when querying and analyzing data for this company.

The technical prompt should cover:
- How to approach SQL queries for this company's database
- Any specific tables or data sources to prioritize
- Technical constraints or rules to follow
- Data handling best practices for this company's domain

Keep it practical, specific, and under 300 words.

{context}

Write only the technical prompt text, nothing else."""

    response = await llm.ainvoke(prompt)
    return response.content.strip()


async def suggest_general_prompt(
    db: AsyncSession,
    company_code: str,
    llm,
) -> str:
    """
    Generate a general prompt suggestion using:
    - Company knowledge (CK) from Qdrant
    - Company config (CC) — description, existing prompts
    - Industry understanding derived from primary company category
    - Organization description as company summary
    Word limit: 100-200 words.
    """
    company_knowledge = await get_company_context_block(
        db, company_code, query_text="company overview business goals industry domain context"
    )
    company_config = await _get_company_config_summary(db, company_code)

    # Fetch industry data inside this function
    industry_context = ""
    primary_category = await get_primary_company_category(db, company_code=company_code)
    if primary_category is not None:
        industry_resp = _to_company_industry_response(primary_category)
        industry_name = getattr(industry_resp, "name", None)
        industry_general_prompt = getattr(industry_resp, "general_prompt", None)
        
        if industry_name or industry_general_prompt:
            lines = ["INDUSTRY CONTEXT:"]
            if industry_name:
                lines.append(f"- Industry: {industry_name}")
            if industry_general_prompt:
                lines.append(f"- Industry guidance: {industry_general_prompt[:400]}")
            industry_context = "\n".join(lines)

    context_parts = [p for p in [company_knowledge, company_config, industry_context] if p]
    context = "\n\n".join(context_parts) if context_parts else "No company context available."

    prompt = f"""You are helping an admin configure an AI assistant for their company.
Using the company knowledge, company configuration, and industry context below, first understand
what industry this company operates in and what they do. Then write a general system prompt
(system instructions) that sets the overall behavior, tone, and purpose of the AI for this company.

The general prompt should cover:
- What the AI's role is for this company
- The tone and communication style suited to this industry and company
- The company's domain and business focus
- How to handle questions outside the company's scope

IMPORTANT: Keep it between 100 and 200 words. Do not exceed 200 words under any circumstance.

{context}

Write only the system instruction text, nothing else."""

    response = await llm.ainvoke(prompt)
    return response.content.strip()


async def suggest_user_persona(
    db: AsyncSession,
    company_code: str,
    user_role: str,
    llm,
) -> str:
    """
    Generate a user persona suggestion using:
    - Company knowledge (from Qdrant)
    - Company config
    - The logged in user's role
    """
    company_knowledge = await get_company_context_block(
        db, company_code, query_text=f"user role {user_role} responsibilities workflow"
    )
    company_config = await _get_company_config_summary(db, company_code)

    context_parts = [p for p in [company_knowledge, company_config] if p]
    context = "\n\n".join(context_parts) if context_parts else "No company context available."

    prompt = f"""You are helping an admin configure an AI assistant for their company.
Based on the company context below, write a user persona description for a user with the role: "{user_role}".

The persona should describe:
- Who this user is in the context of this company
- What their main goals and responsibilities are
- What kind of data and insights they typically need
- How the AI should tailor its responses for this user

Keep it specific to the role and the company's domain. Under 200 words.

{context}

Write only the persona description text, nothing else."""

    response = await llm.ainvoke(prompt)
    return response.content.strip()
