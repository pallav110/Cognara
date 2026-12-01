from __future__ import annotations

import re
from typing import List, Sequence


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_tokens(text: str | None) -> List[str]:
    if not text:
        return []
    return [token for token in _TOKEN_RE.findall(str(text).lower()) if len(token) > 1]


def truncate_with_notice(text: str | None, *, max_chars: int, label: str) -> str:
    normalized = str(text or "").strip()
    if max_chars <= 0 or len(normalized) <= max_chars:
        return normalized
    clipped = normalized[:max_chars].rstrip()
    return f"{clipped}\n...[{label} truncated for runtime size]..."


def rank_table_names_for_query(
    table_names: Sequence[str],
    *,
    search_terms: str | None,
    limit: int,
) -> List[str]:
    normalized_table_names = [str(name or "").strip() for name in table_names if str(name or "").strip()]
    if limit <= 0:
        return []

    query_tokens = normalize_tokens(search_terms)
    if not query_tokens:
        # No usable tokens in the search — the caller has nothing to rank against,
        # so returning alphabetical-first tables would be misleading. Return empty.
        return []

    query_token_set = set(query_tokens)
    scored: List[tuple[int, str]] = []
    for table_name in normalized_table_names:
        table_tokens = set(normalize_tokens(table_name.replace("_", " ")))
        table_lower = table_name.lower()
        token_overlap = len(table_tokens & query_token_set)
        substring_hits = sum(1 for token in query_token_set if token in table_lower)
        startswith_hits = sum(1 for token in query_token_set if table_lower.startswith(token))
        score = (token_overlap * 25) + (substring_hits * 10) + (startswith_hits * 8)
        if score > 0:
            scored.append((score, table_name))

    # No table had any lexical signal with the query — return empty rather than
    # the first N tables alphabetically (which has caused grounding regressions).
    if not scored:
        return []

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [table_name for _, table_name in scored[:limit]]


def format_table_discovery_output(
    table_names: Sequence[str],
    *,
    query_text: str | None,
    preview_limit: int,
    search_limit: int,
) -> str:
    normalized_table_names = [str(name or "").strip() for name in table_names if str(name or "").strip()]
    if len(normalized_table_names) <= preview_limit:
        return ", ".join(normalized_table_names)

    likely_matches = rank_table_names_for_query(
        normalized_table_names,
        search_terms=query_text,
        limit=search_limit,
    )
    preview = normalized_table_names[:preview_limit]
    likely_line = ", ".join(likely_matches) if likely_matches else "No strong lexical matches yet."
    preview_line = ", ".join(preview)
    return (
        f"Total available tables: {len(normalized_table_names)}.\n"
        f"Likely relevant tables for this question: {likely_line}\n"
        f"Table preview: {preview_line}\n"
        "If the likely list is not enough, call sql_db_find_tables with business terms to narrow the shortlist."
    )


def limit_schema_table_names(
    table_names: Sequence[str],
    *,
    max_tables: int,
) -> List[str]:
    normalized = [str(name or "").strip() for name in table_names if str(name or "").strip()]
    if max_tables <= 0 or len(normalized) <= max_tables:
        return normalized
    return normalized[:max_tables]
