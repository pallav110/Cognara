"""Read path consumed by nlsql/nlsql.agent_core to ground company-info answers and SQL generation.

The underlying Qdrant client and embedding calls are synchronous (see
services/vector_db.py); these wrappers offload them to a thread so callers inside
async LangGraph nodes don't block the event loop.
"""
import asyncio
from typing import Any, Dict, List, Optional

from onboard_company.constants import DocType
from onboard_company.storage.company_info_store import get_single_by_doc_type, search_by_doc_type


async def get_company_profile(company_code: str) -> Optional[str]:
    """Fetch the single company_profile record's text, if one exists."""
    record = await asyncio.to_thread(get_single_by_doc_type, company_code, DocType.COMPANY_PROFILE.value)
    return record.get("text") if record else None


async def get_company_facts(company_code: str, query: str, limit: int = 6) -> List[str]:
    """Fetch the top-matching company_fact texts for the given query."""
    hits = await asyncio.to_thread(
        search_by_doc_type, company_code, query, DocType.COMPANY_FACT.value, limit
    )
    return [hit["text"] for hit in hits if hit.get("text")]


async def match_glossary_terms(company_code: str, query: str, limit: int = 4) -> List[Dict[str, Any]]:
    """Fetch glossary_term records matching the query.

    Each returned dict carries term/definition/mentioned_table_hint/mentioned_column_hints/
    schema_linked (and related_table/related_columns once Phase 6 schema linking populates
    them).
    """
    hits = await asyncio.to_thread(
        search_by_doc_type, company_code, query, DocType.GLOSSARY_TERM.value, limit
    )
    return hits
