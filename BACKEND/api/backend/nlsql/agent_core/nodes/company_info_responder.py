"""Company Info Responder node — handles questions about the user's organization.

Runs when learning_classifier_node sets is_company_query=True.
Generates a response using the company's stored profile data:
- CompanyConfig (title, general_prompt, technical_prompt)
- OrganizationOnboardingProfile (organization_description)
- Admin-approved feedback instructions from Qdrant (feedback_instruction_{company})
- Onboarded company profile + facts from Qdrant (company_info_{company}, via
  onboard_company.retrieval.company_info_retrieval)

Does NOT use general LLM knowledge or database queries — only stored company context
plus admin-verified terminology/rules retrieved by semantic search.
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from models import CompanyConfig, OrganizationOnboardingProfile
from nlsql.agent_core.state import SQLAgentState
from onboard_company.retrieval.company_info_retrieval import (
    get_company_facts,
    get_company_profile,
)
from services.llm_provider import get_llm_lite

# Non-data feedback retrieval lives in the nlsql.non_data_feedback package
# (single owner of the company-knowledge feedback feature). Imported under the
# legacy underscore names so existing references and test patches keep working.
from nlsql.non_data_feedback.retrieval import (
    fetch_approved_company_knowledge as _fetch_approved_company_knowledge,
    format_approved_knowledge_block as _format_approved_knowledge_block,
    parse_connection_id as _parse_connection_id,
)
from nlsql.non_data_feedback.tracing import traceable

_log = logging.getLogger("nlsql.agent_core.nodes.company_info_responder")

_RESPONDER_SYSTEM_PROMPT = """\
You are a helpful assistant answering questions about the user's organization/company.

Your job: provide a brief, accurate response about the company based ONLY on the provided context.

Rules:
1. Use ONLY the provided context — do NOT use your general training knowledge
2. If "Approved Company Knowledge" rules are provided, they are admin-verified and
   take ABSOLUTE PRECEDENCE over generic company descriptions when they answer the question
3. If the context is empty or insufficient, say you don't have information about that aspect
4. Keep responses concise (2-4 sentences)
5. Be professional and friendly
6. Do NOT mention internal systems, databases, vector stores, or technical infrastructure

Context sections (in priority order):
- Approved Company Knowledge: admin-verified terminology and business definitions
- Company Name, General Description, Technical Context, Organization Description

If asked "What is [term]?" and an approved rule defines that term, answer using that rule.
If asked "What does [Company] do?", focus on the General Description and Organization Description.
If asked "Tell me about this organization", provide a brief summary using all available context.
"""


async def company_info_responder_node(state: SQLAgentState) -> dict:
    """Generate a response about the user's organization using stored profile data."""
    query = state.get("query", "")
    company_code = state.get("company_code", "")
    # Access the database session from state or create a new one if needed
    # The state doesn't directly hold db session, so we'll need to handle this in the router
    # For now, we'll return a placeholder that the router will process

    _log.info("[company_info_responder] Processing company query: %r", query[:100])

    # Return empty response — actual lookup happens in router which has db access
    return {
        "final_response": "",  # Will be populated by router
        "query_result": None,
        "eval_errors": [],
        "_company_code": company_code,
        "_query": query,
    }


@traceable(name="company_info.generate_response", run_type="chain")
async def generate_company_info_response(
    db: AsyncSession,
    *,
    company_code: str,
    query: str,
    connection_id: str | int | None = None,
) -> str:
    """Fetch company profile and generate a response using LLM-lite.

    Args:
        db: Database session
        company_code: The company code to look up
        query: The user's original question
        connection_id: Optional connection scope for feedback instruction retrieval

    Returns:
        A natural language response about the company
    """
    conn_id = _parse_connection_id(connection_id)
    _log.info(
        "[company_info_responder] generate START company=%s connection_id=%s query=%r",
        company_code, conn_id, (query or "")[:120],
    )

    approved_instructions = await _fetch_approved_company_knowledge(
        query=query,
        company_code=company_code,
        connection_id=conn_id,
    )
    approved_block = _format_approved_knowledge_block(approved_instructions)
    if approved_block:
        _log.info(
            "[company_info_responder] injecting %d approved rule(s) into prompt company=%s",
            len(approved_instructions), company_code,
        )
    else:
        _log.debug("[company_info_responder] no approved instructions to inject company=%s", company_code)

    try:
        onboarded_profile = await get_company_profile(company_code)
    except Exception as exc:
        _log.warning("[company_info_responder] get_company_profile failed (%s)", exc)
        onboarded_profile = None

    try:
        onboarded_facts = await get_company_facts(company_code, query, limit=6)
    except Exception as exc:
        _log.warning("[company_info_responder] get_company_facts failed (%s)", exc)
        onboarded_facts = []

    # Fetch CompanyConfig
    config_result = await db.execute(
        select(CompanyConfig)
        .options(
            load_only(
                CompanyConfig.id,
                CompanyConfig.company_code,
                CompanyConfig.title,
                CompanyConfig.general_prompt,
                CompanyConfig.technical_prompt,
            )
        )
        .where(CompanyConfig.company_code == company_code)
    )
    config = config_result.scalar_one_or_none()

    # Fetch OrganizationOnboardingProfile
    profile_result = await db.execute(
        select(OrganizationOnboardingProfile)
        .options(
            load_only(
                OrganizationOnboardingProfile.id,
                OrganizationOnboardingProfile.company_code,
                OrganizationOnboardingProfile.organization_description,
            )
        )
        .where(OrganizationOnboardingProfile.company_code == company_code)
    )
    profile = profile_result.scalar_one_or_none()

    # Build context block
    company_name = getattr(config, "title", None) or company_code
    general_prompt = getattr(config, "general_prompt", None) or ""
    technical_prompt = getattr(config, "technical_prompt", None) or ""
    organization_description = getattr(profile, "organization_description", None) or ""

    context_parts: list[str] = []
    if approved_block:
        context_parts.append(approved_block)
    if onboarded_profile:
        context_parts.append(f"Company Profile (onboarded):\n{onboarded_profile}")
    if onboarded_facts:
        facts_block = "\n".join(f"- {fact}" for fact in onboarded_facts)
        context_parts.append(f"Company Facts (onboarded):\n{facts_block}")
    context_parts.append(f"""\
Company Name: {company_name}

General Description:
{general_prompt or "[Not provided]"}

Technical Context:
{technical_prompt or "[Not provided]"}

Organization Description:
{organization_description or "[Not provided]"}
""")
    context_block = "\n\n".join(context_parts)

    # Bail out only when there is genuinely nothing — no config, no onboarding, no approved
    # rules, and no onboarded profile/facts
    if (
        config is None
        and not organization_description
        and not approved_instructions
        and not onboarded_profile
        and not onboarded_facts
    ):
        _log.info(
            "[company_info_responder] no context available company=%s — returning settings hint",
            company_code,
        )
        return (
            f"I don't have detailed information about {company_name} yet. "
            "An admin can add company details in the workspace settings."
        )

    # Generate response using LLM-lite
    user_content = f"User question: {query}\n\nCompany Context:\n{context_block}"
    _log.debug(
        "[company_info_responder] LLM user_content chars=%d approved_rules=%d",
        len(user_content), len(approved_instructions),
    )

    try:
        llm = get_llm_lite()
        messages = [
            {"role": "system", "content": _RESPONDER_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        response = await llm.ainvoke(messages)
        answer = (getattr(response, "content", None) or str(response)).strip()
        if answer:
            _log.info(
                "[company_info_responder] generate DONE company=%s answer_chars=%d "
                "used_approved_rules=%d",
                company_code, len(answer), len(approved_instructions),
            )
            return answer
    except Exception as exc:
        _log.warning("[company_info_responder] LLM call failed (%s) — using fallback", exc)

    # Fallback response if LLM fails — prefer approved rules, then profile text
    if approved_instructions:
        rules = [
            (instr.get("rule_text") or "").strip()
            for instr in approved_instructions
            if (instr.get("rule_text") or "").strip()
        ]
        if rules:
            _log.info(
                "[company_info_responder] LLM fallback using %d approved rule(s) company=%s",
                len(rules), company_code,
            )
            return rules[0]

    if onboarded_profile:
        return onboarded_profile

    parts = []
    if general_prompt:
        parts.append(general_prompt)
    if organization_description:
        parts.append(organization_description)

    if parts:
        return " ".join(parts[:2])  # Return first 2 available pieces

    return f"{company_name} is the connected organization for this workspace."
