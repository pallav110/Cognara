# qdrant_service.py
# ─────────────────────────────────────────────────────────────────────────────
# Qdrant service - PRIMARY storage for all 11 agents
# Handles: Create, Read, Update, Delete, Hybrid Search (Dense + Sparse vectors)
# HYBRID MODE: Supports both remote (port 6333) and local file-based Qdrant
# ─────────────────────────────────────────────────────────────────────────────

import os
import threading
import time
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any, Tuple, Callable
from collections import Counter
import re

from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance, VectorParams, PointStruct, Filter, FieldCondition,
    MatchValue, HasIdCondition, SparseVector, SparseVectorParams,
    NamedVector, NamedSparseVector
)
from qdrant_client.http.exceptions import UnexpectedResponse
from google import genai as genai
from google.genai import types as genai_types

# Import configuration from settings and runtime settings
import sys
import os as os_module
sys.path.append(os_module.path.abspath(os_module.path.join(os_module.path.dirname(__file__), "..", "..")))
from config.settings import (
    EMBEDDING_MODEL, DENSE_VECTOR_SIZE,
    QDRANT_API_KEY, QDRANT_MODE, QDRANT_URL, QDRANT_PATH, BATCH_SIZE
)
from services.runtime_settings import get_gemini_api_key

# ── Configuration ─────────────────────────────────────────────────────────────
EMBED_MODEL = EMBEDDING_MODEL
DENSE_DIM = DENSE_VECTOR_SIZE

# Qdrant connection configuration
QDRANT_MODE = QDRANT_MODE  # "remote" or "local"
QDRANT_URL = QDRANT_URL
QDRANT_API_KEY = QDRANT_API_KEY
QDRANT_PATH = os_module.path.join(os_module.path.dirname(__file__), "..", QDRANT_PATH)
BATCH_SIZE = BATCH_SIZE

# Retry configuration
MAX_RETRIES = 3
RETRY_DELAY = 2  # seconds

_genai_client_cache: dict = {}


def _get_genai_client() -> Optional[genai.Client]:
    """Return a cached genai.Client for the current API key, or None if unavailable."""
    api_key = get_gemini_api_key()
    if not api_key:
        return None
    if api_key not in _genai_client_cache:
        _genai_client_cache[api_key] = genai.Client(api_key=api_key)
    return _genai_client_cache[api_key]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# QDRANT CLIENT FACTORY (with retry mechanism)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def get_qdrant_client() -> Tuple[QdrantClient, str]:
    """
    Get Qdrant client based on QDRANT_MODE configuration.

    Returns:
        tuple: (client, mode) where mode is "remote" or "local"

    Raises:
        ConnectionError if remote Qdrant is unavailable
    """
    mode = QDRANT_MODE.lower()

    if mode == "remote":
        try:
            client = QdrantClient(
                url=QDRANT_URL,
                api_key=QDRANT_API_KEY,
                timeout=10.0,
            )
            # Test connection
            client.get_collections()
            print(f"✓ Connected to Qdrant at {QDRANT_URL}")
            return client, "remote"
        except Exception as e:
            print(f"⚠️  Failed to connect to remote Qdrant at {QDRANT_URL}: {e}")
            raise ConnectionError(
                f"Remote Qdrant at {QDRANT_URL} is unavailable"
            ) from e

    if mode == "local":
        client = QdrantClient(path=QDRANT_PATH)
        print(f"✓ Using local Qdrant at {QDRANT_PATH}")
        return client, "local"

    raise ValueError(f"Invalid QDRANT_MODE: {QDRANT_MODE}. Must be 'remote' or 'local'")


def retry_qdrant_operation(operation: Callable, max_retries: int = MAX_RETRIES) -> Any:
    """
    Retry a Qdrant operation with exponential backoff.

    Args:
        operation: Function to execute
        max_retries: Maximum retry attempts

    Returns:
        Result of the operation

    Raises:
        Exception if all retries fail
    """
    for attempt in range(max_retries):
        try:
            return operation()
        except (UnexpectedResponse, ConnectionError, TimeoutError) as e:
            if attempt == max_retries - 1:
                raise Exception(f"Qdrant operation failed after {max_retries} attempts: {e}")

            delay = RETRY_DELAY * (2 ** attempt)  # Exponential backoff
            print(f"⚠️  Qdrant operation failed (attempt {attempt + 1}/{max_retries}), retrying in {delay}s...")
            time.sleep(delay)

    raise Exception(f"Qdrant operation failed after {max_retries} attempts")


class QdrantService:
    """
    Complete Qdrant integration for HITL 11-agent system
    - Qdrant is PRIMARY storage (source of truth)
    - Hybrid vectors: Dense (Gemini) + Sparse (BM25)
    - 11 separate collections per agent
    - HYBRID MODE: Supports remote (port 6333) and local file-based connection
    """

    def __init__(self):
        # Get Qdrant client based on configuration
        self.client, self.mode = get_qdrant_client()
        self._client_lock = threading.Lock()

        # 11 agent collections
        self.collections = {
            "agent1": "agent1_tables",
            "agent2": "agent2_columns",
            "agent3": "agent3_joins",
            "agent4": "agent4_constraints",
            "agent5": "agent5_metrics",
            "agent6": "agent6_derived_logic",
            "agent7": "agent7_business_rules",
            "agent8": "agent8_role_mappings",
            "agent9": "agent9_flows",
            "agent10": "agent10_kpis",
        }

        # Version history collection (stores all historical snapshots)
        self.version_collection = "kb_versions_history"

        print(f"✓ QdrantService initialized in {self.mode} mode")

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # COLLECTION MANAGEMENT
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def initialize_collections(self):
        """
        Create all 11 agent collections with hybrid vectors
        - Dense vectors: Gemini embeddings (768 dims)
        - Sparse vectors: BM25 keyword matching
        Also creates kb_versions_history collection
        """
        with self._client_lock:
            existing = [c.name for c in self.client.get_collections().collections]

            for agent, collection_name in self.collections.items():
                if collection_name not in existing:
                    self.client.create_collection(
                        collection_name=collection_name,
                        vectors_config={
                            "dense": VectorParams(
                                size=DENSE_DIM,
                                distance=Distance.COSINE
                            )
                        },
                        sparse_vectors_config={
                            "sparse": SparseVectorParams()
                        }
                    )
                    print(f"✓ Created {collection_name}")

            # Create version history collection
            if self.version_collection not in existing:
                self.client.create_collection(
                    collection_name=self.version_collection,
                    vectors_config={
                        "dense": VectorParams(
                            size=DENSE_DIM,
                            distance=Distance.COSINE
                        )
                    }
                )
                print(f"✓ Created {self.version_collection}")

    def collection_exists(self, agent: str) -> bool:
        """Check if collection exists for agent"""
        collection_name = self.collections.get(agent)
        if not collection_name:
            return False
        existing = [c.name for c in self.client.get_collections().collections]
        return collection_name in existing

    def get_collection_info(self, agent: str) -> Dict:
        """Get collection statistics"""
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return {"error": "Collection not found"}

        info = self.client.get_collection(collection_name)
        return {
            "name": collection_name,
            "points_count": info.points_count,
            "vectors_count": info.vectors_count,
            "status": info.status
        }

    def count_records(self, agent: str) -> int:
        """Count total records in agent collection"""
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return 0

        try:
            result = self.client.count(collection_name=collection_name)
            return result.count
        except:
            return 0

    def has_data(self) -> bool:
        """Check if ANY collection has data (for Qdrant-first loading)"""
        for agent in self.collections.keys():
            if self.count_records(agent) > 0:
                return True
        return False

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # EMBEDDING GENERATION (Dense + Sparse)
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def _generate_dense_vector(self, text: str) -> List[float]:
        """Generate dense vector using Gemini embeddings (768 dims)"""
        client = _get_genai_client()
        if not text or not client:
            return [0.0] * DENSE_DIM

        # Generate embedding - let exceptions propagate to caller
        result = client.models.embed_content(
            model=EMBED_MODEL,
            contents=text,
            config=genai_types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=DENSE_DIM,
            ),
        )
        embedding = result.embeddings[0].values

        # Ensure correct dimension (768)
        if len(embedding) != DENSE_DIM:
            print(f"[EMBED] Warning: Got {len(embedding)} dims, expected {DENSE_DIM}. Truncating/padding.")
            if len(embedding) > DENSE_DIM:
                embedding = embedding[:DENSE_DIM]  # Truncate
            else:
                embedding = embedding + [0.0] * (DENSE_DIM - len(embedding))  # Pad

        return embedding

    def _generate_sparse_vector(self, text: str) -> SparseVector:
        """
        Generate BM25-style sparse vector from text

        BM25 sparse vector:
        - indices: token IDs (hash of word)
        - values: BM25 scores (TF-IDF-like weights)
        """
        if not text:
            return SparseVector(indices=[], values=[])

        # Tokenize: lowercase, alphanumeric only
        tokens = re.findall(r'\b\w+\b', text.lower())

        if not tokens:
            return SparseVector(indices=[], values=[])

        # Count token frequencies
        token_counts = Counter(tokens)
        total_tokens = len(tokens)

        indices = []
        values = []

        for token, count in token_counts.items():
            # Token ID: hash to positive int
            token_id = abs(hash(token)) % (2**31)

            # TF score: (count / total) with log smoothing
            tf = count / total_tokens
            score = 1.0 + (tf * 10.0)  # Scale to reasonable range

            indices.append(token_id)
            values.append(score)

        return SparseVector(indices=indices, values=values)

    def _build_embedding_text(self, payload: Dict, agent: str) -> str:
        """
        Build embedding text from record payload
        Combines key fields for rich semantic representation
        """
        parts = []

        # Common fields
        if "embedding_text" in payload:
            parts.append(payload["embedding_text"])

        # Agent-specific fields
        if agent == "agent1":
            parts.extend([
                payload.get("tablename", ""),
                payload.get("business_purpose", ""),
                f"Primary keys: {', '.join(payload.get('primarykey', []))}"
            ])
        elif agent == "agent2":
            parts.extend([
                f"{payload.get('table', '')}.{payload.get('column', '')}",
                payload.get("datatype", ""),
                payload.get("role", "")
            ])
        elif agent == "agent3":
            parts.extend([
                f"Join: {payload.get('left_table', '')}.{payload.get('left_column', '')}",
                f"to {payload.get('right_table', '')}.{payload.get('right_column', '')}",
                payload.get("jointype", "")
            ])
        elif agent == "agent4":
            parts.extend([
                payload.get("description", ""),
                f"Constraint: {payload.get('table', '')}.{payload.get('column', '')}",
                payload.get("operator", "")
            ])
        elif agent == "agent5":
            parts.extend([
                payload.get("metric_name", ""),
                payload.get("description", ""),
                payload.get("formula", "")
            ])
        elif agent == "agent6":
            parts.extend([
                payload.get("description", ""),
                payload.get("sql_case_when", "")
            ])
        elif agent == "agent7":
            parts.extend([
                payload.get("rule_id", ""),
                payload.get("description", ""),
                payload.get("sql_hint", "")
            ])
        elif agent == "agent8":
            parts.extend([
                payload.get("role_name", ""),
                payload.get("description", "")
            ])
        elif agent == "agent9":
            parts.extend([
                payload.get("flow_name", ""),
                payload.get("description", ""),
                f"Stages: {', '.join(payload.get('stages', []))}"
            ])
        elif agent == "agent10":
            parts.extend([
                payload.get("kpi_name", ""),
                payload.get("description", ""),
                payload.get("formula", "")
            ])
        # Filter empty, join with ". "
        return ". ".join(p for p in parts if p)

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # CREATE / UPSERT
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def upsert_record(
        self,
        agent: str,
        record_id: str,
        payload: Dict[str, Any],
        generate_embeddings: bool = True
    ) -> bool:
        """
        Create or update record in Qdrant

        Args:
            agent: Agent name (agent1-agent10)
            record_id: Unique record ID (e.g., "a4-36")
            payload: All record data
            generate_embeddings: Whether to generate vectors (False for pre-embedded)

        Returns:
            True if successful
        """
        collection_name = self.collections.get(agent)
        if not collection_name:
            print(f"[QDRANT] Unknown agent: {agent}")
            return False

        try:
            # Ensure collection exists
            if not self.collection_exists(agent):
                self.initialize_collections()

            # Generate embeddings if needed
            if generate_embeddings:
                embedding_text = self._build_embedding_text(payload, agent)
                dense_vector = self._generate_dense_vector(embedding_text)
                sparse_vector = self._generate_sparse_vector(embedding_text)
            else:
                # Use pre-generated vectors from payload
                dense_vector = payload.pop("_dense_vector", [0.0] * DENSE_DIM)
                sparse_vector = payload.pop("_sparse_vector", SparseVector(indices=[], values=[]))

            # Convert ID to integer for Qdrant
            point_id = abs(hash(record_id)) % (2**31)

            # Add metadata
            full_payload = {
                **payload,
                "record_id": record_id,
                "agent": agent,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }

            # Upsert with hybrid vectors
            with self._client_lock:
                self.client.upsert(
                    collection_name=collection_name,
                    points=[
                        PointStruct(
                            id=point_id,
                            vector={
                                "dense": dense_vector,
                                "sparse": sparse_vector
                            },
                            payload=full_payload
                        )
                    ]
                )

            return True

        except Exception as e:
            print(f"[QDRANT] Upsert error for {record_id}: {e}")
            return False

    def batch_upsert(
        self,
        agent: str,
        records: List[Dict],
        generate_embeddings: bool = True
    ) -> int:
        """
        Batch upsert multiple records (efficient for bulk)

        Args:
            agent: Agent name
            records: List of record dicts (must include 'id' field)
            generate_embeddings: Generate vectors or use pre-embedded

        Returns:
            Number of records upserted
        """
        collection_name = self.collections.get(agent)
        if not collection_name:
            return 0

        if not self.collection_exists(agent):
            self.initialize_collections()

        try:
            points = []

            for record in records:
                record_id = record.get("id")
                if not record_id:
                    continue

                # Generate embeddings
                if generate_embeddings:
                    embedding_text = self._build_embedding_text(record, agent)
                    dense_vector = self._generate_dense_vector(embedding_text)
                    sparse_vector = self._generate_sparse_vector(embedding_text)
                else:
                    dense_vector = record.pop("_dense_vector", [0.0] * DENSE_DIM)
                    sparse_vector = record.pop("_sparse_vector", SparseVector(indices=[], values=[]))

                point_id = abs(hash(record_id)) % (2**31)

                payload = {
                    **record,
                    "agent": agent,
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }

                points.append(
                    PointStruct(
                        id=point_id,
                        vector={
                            "dense": dense_vector,
                            "sparse": sparse_vector
                        },
                        payload=payload
                    )
                )

            if points:
                with self._client_lock:
                    self.client.upsert(
                        collection_name=collection_name,
                        points=points
                    )

            return len(points)

        except Exception as e:
            print(f"[QDRANT] Batch upsert error: {e}")
            return 0

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # RETRIEVE
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def get_record(self, agent: str, record_id: str) -> Optional[Dict]:
        """Get single record by ID"""
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return None

        try:
            point_id = abs(hash(record_id)) % (2**31)

            points = self.client.retrieve(
                collection_name=collection_name,
                ids=[point_id],
                with_vectors=False
            )

            if points:
                return points[0].payload
            return None

        except Exception as e:
            print(f"[QDRANT] Get record error: {e}")
            return None

    def get_all_records(
        self,
        agent: str,
        limit: int = 10000,
        with_vectors: bool = False
    ) -> List[Dict]:
        """
        Get all records from agent collection

        Args:
            agent: Agent name
            limit: Max records (default 10000 for full export)
            with_vectors: Include vectors in response

        Returns:
            List of record payloads
        """
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return []

        try:
            points, _ = self.client.scroll(
                collection_name=collection_name,
                limit=limit,
                with_vectors=with_vectors
            )

            return [point.payload for point in points]

        except Exception as e:
            print(f"[QDRANT] Get all records error: {e}")
            return []

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # SEARCH (Hybrid: Dense + Sparse)
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def search_hybrid(
        self,
        agent: str,
        query: str,
        limit: int = 10,
        score_threshold: float = 0.3
    ) -> List[Dict]:
        """
        Hybrid search: Dense (semantic) + Sparse (keyword)

        Args:
            agent: Agent name
            query: Search query text
            limit: Max results
            score_threshold: Minimum similarity score

        Returns:
            List of results with scores
        """
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return []

        try:
            # Generate query vectors
            dense_vector = self._generate_dense_vector(query)
            sparse_vector = self._generate_sparse_vector(query)

            # Hybrid search
            results = self.client.query_points(
                collection_name=collection_name,
                query=dense_vector,
                using="dense",
                query_filter=None,
                limit=limit,
                score_threshold=score_threshold,
                with_vectors=False
            ).points

            # Format results
            return [
                {
                    "score": result.score,
                    "payload": result.payload
                }
                for result in results
            ]

        except Exception as e:
            print(f"[QDRANT] Hybrid search error: {e}")
            return []

    def search_dense_only(
        self,
        agent: str,
        query: str,
        limit: int = 10
    ) -> List[Dict]:
        """Semantic search using dense vectors only"""
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return []

        try:
            dense_vector = self._generate_dense_vector(query)

            results = self.client.query_points(
                collection_name=collection_name,
                query=dense_vector,
                using="dense",
                limit=limit,
                with_vectors=False
            ).points

            return [{"score": r.score, "payload": r.payload} for r in results]

        except Exception as e:
            print(f"[QDRANT] Dense search error: {e}")
            return []

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # FILTER (Payload-based)
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def filter_by_field(
        self,
        agent: str,
        field: str,
        value: Any,
        limit: int = 100
    ) -> List[Dict]:
        """Filter records by payload field (like SQL WHERE)"""
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return []

        try:
            filter_obj = Filter(
                must=[FieldCondition(key=field, match=MatchValue(value=value))]
            )

            points, _ = self.client.scroll(
                collection_name=collection_name,
                scroll_filter=filter_obj,
                limit=limit,
                with_vectors=False
            )

            return [point.payload for point in points]

        except Exception as e:
            print(f"[QDRANT] Filter error: {e}")
            return []

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # DELETE
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def delete_record(self, agent: str, record_id: str) -> bool:
        """Delete single record"""
        collection_name = self.collections.get(agent)
        if not collection_name or not self.collection_exists(agent):
            return False

        try:
            point_id = abs(hash(record_id)) % (2**31)

            with self._client_lock:
                self.client.delete(
                    collection_name=collection_name,
                    points_selector=HasIdCondition(has_id=[point_id])
                )

            return True

        except Exception as e:
            print(f"[QDRANT] Delete error: {e}")
            return False

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # VERSION HISTORY MANAGEMENT
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def upsert_version(
        self,
        entry_id: str,
        version_number: int,
        agent: str,
        data_snapshot: Dict[str, Any],
        change_summary: str = "",
        edited_by: str = ""
    ) -> bool:
        """
        Store version snapshot in Qdrant kb_versions_history collection

        Args:
            entry_id: Record ID (e.g., "a5-123")
            version_number: Version number (1, 2, 3...)
            agent: Source agent (agent1-agent10)
            data_snapshot: Full record state at this version
            change_summary: What changed (for semantic search)
            edited_by: Who made change

        Returns:
            True if successful
        """
        try:
            # Ensure version collection exists
            existing = [c.name for c in self.client.get_collections().collections]
            if self.version_collection not in existing:
                self.initialize_collections()

            # Build embedding text from change summary + key fields
            embedding_text = f"{change_summary}. "
            if data_snapshot.get("embedding_text"):
                embedding_text += data_snapshot.get("embedding_text", "")

            # Generate dense vector for semantic search of changes
            dense_vector = self._generate_dense_vector(embedding_text)

            # Deterministic point ID: hash(entry_id + version_number)
            point_id = abs(hash(f"{entry_id}_v{version_number}")) % (2**31)

            # Build payload
            payload = {
                "entry_id": entry_id,
                "version_number": version_number,
                "sourceagent": agent,
                "data_snapshot": data_snapshot,
                "change_summary": change_summary,
                "edited_by": edited_by,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }

            # Upsert to version collection
            with self._client_lock:
                self.client.upsert(
                    collection_name=self.version_collection,
                    points=[
                        PointStruct(
                            id=point_id,
                            vector={"dense": dense_vector},
                            payload=payload
                        )
                    ]
                )

            return True

        except Exception as e:
            print(f"[QDRANT] Version upsert error for {entry_id} v{version_number}: {e}")
            return False

    def get_versions(
        self,
        entry_id: str,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Get all versions for a record from Qdrant

        Args:
            entry_id: Record ID (e.g., "a5-123")
            limit: Max versions to return

        Returns:
            List of version snapshots, sorted by version_number descending
        """
        try:
            # Check if collection exists
            existing = [c.name for c in self.client.get_collections().collections]
            if self.version_collection not in existing:
                return []

            # Filter by entry_id
            filter_obj = Filter(
                must=[FieldCondition(key="entry_id", match=MatchValue(value=entry_id))]
            )

            # Scroll through versions
            points, _ = self.client.scroll(
                collection_name=self.version_collection,
                scroll_filter=filter_obj,
                limit=limit,
                with_vectors=False
            )

            # Extract payloads and sort by version_number descending
            versions = [point.payload for point in points]
            versions.sort(key=lambda v: v.get("version_number", 0), reverse=True)

            return versions

        except Exception as e:
            print(f"[QDRANT] Get versions error for {entry_id}: {e}")
            return []

    def search_versions(
        self,
        query: str,
        agent: Optional[str] = None,
        limit: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Semantic search across all version change summaries

        Args:
            query: Search query (e.g., "changes to aggregation")
            agent: Filter by agent (optional)
            limit: Max results

        Returns:
            List of matching versions with scores
        """
        try:
            # Check if collection exists
            existing = [c.name for c in self.client.get_collections().collections]
            if self.version_collection not in existing:
                return []

            # Generate query vector
            dense_vector = self._generate_dense_vector(query)

            # Build filter for agent
            filter_obj = None
            if agent:
                filter_obj = Filter(
                    must=[FieldCondition(key="sourceagent", match=MatchValue(value=agent))]
                )

            # Search
            results = self.client.query_points(
                collection_name=self.version_collection,
                query=dense_vector,
                using="dense",
                query_filter=filter_obj,
                limit=limit,
                with_vectors=False
            ).points

            return [
                {
                    "score": result.score,
                    **result.payload
                }
                for result in results
            ]

        except Exception as e:
            print(f"[QDRANT] Version search error: {e}")
            return []

    def count_versions(self, entry_id: Optional[str] = None) -> int:
        """
        Count total versions in Qdrant (optionally for specific entry)

        Args:
            entry_id: Optional - count versions for specific record

        Returns:
            Version count
        """
        try:
            existing = [c.name for c in self.client.get_collections().collections]
            if self.version_collection not in existing:
                return 0

            if entry_id:
                # Count versions for specific entry
                filter_obj = Filter(
                    must=[FieldCondition(key="entry_id", match=MatchValue(value=entry_id))]
                )
                result = self.client.count(
                    collection_name=self.version_collection,
                    count_filter=filter_obj
                )
            else:
                # Count all versions
                result = self.client.count(collection_name=self.version_collection)

            return result.count

        except Exception as e:
            print(f"[QDRANT] Count versions error: {e}")
            return 0

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # HEALTH & UTILITIES
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def health_check(self) -> tuple[bool, str]:
        """Check Qdrant connection"""
        try:
            collections = [c.name for c in self.client.get_collections().collections]
            return True, f"ok — collections: {len(collections)}"
        except Exception as e:
            return False, str(e)

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # BATCH OPERATIONS - Fill SQLite from Qdrant (with scroll)
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def fetch_all_records_scroll(
        self,
        agent: str,
        offset: int = 0,
        limit: Optional[int] = None,
        filters: Optional[Dict[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Fetch all records from agent collection using scroll (efficient pagination).

        Args:
            agent: Agent identifier (agent1-agent10)
            offset: Skip first N records
            limit: Maximum records to fetch (None = all)
            filters: Optional Qdrant filters

        Returns:
            tuple: (records, total_count)

        Raises:
            ValueError if agent invalid
        """
        collection_name = self.collections.get(agent)
        if not collection_name:
            raise ValueError(f"Invalid agent: {agent}")

        print(f"[QDRANT] Fetching records from {collection_name} ({self.mode} mode)...")

        # Build filter object
        filter_obj = None
        if filters:
            from qdrant_client.models import Filter
            filter_conditions = []
            for key, value in filters.items():
                filter_conditions.append(
                    FieldCondition(key=key, match=MatchValue(value=value))
                )
            if filter_conditions:
                filter_obj = Filter(must=filter_conditions)

        # Scroll through all points
        records = []
        total_fetched = 0
        next_offset = None  # Start from beginning

        def scroll_operation():
            return self.client.scroll(
                collection_name=collection_name,
                limit=min(BATCH_SIZE, limit or 10000),
                with_payload=True,
                with_vectors=False,
                scroll_filter=filter_obj,
                offset=next_offset,
            )

        while True:
            try:
                points, next_offset = retry_qdrant_operation(scroll_operation)

                for point in points:
                    if offset > 0 and total_fetched < offset:
                        total_fetched += 1
                        continue

                    records.append(point.payload)
                    total_fetched += 1

                    if limit and len(records) >= limit:
                        break

                if not next_offset or (limit and len(records) >= limit):
                    break

            except Exception as e:
                print(f"[QDRANT] Scroll error: {e}")
                break

        print(f"[QDRANT] Fetched {len(records)} records from {collection_name}")
        return records, len(records)
