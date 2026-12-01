"""Reduce phase — profile rollup (LLM) and glossary dedup/merge (pure logic).

Facts pass through unchanged (design §5.3): the Map phase already produces dense,
standalone statements, so there's nothing to reduce beyond what ingest.py does when it
turns them into individual company_fact records.
"""
import logging
import re
from typing import Any, Dict, List

from onboard_company.pipeline.prompts import REDUCE_PROFILE_PROMPT
from services.llm_provider import get_llm_lite

logger = logging.getLogger(__name__)


def _normalize_term(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", term.strip().lower()).strip("_")


async def reduce_profile(all_facts: List[str]) -> str:
    """Synthesize a 3-5 sentence company profile from the accumulated facts via LLM."""
    if not all_facts:
        return ""
    prompt = REDUCE_PROFILE_PROMPT.format(facts="\n".join(f"- {fact}" for fact in all_facts))
    try:
        response = await get_llm_lite().ainvoke(prompt)
    except Exception as e:
        logger.warning("reducer: reduce_profile failed: %s", e)
        return ""
    return (response.content or "").strip()


def reduce_glossary(all_glossary: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Dedup/merge glossary candidates by normalized term (pure logic, no LLM).

    Keeps the most specific (longest) definition, unions aliases and table/column hints
    across duplicate candidates for the same term. Preserves the `source` of whichever
    candidate's definition won, for delete_by_source semantics downstream.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for candidate in all_glossary:
        term = (candidate.get("term") or "").strip()
        if not term:
            continue
        key = _normalize_term(term)
        existing = merged.get(key)
        if existing is None:
            merged[key] = {
                "term": term,
                "definition": (candidate.get("definition") or "").strip(),
                "mentioned_table_hint": candidate.get("mentioned_table_hint") or "",
                "mentioned_column_hints": list(candidate.get("mentioned_column_hints") or []),
                "aliases": list(candidate.get("aliases") or []),
                "source": candidate.get("source"),
            }
            continue

        candidate_definition = (candidate.get("definition") or "").strip()
        if len(candidate_definition) > len(existing["definition"]):
            existing["definition"] = candidate_definition
            existing["source"] = candidate.get("source")
        if not existing["mentioned_table_hint"] and candidate.get("mentioned_table_hint"):
            existing["mentioned_table_hint"] = candidate["mentioned_table_hint"]
        for hint in candidate.get("mentioned_column_hints") or []:
            if hint not in existing["mentioned_column_hints"]:
                existing["mentioned_column_hints"].append(hint)
        for alias in candidate.get("aliases") or []:
            if alias not in existing["aliases"]:
                existing["aliases"].append(alias)

    return list(merged.values())
