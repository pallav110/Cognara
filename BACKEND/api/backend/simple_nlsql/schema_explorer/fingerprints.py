"""Action fingerprinting for search_schema deduplication."""

from __future__ import annotations

import hashlib
import re

_DUPLICATE_SEARCH_MESSAGE = "already searched; pick another pattern."


def make_evidence_id(snapshot_id: str, *parts: str) -> str:
    payload = "|".join([snapshot_id, *parts])
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def normalize_search_pattern(pattern: str) -> str:
    """Casefold, collapse whitespace, strip redundant (?i) for fingerprinting."""
    text = (pattern or "").strip()
    text = re.sub(r"(?i)\(\?i\)", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.casefold()


def compile_search_pattern(pattern: str) -> re.Pattern[str]:
    """Compile regex; fall back to literal substring on invalid regex."""
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(pattern), re.IGNORECASE)


def search_fingerprint(pattern: str, snapshot_id: str) -> str:
    normalized = normalize_search_pattern(pattern)
    digest = hashlib.sha256(f"search:{snapshot_id}:{normalized}".encode()).hexdigest()
    return digest[:16]


def is_duplicate_search(
    pattern: str,
    snapshot_id: str,
    seen_fingerprints: set[str],
) -> tuple[bool, str]:
    fingerprint = search_fingerprint(pattern, snapshot_id)
    if fingerprint in seen_fingerprints:
        return True, fingerprint
    return False, fingerprint


def register_search_fingerprint(fingerprint: str, seen_fingerprints: set[str]) -> None:
    seen_fingerprints.add(fingerprint)


def duplicate_search_message() -> str:
    return _DUPLICATE_SEARCH_MESSAGE


def tool_action_fingerprint(tool_name: str, args: dict, snapshot_id: str) -> str:
    """Fingerprint for any explorer tool call: (tool, normalized_args, snapshot_id)."""
    if tool_name == "search_schema":
        pattern = normalize_search_pattern(str(args.get("pattern") or ""))
        payload = f"{tool_name}:{snapshot_id}:{pattern}"
    elif tool_name == "read_schema":
        table = str(args.get("table") or "").strip().casefold()
        payload = f"{tool_name}:{snapshot_id}:{table}"
    else:
        payload = f"{tool_name}:{snapshot_id}:{sorted(args.items())!s}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]
