"""Chunking for the MapReduce ingestion pipeline.

Splits raw extracted text (website markdown or document text) into ~CHUNK_TOKENS-sized
chunks using the same RecursiveCharacterTextSplitter already used for chunking in
services/vector_db.py, tagging each chunk with its source and source_type so the mapper
can select the matching Map prompt.
"""
from typing import Any, Dict, List, TypedDict

from langchain_text_splitters import RecursiveCharacterTextSplitter

from onboard_company.constants import CHUNK_TOKENS

# Rough token->character ratio for English text; there's no tokenizer dependency here,
# so this approximation sizes chunks close enough to CHUNK_TOKENS for the Map phase.
_CHARS_PER_TOKEN = 4
_CHUNK_OVERLAP_TOKENS = 200


class Chunk(TypedDict):
    source: str
    source_type: str
    text: str


def chunk_texts(items: List[Dict[str, Any]]) -> List[Chunk]:
    """Split each {"source", "text", "source_type"} item into ~CHUNK_TOKENS chunks.

    `source_type` is one of "website" | "document" and is carried onto every resulting
    chunk so the mapper can pick the corresponding Map prompt. Items with empty text
    are skipped.
    """
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_TOKENS * _CHARS_PER_TOKEN,
        chunk_overlap=_CHUNK_OVERLAP_TOKENS * _CHARS_PER_TOKEN,
    )
    chunks: List[Chunk] = []
    for item in items:
        text = (item.get("text") or "").strip()
        if not text:
            continue
        for piece in splitter.split_text(text):
            chunks.append(Chunk(source=item["source"], source_type=item["source_type"], text=piece))
    return chunks
