"""
Document summary service.

When a user uploads a file, a background worker calls `summarize_document` to
produce a plain-English summary of the file's content (NOT a description of
the system that processed it). After each per-document summary completes —
or when a document is removed — `rebuild_company_readable_summary` regenerates
the company-level markdown that the readable-export endpoint serves.

The summarization prompt is intentionally restricted: it must never name the
internal stack (Qdrant, embeddings, vectors, agents, prompts, KB, retrieval,
training examples, etc). The output is meant for a non-technical business
reader.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    CompanyConfig,
    CompanyConfigDocument,
    CompanyReadableSummary,
)
from services.llm_provider import get_llm_lite
from services.vector_db import extract_docx, extract_pdf

logger = logging.getLogger(__name__)


SUMMARY_STATUS_NONE = "none"
SUMMARY_STATUS_PENDING = "pending"
SUMMARY_STATUS_READY = "ready"
SUMMARY_STATUS_FAILED = "failed"
SUMMARY_STATUS_UNSUPPORTED = "unsupported"

_DOWNLOAD_TIMEOUT = 30.0
_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50MB hard cap per file
_MAX_TEXT_CHARS_FOR_LLM = 60_000        # truncate before sending to the model
_SUPPORTED_EXTS = {
    # Document formats (special extraction)
    ".pdf", ".doc", ".docx",
    # Plain-text formats the LLM can read directly
    ".txt", ".md", ".markdown", ".rst",
    ".csv", ".tsv",
    ".json", ".yaml", ".yml",
    ".xml", ".html", ".htm",
    ".sql", ".ini", ".conf", ".cfg",
    ".log",
}

_FORBIDDEN_TERMS_PATTERN = re.compile(
    r"\b("
    r"qdrant|embedding|embeddings|vector|vectoriz(?:e|ed|ation)|chunk(?:ed|ing|s)?"
    r"|llm|language model|agent|agents|retrieval|rag|knowledge base|kb"
    r"|prompt|prompts|training example|training examples|fine[- ]tune|fine[- ]tuning"
    r"|pipeline|qdrant collection|sql_context"
    r")\b",
    flags=re.IGNORECASE,
)


_SUMMARY_SYSTEM_PROMPT = (
    "You write concise, friendly summaries of business documents for a "
    "non-technical reader (a manager, executive, or new team member). "
    "You ONLY describe what the document says — not how any system processes "
    "it. You MUST NOT mention or hint at any internal infrastructure: "
    "do not write the words 'AI', 'agent', 'LLM', 'prompt', 'embedding', "
    "'vector', 'Qdrant', 'retrieval', 'knowledge base', 'KB', 'training "
    "example', 'pipeline', or any similar technical terminology. Write "
    "as if you are the document's author explaining its contents to a "
    "colleague."
)

_SUMMARY_USER_TEMPLATE = (
    "Summarize the following document for a non-technical business reader. "
    "Produce a short, well-structured markdown section that follows this "
    "shape:\n\n"
    "1. **Overview** — one paragraph (2-3 sentences) saying what this document "
    "is and why it exists.\n"
    "2. **Key points** — a bulleted list of the most important facts, rules, "
    "definitions, lists, schedules, prices, or processes the document spells "
    "out. Use the document's own terminology where possible.\n"
    "3. **Why it matters** — one or two sentences placing the document in "
    "context for the reader.\n\n"
    "Guidelines:\n"
    "- Do NOT include a top-level heading; the surrounding template already "
    "provides one.\n"
    "- Do NOT describe the file format itself ('this is a YAML file...'); "
    "describe the *content*.\n"
    "- If the document is short or sparse, keep the summary proportional "
    "and say so briefly rather than padding.\n"
    "- If the document is structured config or schema data, translate the "
    "structure into business meaning (e.g. 'lists the fields tracked for "
    "each project, including budget, status, and owner').\n\n"
    "File name: {file_name}\n\n"
    "Document content:\n"
    "----- BEGIN DOCUMENT -----\n"
    "{document_text}\n"
    "----- END DOCUMENT -----"
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _extension_from_name(file_name: Optional[str], file_url: Optional[str]) -> str:
    if file_name:
        ext = Path(file_name).suffix.lower()
        if ext:
            return ext
    if file_url:
        return Path(urlparse(file_url).path).suffix.lower()
    return ""


async def _download_file_bytes(file_url: str) -> Optional[bytes]:
    if not file_url:
        return None
    try:
        async with httpx.AsyncClient(
            timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True
        ) as client:
            response = await client.get(file_url)
            response.raise_for_status()
            content = response.content or b""
            if len(content) > _MAX_DOWNLOAD_BYTES:
                logger.warning(
                    "document_summary: skipping %s — %d bytes exceeds cap",
                    file_url, len(content),
                )
                return None
            return content
    except Exception as exc:  # noqa: BLE001 — log + treat as unavailable
        logger.warning("document_summary: download failed for %s: %s", file_url, exc)
        return None


def _extract_text(file_name: str, content: bytes) -> str:
    ext = _extension_from_name(file_name, None)
    try:
        if ext == ".pdf":
            return (extract_pdf(content) or "").strip()
        if ext in {".doc", ".docx"}:
            return (extract_docx(content) or "").strip()
        return content.decode("utf-8", errors="ignore").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("document_summary: extraction failed for %s: %s", file_name, exc)
        return ""


async def load_document_text(file_name: str, file_url: str) -> str:
    """Download and extract one supported company document with existing limits."""
    content = await _download_file_bytes(file_url)
    if content is None:
        return ""
    return _extract_text(file_name, content)


def _redact_internal_terms(text: str) -> str:
    """Belt-and-suspenders: even if the model slips, drop any forbidden terms."""
    if not text:
        return text
    return _FORBIDDEN_TERMS_PATTERN.sub("[redacted]", text)


async def _llm_summarize(file_name: str, document_text: str) -> str:
    truncated = document_text[:_MAX_TEXT_CHARS_FOR_LLM]
    if len(document_text) > _MAX_TEXT_CHARS_FOR_LLM:
        truncated += "\n\n[Document truncated for length]"

    llm = get_llm_lite()
    response = await llm.ainvoke(
        [
            ("system", _SUMMARY_SYSTEM_PROMPT),
            (
                "human",
                _SUMMARY_USER_TEMPLATE.format(
                    file_name=file_name, document_text=truncated
                ),
            ),
        ]
    )
    raw = (getattr(response, "content", None) or str(response)).strip()
    return _redact_internal_terms(raw)


# ─────────────────────────────────────────────────────────────────────────────
# Per-document summarization
# ─────────────────────────────────────────────────────────────────────────────

async def summarize_document(
    db: AsyncSession,
    document: CompanyConfigDocument,
) -> str:
    """Generate and persist a plain-English summary for one uploaded document."""
    if not document.file_url:
        document.readable_summary = None
        document.readable_summary_status = SUMMARY_STATUS_NONE
        document.readable_summary_error = None
        document.readable_summary_updated_at = _now_utc()
        return SUMMARY_STATUS_NONE

    document.readable_summary_status = SUMMARY_STATUS_PENDING
    document.readable_summary_error = None
    document.readable_summary_updated_at = _now_utc()
    await db.flush()

    file_name = document.file_name or Path(
        urlparse(document.file_url).path
    ).name or f"document_{document.id}"
    ext = _extension_from_name(file_name, document.file_url)

    if ext and ext not in _SUPPORTED_EXTS:
        document.readable_summary = None
        document.readable_summary_status = SUMMARY_STATUS_UNSUPPORTED
        document.readable_summary_error = f"Unsupported extension: {ext}"
        document.readable_summary_updated_at = _now_utc()
        return SUMMARY_STATUS_UNSUPPORTED

    file_bytes = await _download_file_bytes(document.file_url)
    if file_bytes is None:
        document.readable_summary = None
        document.readable_summary_status = SUMMARY_STATUS_FAILED
        document.readable_summary_error = "Failed to download file from storage"
        document.readable_summary_updated_at = _now_utc()
        return SUMMARY_STATUS_FAILED

    text = _extract_text(file_name, file_bytes)
    if not text:
        document.readable_summary = None
        document.readable_summary_status = SUMMARY_STATUS_FAILED
        document.readable_summary_error = "Could not extract text from file"
        document.readable_summary_updated_at = _now_utc()
        return SUMMARY_STATUS_FAILED

    try:
        summary = await _llm_summarize(file_name, text)
    except Exception as exc:  # noqa: BLE001
        document.readable_summary = None
        document.readable_summary_status = SUMMARY_STATUS_FAILED
        document.readable_summary_error = f"Summary generation failed: {exc}"[:1000]
        document.readable_summary_updated_at = _now_utc()
        return SUMMARY_STATUS_FAILED

    document.readable_summary = summary
    document.readable_summary_status = SUMMARY_STATUS_READY
    document.readable_summary_error = None
    document.readable_summary_updated_at = _now_utc()
    return SUMMARY_STATUS_READY


# ─────────────────────────────────────────────────────────────────────────────
# Company-level aggregate
# ─────────────────────────────────────────────────────────────────────────────

def _slugify_anchor(value: str) -> str:
    """GitHub-flavored markdown heading anchor (matches what most renderers use)."""
    value = (value or "").strip().lower()
    out = []
    for ch in value:
        if ch.isalnum() or ch == "-":
            out.append(ch)
        elif ch in {" ", "_", "."}:
            out.append("-")
    slug = "".join(out)
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug.strip("-") or "section"


def _format_added_on(value: Optional[datetime]) -> str:
    if not value:
        return ""
    return value.strftime("%B %-d, %Y") if hasattr(value, "strftime") else ""


def _dedupe_documents(
    documents: list[CompanyConfigDocument],
) -> list[CompanyConfigDocument]:
    """Collapse multiple uploads of the same file name into one entry,
    preferring the most recently summarized version. Re-uploads of the
    same file are common and showing all of them in the export reads as
    noise to the audience."""
    by_name: dict[str, CompanyConfigDocument] = {}
    for doc in documents:
        key = (doc.file_name or f"document_{doc.id}").strip().lower()
        existing = by_name.get(key)
        if existing is None:
            by_name[key] = doc
            continue

        # Prefer ready over not-ready; if tied, prefer most recent update.
        existing_ready = bool((existing.readable_summary or "").strip())
        new_ready = bool((doc.readable_summary or "").strip())
        if new_ready and not existing_ready:
            by_name[key] = doc
        elif new_ready == existing_ready:
            existing_ts = (
                getattr(existing, "readable_summary_updated_at", None)
                or getattr(existing, "updated_at", None)
            )
            new_ts = (
                getattr(doc, "readable_summary_updated_at", None)
                or getattr(doc, "updated_at", None)
            )
            if new_ts and (not existing_ts or new_ts > existing_ts):
                by_name[key] = doc
    # Return in the original document order so the export stays stable.
    seen_ids: set = set()
    out: list[CompanyConfigDocument] = []
    by_id = {id(by_name[k]): by_name[k] for k in by_name}
    for doc in documents:
        if id(doc) in by_id and id(doc) not in seen_ids:
            out.append(doc)
            seen_ids.add(id(doc))
    return out


def _render_company_markdown(
    *,
    company_code: str,
    company_title: Optional[str],
    documents: list[CompanyConfigDocument],
    generated_at: datetime,
) -> str:
    title = (company_title or company_code).strip() or company_code

    documents = _dedupe_documents(documents)

    ready = [d for d in documents if (d.readable_summary or "").strip()]
    pending = [
        d for d in documents
        if (d.readable_summary_status or "") in (SUMMARY_STATUS_PENDING, SUMMARY_STATUS_NONE)
        and not (d.readable_summary or "").strip()
    ]
    failed = [
        d for d in documents
        if (d.readable_summary_status or "") in (SUMMARY_STATUS_FAILED, SUMMARY_STATUS_UNSUPPORTED)
        and not (d.readable_summary or "").strip()
    ]

    lines: list[str] = []

    # Cover
    lines.append(f"# {title}")
    lines.append("## Knowledge Summary")
    lines.append("")
    lines.append(
        f"> Generated on **{generated_at.strftime('%B %d, %Y at %H:%M UTC')}**  "
    )
    if documents:
        ready_n, pending_n, failed_n = len(ready), len(pending), len(failed)
        lines.append(
            f"> Covering **{len(documents)}** uploaded document"
            f"{'s' if len(documents) != 1 else ''}"
            f" ({ready_n} ready"
            + (f", {pending_n} pending" if pending_n else "")
            + (f", {failed_n} unavailable" if failed_n else "")
            + ")"
        )
    lines.append("")
    lines.append(
        "This document is a plain-language overview of the reference "
        "materials your team has shared with us. Each section below "
        "captures the gist of one source file -- what it says, and why "
        "it matters -- so a colleague can get up to speed without "
        "opening every original."
    )
    lines.append("")
    lines.append("---")
    lines.append("")

    if not documents:
        lines.append("_No documents have been uploaded yet. Once your team "
                     "uploads reference files, their summaries will appear here._")
        lines.append("")
        return "\n".join(lines)

    # Table of contents — only worth showing when there are at least two ready docs.
    if len(ready) >= 2:
        lines.append("## Contents")
        lines.append("")
        for idx, doc in enumerate(ready, start=1):
            heading = (doc.file_name or f"Document {doc.id}").strip()
            anchor = _slugify_anchor(f"{idx}-{heading}")
            lines.append(f"{idx}. [{heading}](#{anchor})")
        lines.append("")
        lines.append("---")
        lines.append("")

    if ready:
        lines.append("## Document summaries")
        lines.append("")
        for idx, doc in enumerate(ready, start=1):
            heading = (doc.file_name or f"Document {doc.id}").strip()
            lines.append(f"### {idx}. {heading}")
            added_on = _format_added_on(getattr(doc, "created_at", None))
            if added_on:
                lines.append(f"_Added on {added_on}_")
                lines.append("")
            lines.append(doc.readable_summary.strip())
            lines.append("")
            lines.append("---")
            lines.append("")

    if pending:
        lines.append("## Awaiting summary")
        lines.append("")
        lines.append(
            "These documents were uploaded recently and their summaries "
            "are still being prepared. Re-export shortly to include them."
        )
        lines.append("")
        for doc in pending:
            lines.append(f"- {doc.file_name or f'Document {doc.id}'}")
        lines.append("")

    if failed:
        lines.append("## Could not be summarized")
        lines.append("")
        lines.append(
            "We were unable to produce a summary for the documents "
            "below. The originals are still available in your workspace."
        )
        lines.append("")
        for doc in failed:
            label = doc.file_name or f"Document {doc.id}"
            reason = (doc.readable_summary_error or "Reason unknown").strip()
            lines.append(f"- **{label}** -- {reason}")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(
        "_This summary was generated automatically from the uploaded files. "
        "If anything looks off, the originals are the source of truth._"
    )
    lines.append("")

    return "\n".join(lines)


async def rebuild_company_readable_summary(
    db: AsyncSession,
    company_code: str,
) -> str:
    """Regenerate the company-level markdown from all per-doc summaries."""
    docs_result = await db.execute(
        select(CompanyConfigDocument)
        .where(CompanyConfigDocument.company_code == company_code)
        .order_by(
            CompanyConfigDocument.created_at.asc(),
            CompanyConfigDocument.id.asc(),
        )
    )
    documents = list(docs_result.scalars().all())

    config_result = await db.execute(
        select(CompanyConfig).where(CompanyConfig.company_code == company_code)
    )
    company_config = config_result.scalar_one_or_none()
    company_title = getattr(company_config, "title", None) if company_config else None

    markdown = _render_company_markdown(
        company_code=company_code,
        company_title=company_title,
        documents=documents,
        generated_at=_now_utc(),
    )

    existing_result = await db.execute(
        select(CompanyReadableSummary).where(
            CompanyReadableSummary.company_code == company_code
        )
    )
    existing = existing_result.scalar_one_or_none()
    if existing is None:
        db.add(
            CompanyReadableSummary(
                company_code=company_code,
                markdown=markdown,
                updated_at=_now_utc(),
            )
        )
    else:
        existing.markdown = markdown
        existing.updated_at = _now_utc()

    return markdown


async def get_company_readable_summary(
    db: AsyncSession,
    company_code: str,
) -> Optional[str]:
    """Read the precomputed company-level markdown. Returns None if absent."""
    result = await db.execute(
        select(CompanyReadableSummary).where(
            CompanyReadableSummary.company_code == company_code
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    return row.markdown
