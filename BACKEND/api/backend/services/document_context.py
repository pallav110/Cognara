"""
Company document vector ingestion + smart query-relevant context injection via Qdrant.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from urllib.parse import urlparse
from pathlib import Path
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession
from config.database import db_manager
from config.settings import (
    AI_MAX_COMPANY_CONTEXT_CHARS,
    AI_MAX_ONBOARDING_CONTEXT_CHARS,
    AI_MAX_VECTOR_CONTEXT_CHARS,
    AI_VECTOR_CONTEXT_TOP_K,
)

from models import CompanyConfig, CompanyConfigDocument, OrganizationOnboardingProfile
# Import our new vector DB service
from services.vector_db import (
    process_and_store_file,
    search_context,
    delete_company_documents,
    has_company_vectors,
)
from services.large_db_planning import truncate_with_notice

logger = logging.getLogger(__name__)

STATUS_NONE = "none"
STATUS_PENDING = "pending"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_UNSUPPORTED = "unsupported"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def init_company_doc_collection() -> None:
    """Compatibility no-op."""
    return


def _extension_from_url(file_url: str) -> str:
    path = urlparse(file_url).path
    return Path(path).suffix.lower()


async def _download_file_bytes(file_url: str) -> bytes:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        response = await client.get(file_url)
        response.raise_for_status()
        return response.content


async def refresh_company_context_from_url(
    db: AsyncSession,
    company_config: CompanyConfig,
) -> str:
    """
    Download uploaded company document and vectorize into Qdrant.
    """
    if not company_config.config_file_url:
        company_config.config_file_context = None
        company_config.config_file_context_status = STATUS_NONE
        company_config.config_file_context_error = None
        company_config.config_file_context_updated_at = _now_utc()
        return STATUS_NONE

    company_config.config_file_context_status = STATUS_PENDING
    company_config.config_file_context_error = None
    company_config.config_file_context_updated_at = _now_utc()

    try:
        filename = urlparse(company_config.config_file_url).path.split('/')[-1]
        if not filename:
            filename = "company_config_document"
            
        file_bytes = await _download_file_bytes(company_config.config_file_url)
        
        # Run Qdrant Vector Pipeline in thread to avoid blocking loop
        await asyncio.to_thread(
            process_and_store_file, 
            company_config.company_code, 
            filename, 
            file_bytes,
            source_ref=f"company_config:{company_config.company_code}",
        )

        company_config.config_file_context = "[VECTORIZED IN QDRANT]"
        company_config.config_file_context_status = STATUS_READY
        company_config.config_file_context_error = None
        company_config.config_file_context_updated_at = _now_utc()
        return STATUS_READY

    except Exception as exc:
        msg = str(exc)
        company_config.config_file_context = None
        company_config.config_file_context_status = STATUS_FAILED
        company_config.config_file_context_error = msg[:1000]
        company_config.config_file_context_updated_at = _now_utc()
        return STATUS_FAILED


async def refresh_company_document_context_from_url(
    db: AsyncSession,
    company_document: CompanyConfigDocument,
) -> str:
    """
    Download a company document row and vectorize into Qdrant.
    """
    if not company_document.file_url:
        company_document.context = None
        company_document.context_status = STATUS_NONE
        company_document.context_error = None
        company_document.context_updated_at = _now_utc()
        return STATUS_NONE

    company_document.context_status = STATUS_PENDING
    company_document.context_error = None
    company_document.context_updated_at = _now_utc()

    try:
        filename = company_document.file_name or urlparse(company_document.file_url).path.split('/')[-1]
        if not filename:
            filename = f"document_{company_document.id}"
            
        file_bytes = await _download_file_bytes(company_document.file_url)
        
        # Run Vector DB pipeline
        await asyncio.to_thread(
            process_and_store_file, 
            company_document.company_code, 
            filename, 
            file_bytes,
            source_ref=f"document:{company_document.id}",
            file_key=company_document.file_key,
            document_id=company_document.id,
        )

        company_document.context = "[VECTORIZED IN QDRANT]"
        company_document.context_status = STATUS_READY
        company_document.context_error = None
        company_document.context_updated_at = _now_utc()
        return STATUS_READY

    except Exception as exc:
        msg = str(exc)
        company_document.context = None
        company_document.context_status = STATUS_FAILED
        company_document.context_error = msg[:1000]
        company_document.context_updated_at = _now_utc()
        return STATUS_FAILED

async def background_vectorize_document(document_id: int):
    """
    Isolated wrapper for background task to prevent session leaks.
    """
    async with db_manager.SessionLocal() as db:
        try:
            result = await db.execute(select(CompanyConfigDocument).where(CompanyConfigDocument.id == document_id))
            doc = result.scalar_one_or_none()
            if doc:
                await refresh_company_document_context_from_url(db, doc)
                await db.commit()
        except Exception as e:
            logger.error(f"Background vectorization failed for doc {document_id}: {e}")

async def _load_db_rows(
    db: AsyncSession,
    company_code: str,
) -> tuple[Optional[object], list, Optional[object]]:
    """
    Load CompanyConfig, CompanyConfigDocuments, and OnboardingProfile.
    Refreshes pending docs in-place.
    """
    result = await db.execute(
        select(CompanyConfig)
        .options(
            load_only(
                CompanyConfig.id,
                CompanyConfig.company_code,
                CompanyConfig.config_file_url,
                CompanyConfig.config_file_context,
                CompanyConfig.config_file_context_status,
                CompanyConfig.config_file_context_error,
                CompanyConfig.config_file_context_updated_at,
            )
        )
        .where(CompanyConfig.company_code == company_code)
    )
    config = result.scalar_one_or_none()

    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .options(
            load_only(
                CompanyConfigDocument.id,
                CompanyConfigDocument.company_code,
                CompanyConfigDocument.file_name,
                CompanyConfigDocument.file_url,
                CompanyConfigDocument.file_key,
                CompanyConfigDocument.context,
                CompanyConfigDocument.context_status,
                CompanyConfigDocument.context_error,
                CompanyConfigDocument.context_updated_at,
                CompanyConfigDocument.created_at,
            )
        )
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(CompanyConfigDocument.created_at.asc(), CompanyConfigDocument.id.asc())
    )
    documents = docs_result.scalars().all()

    onboarding_result = await db.execute(
        select(OrganizationOnboardingProfile)
        .options(
            load_only(
                OrganizationOnboardingProfile.id,
                OrganizationOnboardingProfile.company_code,
                OrganizationOnboardingProfile.organization_description,
            )
        )
        .where(
            OrganizationOnboardingProfile.company_code == company_code
        )
    )
    onboarding = onboarding_result.scalar_one_or_none()

    mutated = False
    vectors_present = await asyncio.to_thread(has_company_vectors, company_code)
    force_reindex = not vectors_present

    if force_reindex:
        logger.warning(
            "No local vectors found for company=%s despite DB document status. Triggering self-heal reindex.",
            company_code,
        )

    for doc in documents:
        status = (doc.context_status or STATUS_NONE).lower()
        text_context = (doc.context or "").strip()
        if doc.file_url and (
            force_reindex
            or status in {STATUS_NONE, STATUS_FAILED, STATUS_PENDING}
            or not text_context
        ):
            await refresh_company_document_context_from_url(db, doc)
            mutated = True

    # Fallback for single file field
    has_doc_text = any((d.context or "").strip() for d in documents)
    if not has_doc_text and config:
        status = (config.config_file_context_status or STATUS_NONE).lower()
        text_context = (config.config_file_context or "").strip()
        if config.config_file_url and (
            force_reindex
            or status in {STATUS_NONE, STATUS_FAILED, STATUS_PENDING}
            or not text_context
        ):
            await refresh_company_context_from_url(db, config)
            await db.refresh(config)
            mutated = True

    if mutated:
        await db.commit()

    return config, list(documents), onboarding


async def ensure_company_context_vectors(company_code: Optional[str]) -> None:
    """
    Login-time/prewarm hook to ensure local Qdrant has vectors for a company.
    Uses an isolated DB session for safe background execution.
    """
    if not company_code:
        return

    try:
        if await asyncio.to_thread(has_company_vectors, company_code):
            return
    except Exception as exc:
        logger.warning("Vector presence check failed for %s: %s", company_code, exc)

    async with db_manager.SessionLocal() as db:
        try:
            await _load_db_rows(db, company_code)
        except Exception as exc:
            logger.error("Company context prewarm failed for %s: %s", company_code, exc)


async def get_raw_document_text(
    db: AsyncSession,
    company_code: Optional[str],
) -> str:
    """
    Return onboarding profile details.
    Documents are no longer extracted raw — they are purely in the vector DB.
    """
    if not company_code:
        return ""
    try:
        result = await db.execute(
            select(OrganizationOnboardingProfile)
            .options(
                load_only(
                    OrganizationOnboardingProfile.id,
                    OrganizationOnboardingProfile.organization_description,
                )
            )
            .where(OrganizationOnboardingProfile.company_code == company_code)
        )
        onboarding = result.scalar_one_or_none()
        if onboarding:
            return (getattr(onboarding, "organization_description", None) or "").strip()
        return ""
    except Exception as exc:
        logger.error("Failed to load raw document text for %s: %s", company_code, exc)
        return ""


async def get_company_context_block(
    db: AsyncSession,
    company_code: Optional[str],
    query_text: Optional[str] = None,
) -> str:
    """
    Retrieve semantic context from Qdrant vector database using the user's query_text.
    Includes onboarding description as a standard header.
    """
    if not company_code:
        return ""

    try:
        config, documents, onboarding = await _load_db_rows(db, company_code)
        
        onboarding_desc = ""
        if onboarding:
            desc = (getattr(onboarding, "organization_description", None) or "").strip()
            if desc:
                onboarding_desc = (
                    "--- COMPANY ONBOARDING CONTEXT ---\n"
                    f"{truncate_with_notice(desc, max_chars=AI_MAX_ONBOARDING_CONTEXT_CHARS, label='company onboarding context')}\n"
                    "----------------------------------\n"
                )

        snippet = ""
        if query_text and query_text.strip():
            # Run Qdrant search
            snippet = await asyncio.to_thread(
                search_context,
                company_code,
                query_text.strip(),
                top_k=AI_VECTOR_CONTEXT_TOP_K,
            )
            snippet = truncate_with_notice(
                snippet,
                max_chars=AI_MAX_VECTOR_CONTEXT_CHARS,
                label="retrieved company document context",
            )
            
        if not snippet and not onboarding_desc:
            return ""

        combined = (
            "\nCOMPANY DOCUMENT CONTEXT (relevant excerpts explicitly retrieved for this query):\n"
            f"{onboarding_desc}"
            f"{snippet}\n\n"
            "Use this as supplemental guidance. Always verify schema via tools before writing SQL.\n"
        )
        return truncate_with_notice(
            combined,
            max_chars=AI_MAX_COMPANY_CONTEXT_CHARS,
            label="combined company context",
        )
    except Exception as exc:
        logger.error("Failed to build company context block for %s: %s", company_code, exc)
        return ""
