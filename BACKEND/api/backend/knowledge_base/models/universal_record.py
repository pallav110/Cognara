"""
Universal KB Record Schema and Helpers

All agents 0-12 emit records following this universal schema:
  - id: unique identifier (UUID or agent-prefixed)
  - type: record type (table, column, join, constraint, metric, etc.)
  - sourceagent: which agent produced this record
  - version: schema version (always 1 for now)
  - structureddata: nested, agent-specific business logic
  - embeddingtext: semantic text for Qdrant embedding
  - metadata: flat, filterable Qdrant payload
  - createdat: ISO-8601 timestamp with Z suffix
  - error: error message if extraction failed, else null
  - inputhash: MD5 hash of input for deduplication
  - status: extracted, skipped, notfound, etc.
  - confidence: 0.0-1.0 confidence score
  - fallbackused: whether deterministic fallback was used instead of LLM

Additional recommended fields:
  - origin: ddl, llmparser, agent (for relationships)
  - evidence: list of evidence tokens supporting the record
  - reviewrequired: boolean flag for human review
  - canonicalkey: unique key for deduplication
  - validatedby: which agent validated this record (Agent 12)
  - rejectionreason: why record was rejected (Agent 12)
  - reviewreason: why record needs review (Agent 12)
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TypedDict


class UniversalKBRecord(TypedDict, total=False):
    """Universal KB record schema."""
    id: str
    type: str
    sourceagent: str
    version: int
    structureddata: Dict[str, Any]
    embeddingtext: str
    metadata: Dict[str, Any]
    createdat: str
    error: Optional[str]
    inputhash: str
    status: str
    confidence: float
    fallbackused: bool
    # Optional fields
    origin: Optional[str]
    evidence: List[str]
    reviewrequired: bool
    canonicalkey: Optional[str]
    validatedby: Optional[str]
    rejectionreason: Optional[str]
    reviewreason: Optional[str]


def make_record_id(agent_name: str, index: int) -> str:
    """Generate record ID: a4-001, a5-042, etc."""
    agent_num = agent_name.replace("agent", "").replace("_", "")
    return f"a{agent_num}-{index:03d}"


def make_input_hash(data: Any) -> str:
    """Generate MD5 hash of input data for deduplication."""
    if isinstance(data, dict):
        data = json.dumps(data, sort_keys=True, default=str)
    elif not isinstance(data, str):
        data = str(data)
    return hashlib.md5(data.encode()).hexdigest()


def make_timestamp() -> str:
    """Generate ISO-8601 timestamp with Z suffix."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def create_universal_record(
    agent_name: str,
    record_index: int,
    record_type: str,
    structureddata: Dict[str, Any],
    embeddingtext: str,
    metadata: Dict[str, Any],
    confidence: float = 0.5,
    error: Optional[str] = None,
    status: str = "extracted",
    fallbackused: bool = False,
    origin: Optional[str] = None,
    evidence: Optional[List[str]] = None,
    reviewrequired: bool = False,
    canonicalkey: Optional[str] = None,
) -> UniversalKBRecord:
    """
    Create a universal KB record with all required fields.
    
    Args:
        agent_name: e.g., "agent4", "agent5"
        record_index: sequential index for this agent's records
        record_type: e.g., "constraint", "metric", "join"
        structureddata: nested business logic (agent-specific)
        embeddingtext: semantic text for Qdrant embedding
        metadata: flat, filterable Qdrant payload
        confidence: 0.0-1.0 confidence score
        error: error message if extraction failed
        status: extracted, skipped, notfound, etc.
        fallbackused: whether deterministic fallback was used
        origin: ddl, llmparser, agent (for relationships)
        evidence: list of evidence tokens
        reviewrequired: flag for human review
        canonicalkey: unique key for deduplication
    
    Returns:
        UniversalKBRecord with all 13+ required fields
    """
    record_id = make_record_id(agent_name, record_index)
    input_hash = make_input_hash(structureddata)
    timestamp = make_timestamp()
    
    # Clamp confidence to [0.0, 1.0]
    confidence = round(min(max(float(confidence), 0.0), 1.0), 3)
    
    record: UniversalKBRecord = {
        "id": record_id,
        "type": record_type,
        "sourceagent": agent_name,
        "version": 1,
        "structureddata": structureddata,
        "embeddingtext": embeddingtext,
        "metadata": metadata,
        "createdat": timestamp,
        "error": error,
        "inputhash": input_hash,
        "status": status,
        "confidence": confidence,
        "fallbackused": fallbackused,
    }
    
    # Add optional fields if provided
    if origin is not None:
        record["origin"] = origin
    if evidence:
        record["evidence"] = evidence
    if reviewrequired:
        record["reviewrequired"] = reviewrequired
    if canonicalkey is not None:
        record["canonicalkey"] = canonicalkey
    
    return record
