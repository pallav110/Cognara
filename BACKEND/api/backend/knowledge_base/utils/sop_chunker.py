"""
SOP chunking utilities for large document processing.

Splits SOP text into fixed-size chunks (140k chars, 5% overlap) so every
extraction agent sees the full document without hitting LLM token limits.
Provides MD5-based deduplication to collapse identical facts extracted from
the overlap zone between adjacent chunks.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List

SOP_CHUNK_SIZE = 140_000   # characters per chunk
SOP_CHUNK_OVERLAP = 7_000  # 5% overlap between adjacent chunks

_FILE_SEPARATOR = re.compile(r"---\s*(.+?)\s*---", re.MULTILINE)


def prepare_sop_chunks(
    sop: str,
    chunk_size: int = SOP_CHUNK_SIZE,
    overlap: int = SOP_CHUNK_OVERLAP,
) -> List[str]:
    """
    Split SOP text into chunks suitable for a single LLM call.

    Strategy:
      1. Split on '--- filename ---' boundaries (one block per uploaded file).
      2. Blocks <= chunk_size are kept as a single chunk.
      3. Blocks > chunk_size are sliced with `overlap` character overlap so
         facts near a boundary appear in two adjacent chunks and are not lost.
      4. Each chunk is prefixed with the originating filename label so the LLM
         has context about which document it is reading.

    Returns a flat list of chunk strings. If the SOP has no file separators
    the entire text is treated as one anonymous block and chunked if needed.
    """
    if not sop or not sop.strip():
        return []

    # Split into (label, content) pairs on --- filename --- boundaries
    parts: List[tuple[str, str]] = []
    separators = list(_FILE_SEPARATOR.finditer(sop))

    if not separators:
        parts = [("SOP Document", sop)]
    else:
        for i, match in enumerate(separators):
            label = match.group(1).strip()
            content_start = match.end()
            content_end = separators[i + 1].start() if i + 1 < len(separators) else len(sop)
            content = sop[content_start:content_end].strip()
            if content:
                parts.append((label, content))

    chunks: List[str] = []
    for label, content in parts:
        if len(content) <= chunk_size:
            chunks.append(f"--- {label} ---\n{content}")
        else:
            start = 0
            chunk_num = 1
            while start < len(content):
                end = start + chunk_size
                segment = content[start:end]
                chunks.append(f"--- {label} — Chunk {chunk_num} ---\n{segment}")
                chunk_num += 1
                start += chunk_size - overlap

    return chunks


def dedup_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Deduplicate extracted KB records using MD5 hash of their embeddingtext.

    Records produced from the overlap zone between adjacent SOP chunks are
    semantically identical and will have the same embeddingtext. The first
    occurrence is kept; subsequent duplicates are dropped.
    """
    seen: set[str] = set()
    deduped: List[Dict[str, Any]] = []
    for record in records:
        text = record.get("embeddingtext") or ""
        key = hashlib.md5(text.encode("utf-8", errors="replace")).hexdigest()
        if key not in seen:
            seen.add(key)
            deduped.append(record)
    return deduped
