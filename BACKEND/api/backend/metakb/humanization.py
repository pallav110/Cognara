"""Metabase-compatible :simple display-name humanization."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

_ACRONYMS = frozenset({"id", "url", "ip", "uid", "uuid", "guid"})
_SPLIT_PATTERN = re.compile(r"[-_\s]+")


def _capitalize_word(word: str) -> str:
    if word.lower() in _ACRONYMS:
        return word.upper()
    if word == word.upper():
        return word.capitalize()
    if not word:
        return word
    return word[0].upper() + word[1:]


def name_to_human_readable_name(name: str, *, strategy: str = "simple") -> str:
    """Convert a warehouse identifier to a human-readable display name.

    Port of Metabase ``metabase.util.humanization/name->human-readable-name`` for
    strategy ``:simple`` (split on ``-``, ``_``, whitespace; title-case tokens;
    uppercase known acronyms).
    """
    normalized_strategy = (strategy or "simple").strip().lower()
    if normalized_strategy == "none":
        return name
    if normalized_strategy != "simple":
        logger.warning(
            "Unsupported MetaKB humanization strategy '%s'; using 'simple'",
            strategy,
        )

    if not name:
        return name

    parts = [part for part in _SPLIT_PATTERN.split(name) if part]
    if not parts:
        return name

    humanized = " ".join(_capitalize_word(part) for part in parts)
    return humanized if humanized.strip() else name
