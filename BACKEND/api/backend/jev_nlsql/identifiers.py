from __future__ import annotations

import re

STRUCTURAL_TOKENS = frozenset({"id", "fk", "key", "pk", "ref", "code", "num", "no", "nbr"})


def split_identifier(name: str) -> list[str]:
    """Split table/column names into lowercase tokens (snake, kebab, camelCase)."""
    if not name:
        return []
    normalized = name.replace("-", "_")
    parts: list[str] = []
    for chunk in normalized.split("_"):
        if not chunk:
            continue
        camel_parts = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", chunk).split("_")
        for piece in camel_parts:
            token = piece.lower().strip()
            if token:
                parts.append(token)
    return parts


def stem_tokens(name: str) -> list[str]:
    return [token for token in split_identifier(name) if token not in STRUCTURAL_TOKENS]


def has_structural_token(name: str) -> bool:
    return any(token in STRUCTURAL_TOKENS for token in split_identifier(name))


def _fold_plural(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("es"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def prefix_match(left: str, right: str) -> bool:
    """True when the shorter token is a prefix of the longer under schema rules."""
    if not left or not right:
        return False
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) >= 4:
        return longer.startswith(shorter)
    if len(shorter) == 3:
        return longer.startswith(shorter) and (len(longer) - len(shorter)) <= 1
    return False


def lexical_token_match(left: str, right: str) -> bool:
    """Prefix match plus plural fold so category matches categories."""
    if prefix_match(left, right):
        return True
    return len(left) >= 4 and len(right) >= 4 and _fold_plural(left) == _fold_plural(right)


def stem_affinity_and_residual(column_stems: list[str], table_stems: list[str]) -> tuple[float, int]:
    """Strict prefix affinity for the name tier."""
    if not column_stems:
        return 0.0, len(table_stems)
    matched = sum(
        1
        for stem in column_stems
        if any(prefix_match(stem, target) for target in table_stems)
    )
    affinity = matched / len(column_stems)
    residual = sum(
        1
        for target in table_stems
        if not any(prefix_match(stem, target) for stem in column_stems)
    )
    return affinity, residual


def stem_affinity_and_residual_loose(column_stems: list[str], table_stems: list[str]) -> tuple[float, int]:
    """Plural-aware affinity for tie resolution."""
    if not column_stems:
        return 0.0, len(table_stems)
    matched = sum(
        1
        for stem in column_stems
        if any(lexical_token_match(stem, target) for target in table_stems)
    )
    affinity = matched / len(column_stems)
    residual = sum(
        1
        for target in table_stems
        if not any(lexical_token_match(stem, target) for stem in column_stems)
    )
    return affinity, residual


def is_modifier_fk_column(column_name: str) -> bool:
    """FK with multiple non-structural stems, not a bare single-token entity reference."""
    return len(stem_tokens(column_name)) >= 2


def table_initials(table_name: str) -> str:
    return "".join(token[0] for token in stem_tokens(table_name) if token)


def discover_namespace_tokens(table_names, column_names) -> frozenset[str]:
    """Leading table tokens that never appear as column stems.

    A token is a namespace when it starts at least five tables, appears in no
    column name, and is not a plural of a frequent column stem (`invoices` vs
    `invoice`). Content tokens such as `job` or `po` stay in the stem.
    """
    from collections import Counter

    column_counts: Counter[str] = Counter()
    for name in column_names:
        column_counts.update(stem_tokens(name))
    first_counts: Counter[str] = Counter()
    for name in table_names:
        stems = stem_tokens(name)
        if stems:
            first_counts[stems[0]] += 1

    namespaces: set[str] = set()
    for token, count in first_counts.items():
        if count < 5 or column_counts[token] != 0:
            continue
        if any(
            freq >= 5 and prefix_match(column_token, token)
            for column_token, freq in column_counts.items()
        ):
            continue
        namespaces.add(token)
    return frozenset(namespaces)


def effective_table_stems(table_name: str, namespaces: frozenset[str]) -> list[str]:
    stems = stem_tokens(table_name)
    if stems and stems[0] in namespaces:
        return stems[1:]
    return stems


def token_prefix_overlap(source_stems: list[str], target_stems: list[str]) -> float:
    """Backward-compatible helper: fraction of source stems with any prefix overlap."""
    if not source_stems:
        return 0.0
    matched = sum(
        1
        for stem in source_stems
        if any(prefix_match(stem, target) for target in target_stems)
    )
    return matched / len(source_stems)
