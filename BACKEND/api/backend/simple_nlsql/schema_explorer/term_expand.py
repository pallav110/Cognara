"""Term expansion for schema explorer (Phase 3)."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from services.llm_provider import get_llm_lite
from simple_nlsql.schema_explorer.ranking import _plural_variants

logger = logging.getLogger(__name__)

_SYNONYMS_PATH = Path(__file__).with_name("synonyms.yaml")
_TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_MAX_TERMS = 15


class SearchTerms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    terms: list[str] = Field(default_factory=list, max_length=_MAX_TERMS)


def _load_synonyms() -> dict[str, list[str]]:
    if not _SYNONYMS_PATH.exists():
        return {}
    data = yaml.safe_load(_SYNONYMS_PATH.read_text(encoding="utf-8")) or {}
    return {str(k).lower(): [str(v) for v in vals] for k, vals in data.items() if isinstance(vals, list)}


def _tokenize_question(question: str) -> list[str]:
    return [match.group(0).lower() for match in _TOKEN_RE.finditer(question or "")]


def _morphology_synonyms(token: str, synonyms: dict[str, list[str]]) -> list[str]:
    """Bidirectional morphology pairs from YAML (qty ↔ quantity only)."""
    out: list[str] = []
    for syn in synonyms.get(token, []):
        out.append(syn)
    for key, syns in synonyms.items():
        if token in syns:
            out.append(key)
            out.extend(s for s in syns if s != token)
    return out


def _expand_question_tokens(question: str) -> list[str]:
    """Question tokens plus plural/morphology variants — no industry synonyms."""
    synonyms = _load_synonyms()
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        normalized = term.strip().lower()
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        terms.append(normalized)

    for token in _tokenize_question(question):
        add(token)
        for variant in _plural_variants(token):
            add(variant)
        for syn in _morphology_synonyms(token, synonyms):
            add(syn)
            for variant in _plural_variants(syn):
                add(variant)

    return terms[:_MAX_TERMS]


_TERM_EXPAND_PROMPT = """You expand natural-language data questions into search tokens for schema grep.

Rules:
- Return 8-15 short tokens or phrases useful for searching CREATE TABLE DDL.
- Include words from the question and simple inflections (plural/singular of those words).
- Do NOT add document types, industry jargon, or table names the user did not say.
- Do NOT emit SQL or invented schema objects.
- Lowercase preferred; no punctuation except underscores in multi-word phrases.
"""


async def expand_search_terms(question: str) -> list[str]:
    """Expand question to search terms via Luna structured output; morphology fallback on failure."""
    question = (question or "").strip()
    if not question:
        return []

    try:
        llm = get_llm_lite().with_structured_output(SearchTerms)
        result: SearchTerms = await llm.ainvoke(
            [
                {"role": "system", "content": _TERM_EXPAND_PROMPT},
                {"role": "user", "content": question},
            ]
        )
        terms = [t.strip().lower() for t in result.terms if t.strip()]
        if terms:
            return terms[:_MAX_TERMS]
    except Exception as exc:  # noqa: BLE001
        logger.warning("term_expand LLM failed, using morphology fallback: %s", exc)

    return _expand_question_tokens(question)


def expand_search_terms_sync(question: str) -> list[str]:
    """Synchronous expander: question tokens and morphology only."""
    return _expand_question_tokens(question)


def prioritize_subject_terms(
    terms: list[str],
    question: str,
    index_tables: Iterable[str],
    *,
    structured_intent: dict | None = None,
) -> list[str]:
    """Put subject nouns that match the index first; cap handled by caller."""
    from simple_nlsql.schema_explorer.completeness import subject_nouns, _table_matches_entity_token

    nouns = subject_nouns(question, structured_intent)
    if not nouns:
        return list(terms)

    index_list = list(index_tables)
    subject_first: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        normalized = term.strip().lower()
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        subject_first.append(normalized)

    for noun in nouns:
        if any(_table_matches_entity_token(table_name, noun) for table_name in index_list):
            add(noun)

    for term in terms:
        add(term)

    return subject_first
