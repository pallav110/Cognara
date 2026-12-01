"""Identifier matching for live catalog lookups.

Live ``information_schema``, LangChain usable names, KB payloads, and SQL
hints do not share one spelling. Catalog membership must compare the same
object, not the same string.

``canon_ident`` stays the KB claim-id normalizer (lowercase, keep
punctuation). Catalog identity additionally strips schema prefixes, wrapping
quotes, and — only as an unambiguous fallback — punctuation.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Optional

from knowledge_base.governance.utils import canon_ident

_WRAPPERS = frozenset("\"'`[]")


def qualified_ident(name: str | None) -> str:
    """Case-insensitive key preserving schema qualification."""
    text = str(name or "").strip()
    if not text:
        return ""
    parts = [_unwrap(part.strip()) for part in text.split(".")]
    return ".".join(canon_ident(part) for part in parts if part)


def bare_ident(name: str | None) -> str:
    """Return the table/column segment, without schema prefix or wrapping quotes.

    ``public.orders``, ``dbo.[Orders]``, ```shop`.`order_items```, and
    ``mavenerp.proposals`` all reduce to the bare relation name. Unqualified
    names pass through. ``oim_jobs`` is not reduced to ``jobs``.
    """
    text = str(name or "").strip()
    if not text:
        return ""
    text = _unwrap(text)
    if "." in text:
        text = _unwrap(text.rsplit(".", 1)[-1].strip())
    return text


def catalog_ident(name: str | None) -> str:
    """Case-insensitive catalog key for a bare identifier."""
    return canon_ident(bare_ident(name))


def alnum_ident(name: str | None) -> str:
    """Punctuation-insensitive key. ``job_status`` and ``JobStatus`` collide; ``id`` and ``order_id`` do not."""
    return re.sub(r"[^a-z0-9]", "", catalog_ident(name))


def match_ident(name: str | None, known: Iterable[str]) -> Optional[str]:
    """Return the unique known spelling that is the same identifier as ``name``."""
    known_names = [str(item) for item in known if item]
    qualified = qualified_ident(name)
    if qualified:
        qualified_matches = [
            item for item in known_names if qualified_ident(item) == qualified
        ]
        if len(qualified_matches) == 1:
            return qualified_matches[0]
    wanted = catalog_ident(name)
    if not wanted:
        return None
    exact = [item for item in known_names if catalog_ident(item) == wanted]
    if len(exact) == 1:
        return exact[0]
    by_canon = {canon_ident(item): item for item in known_names}
    if canon_ident(name) in by_canon:
        return by_canon[canon_ident(name)]
    wanted_alnum = alnum_ident(name)
    if not wanted_alnum:
        return None
    matches = [item for item in known_names if alnum_ident(item) == wanted_alnum]
    return matches[0] if len(matches) == 1 else None


def _unwrap(text: str) -> str:
    while len(text) >= 2 and text[0] in _WRAPPERS and text[-1] in _WRAPPERS:
        text = text[1:-1].strip()
    return text.strip("".join(_WRAPPERS)).strip()


__all__ = [
    "alnum_ident",
    "bare_ident",
    "catalog_ident",
    "match_ident",
    "qualified_ident",
]
