"""Map phase — one get_llm_lite() call per chunk, extracting facts + glossary candidates.

Prompt selection is by chunk `source_type` (design §5.3). Chunks are mapped concurrently,
bounded by a semaphore so a large onboarding run doesn't fire unbounded LLM calls at once.
"""
import asyncio
import logging
from typing import Any, Dict, List

from pydantic import BaseModel, Field

from onboard_company.pipeline.chunker import Chunk
from onboard_company.pipeline.prompts import DOCUMENT_MAP_PROMPT, WEBSITE_MAP_PROMPT
from services.llm_provider import get_llm_lite

logger = logging.getLogger(__name__)

_MAX_CONCURRENT_MAP_CALLS = 8

_PROMPT_BY_SOURCE_TYPE = {
    "website": WEBSITE_MAP_PROMPT,
    "document": DOCUMENT_MAP_PROMPT,
}


class GlossaryCandidate(BaseModel):
    term: str
    definition: str
    mentioned_table_hint: str = ""
    mentioned_column_hints: List[str] = Field(default_factory=list)
    aliases: List[str] = Field(default_factory=list)


class MapOutput(BaseModel):
    facts: List[str] = Field(default_factory=list)
    glossary: List[GlossaryCandidate] = Field(default_factory=list)


async def map_chunk(chunk: Chunk) -> Dict[str, Any]:
    """Extract facts + glossary candidates from a single chunk via get_llm_lite().

    Returns {"facts": [str], "glossary": [{...}]}. Any LLM failure yields empty lists
    so one bad chunk doesn't fail the whole ingestion run.
    """
    prompt_template = _PROMPT_BY_SOURCE_TYPE.get(chunk["source_type"], DOCUMENT_MAP_PROMPT)
    prompt = prompt_template.format(source=chunk["source"], text=chunk["text"])

    structured_llm = get_llm_lite().with_structured_output(MapOutput, method="function_calling")
    try:
        result = await structured_llm.ainvoke(prompt)
    except Exception as e:
        logger.warning("mapper: map_chunk failed for source=%s: %s", chunk["source"], e)
        return {"facts": [], "glossary": []}

    return {
        "facts": result.facts,
        "glossary": [item.model_dump() for item in result.glossary],
    }


async def map_chunks(chunks: List[Chunk]) -> List[Dict[str, Any]]:
    """Run map_chunk over all chunks concurrently, bounded by a semaphore."""
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_MAP_CALLS)

    async def _bounded(chunk: Chunk) -> Dict[str, Any]:
        async with semaphore:
            return await map_chunk(chunk)

    return await asyncio.gather(*(_bounded(chunk) for chunk in chunks))
