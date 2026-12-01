import asyncio
import os
import re
import time
import uuid
import yaml
import json
import logging
from io import BytesIO
from typing import List, Dict, Any, Optional

from qdrant_client import QdrantClient
from qdrant_client.models import PointStruct, VectorParams, Distance, Filter, FieldCondition, MatchValue, PointIdsList
from knowledge_base.storage.qdrant_timeouts import qdrant_timeout as _qdrant_timeout
from google import genai
from google.genai import types
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader
import docx
from yaml.constructor import SafeConstructor
from services.runtime_settings import get_gemini_api_key

class DuplicateListMergingLoader(yaml.SafeLoader):
    """Custom loader that merges duplicate keys (like multiple 'entities:') instead of overwriting."""
    pass

def construct_mapping_with_merge(loader, node, deep=False):
    loader.flatten_mapping(node)
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        value = loader.construct_object(value_node, deep=deep)
        
        if key in mapping:
            # If the key already exists and both are lists (like 'entities'), merge them!
            if isinstance(mapping[key], list) and isinstance(value, list):
                mapping[key].extend(value)
            else:
                # If they aren't lists, group them into a list as a fallback
                if not isinstance(mapping[key], list):
                    mapping[key] = [mapping[key]]
                mapping[key].append(value)
        else:
            mapping[key] = value
    return mapping

# Tell our custom loader to use this new mapping logic
DuplicateListMergingLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    construct_mapping_with_merge
)

# Override the YAML boolean resolver to preserve 'yes'/'no'/'on'/'off' as strings.
# Standard YAML 1.1 converts these to True/False, but our schema uses them as literal strings.
# We must patch yaml_implicit_resolvers AFTER copying from the parent, then filter out
# the original bool tag entries for 'y/Y/n/N/o/O' start chars to stop YAML coercing them.
import copy
DuplicateListMergingLoader.yaml_implicit_resolvers = copy.deepcopy(yaml.SafeLoader.yaml_implicit_resolvers)

_BOOL_ONLY_RE = re.compile(r'^(?:true|True|TRUE|false|False|FALSE)$')
_BOOL_TAG = 'tag:yaml.org,2002:bool'

# For each start character that the bool resolver is registered on, replace the bool rule
# so that ONLY true/false match — not yes/no/on/off
for _ch in list(DuplicateListMergingLoader.yaml_implicit_resolvers.keys()):
    DuplicateListMergingLoader.yaml_implicit_resolvers[_ch] = [
        (tag, regexp) if tag != _BOOL_TAG else (tag, _BOOL_ONLY_RE)
        for tag, regexp in DuplicateListMergingLoader.yaml_implicit_resolvers[_ch]
    ]


logger = logging.getLogger(__name__)

VECTOR_SIZE = 768
EMBEDDING_MODEL = "gemini-embedding-001"
COLLECTION_NAME = "sql_context_knowledge_base"
BATCH_SIZE = 100 # Gemini allows up to roughly 100 embeddings per request in some tiers
_MAX_EMBED_RETRIES = 5

_qdrant_client: Optional[QdrantClient] = None


def _create_qdrant_client() -> QdrantClient:
    """Create the configured Qdrant client without silent storage fallback."""
    from config.settings import QDRANT_API_KEY, QDRANT_MODE, QDRANT_URL

    mode = str(QDRANT_MODE or "remote").strip().lower()
    if mode in {"memory", "in-memory"}:
        logger.warning("Qdrant: explicit in-memory mode enabled")
        return QdrantClient(":memory:")
    if mode != "remote":
        raise RuntimeError(f"Unsupported QDRANT_MODE={QDRANT_MODE!r}")
    if not QDRANT_URL:
        raise RuntimeError("QDRANT_URL is required when QDRANT_MODE=remote")

    try:
        client = QdrantClient(
            url=QDRANT_URL,
            api_key=QDRANT_API_KEY,
            timeout=_qdrant_timeout(),
        )
        client.get_collections()
        logger.info("Qdrant: connected to %s", QDRANT_URL)
        return client
    except Exception as exc:
        logger.error("Qdrant at %s unreachable (%s)", QDRANT_URL, exc)
        raise RuntimeError(f"Qdrant at {QDRANT_URL} is unreachable") from exc


def get_qdrant_client() -> QdrantClient:
    """Get or create the configured singleton Qdrant client."""
    global _qdrant_client
    if _qdrant_client is None:
        _qdrant_client = _create_qdrant_client()
    return _qdrant_client

def init_qdrant_collection():
    """Ensures our collection exists. Called on module load or manually."""
    client = get_qdrant_client()
    if not client.collection_exists(COLLECTION_NAME):
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
        )

def _get_genai_client() -> genai.Client:
    api_key = get_gemini_api_key()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not configured in superadmin runtime settings.")
    return genai.Client(api_key=api_key)

def get_gemini_embeddings(
    texts: List[str],
    task_type: str = "RETRIEVAL_DOCUMENT",
) -> List[List[float]]:
    """Fetches embeddings from Google's Gemini API in batches.

    Args:
        texts: Texts to embed.
        task_type: Gemini embedding task type.
            Use "RETRIEVAL_DOCUMENT" when storing documents (default).
            Use "RETRIEVAL_QUERY" when embedding a search query — Gemini uses
            an asymmetric model and the two task types produce vectors in
            different subspaces; mixing them degrades cosine similarity.
    """
    if not texts:
        return []

    # Sanitize inputs: replace empty or blank texts with a placeholder to prevent Gemini 400 error
    sanitized_texts = []
    for t in texts:
        if not t or not t.strip():
            fallback = "query" if task_type == "RETRIEVAL_QUERY" else "document"
            sanitized_texts.append(fallback)
        else:
            sanitized_texts.append(t)

    from services.embed_rate_limiter import sync_acquire_embed_quota

    client = _get_genai_client()
    all_embeddings = []

    for i in range(0, len(sanitized_texts), BATCH_SIZE):
        batch = sanitized_texts[i:i + BATCH_SIZE]
        sync_acquire_embed_quota(len(batch))
        last_error = None
        for attempt in range(_MAX_EMBED_RETRIES):
            try:
                response = client.models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=batch,
                    config=types.EmbedContentConfig(
                        task_type=task_type,
                        output_dimensionality=VECTOR_SIZE
                    )
                )
                for emb in response.embeddings:
                    all_embeddings.append(emb.values)
                last_error = None
                break
            except Exception as e:
                last_error = e
                err_str = str(e)
                is_rate_limit = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str
                if is_rate_limit and attempt < _MAX_EMBED_RETRIES - 1:
                    wait_s = min(2 ** attempt * 2, 30)
                    logger.warning(
                        "Embedding rate limited for batch %s (attempt %s/%s), retrying in %ss",
                        i, attempt + 1, _MAX_EMBED_RETRIES, wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                logger.error(f"Error fetching embeddings for batch {i}: {e}")
                raise
        if last_error is not None:
            raise last_error
    return all_embeddings

def process_structured_schema(content: bytes) -> List[Dict[str, Any]]:
    """Bundles all table-specific and global rules into a single, comprehensive master chunk per table.
    Includes robust handling for 'loose' YAML structures common in manual uploads.
    """
    try:
        content_str = content.decode('utf-8', errors='ignore').replace('\t', '  ')
        # Normalize Windows/Mac line endings to standard UNIX newlines
        content_str = content_str.replace('\r\n', '\n').replace('\r', '\n')
    except Exception as e:
        logger.error(f"Failed to decode content: {e}")
        return []

    data = None
    try:
        # 1. Attempt standard parse first
        data = yaml.load(content_str, Loader=DuplicateListMergingLoader)
    except Exception as first_err:
        logger.info(f"Standard YAML parse failed: {first_err}. Attempting structural pre-processor.")
        # 2. Structural Pre-Processor:
        # These YAML files use an invalid mixed-root pattern where root-level list items
        # (entities like "- name: proposals") are mixed with top-level mapping keys
        # (like "relationships:", "metrics:", etc.)
        # Fix: Detect the boundary and wrap only the leading list items in an "entities:" key.
        # Also sanitize known inline-annotation patterns that YAML cannot handle.
        
        # Step A: Pre-sanitize content-level YAML errors before structural wrapping
        
        # 1. Strip trailing text after flow sequences: `key: [v1, v2] - SOME TEXT`
        # YAML 1.1 strictly forbids text after the close bracket, treating ` - ` as a new block list.
        sanitized = re.sub(r'(\])\s*-\s+.*$', r'\1', content_str, flags=re.MULTILINE)
        sanitized = re.sub(r'(\])[ \t]+(?![#\n]).*$', r'\1', sanitized, flags=re.MULTILINE)
        
        # 2. Fix unquoted arrow mappings like `proposal.status -> module_status`
        # YAML sees a string without `:` or `- ` and assumes it's a key, failing when it hits EOF or `- name:`
        # We prepend `logic: ` so they become a valid dictionary key-value pair, preserving the rule cleanly.
        def _quote_arrow(m):
            return f'{m.group(1)}logic: "{m.group(2).strip()}"'
        sanitized = re.sub(
            r'^(\s+)(?!-\s+)([^:\n\r]*->[^:\n\r]+)$',
            _quote_arrow,
            sanitized,
            flags=re.MULTILINE
        )
        
        lines = sanitized.split('\n')
        
        # Step B: Find where the root-level list ends (i.e., where we see a bare top-level key like "relationships:")
        # A root-level key is a line starting with a non-whitespace, non-list char that has ':'
        TOP_LEVEL_KEYS = {'relationships', 'metrics', 'business_definitions', 'ai_rules', 'rules', 'join_graph', 'entities'}
        
        entity_lines = []
        rest_lines = []
        in_leading_list = False
        
        for line in lines:
            stripped = line.strip()
            if not stripped:
                # Keep blank lines in the current section
                if in_leading_list:
                    entity_lines.append(line)
                else:
                    rest_lines.append(line)
                continue
            
            # Detect if this is a bare top-level section key (no indentation, ends with ':')
            is_top_level_key = (not line[0].isspace() and ':' in line and 
                                line.split(':')[0].strip() in TOP_LEVEL_KEYS)
            
            if not in_leading_list and line.startswith('- '):
                in_leading_list = True
            
            if is_top_level_key and line.split(':')[0].strip() != 'entities':
                # We hit a new top-level section, stop adding to entity_lines
                in_leading_list = False
                rest_lines.append(line)
            elif in_leading_list:
                entity_lines.append(line)
            else:
                rest_lines.append(line)
        
        # Reconstruct: wrap entity lines in "entities:" and add 2 spaces of indentation
        fixed_parts = []
        if entity_lines:
            fixed_parts.append("entities:")
            for el in entity_lines:
                fixed_parts.append("  " + el if el.strip() else el)
        
        fixed_parts.extend(rest_lines)
        fixed_content = '\n'.join(fixed_parts)
        
        try:
            data = yaml.load(fixed_content, Loader=DuplicateListMergingLoader)
            logger.info("Structural pre-processor fix successful — full structured data restored.")
        except Exception as second_err:
            logger.warning(f"Structural fix failed ({second_err}). Falling back to plain text.")
            data = None


    # Guard: If parsing fully failed, fall back to plain text so no data is lost
    if data is None or not isinstance(data, dict):
        logger.warning("All YAML parsing attempts failed. Falling back to plain text.")
        return process_unstructured_text(content_str, "yaml_schema_fallback")
    
    chunks = []
    
    # 1. Extract all root-level configurations from the YAML
    global_relationships = data.get('relationships', []) or []
    global_metrics = data.get('metrics', []) or []
    global_biz_defs = data.get('business_definitions', []) or []
    global_ai_rules = data.get('ai_rules', data.get('rules', [])) or []
    join_graph = data.get('join_graph', {}) or {}

    # 2. Iterate through each entity (table) to build its Master Profile
    for entity in (data.get('entities', []) or []):
        table_name = entity.get('table', entity.get('name', 'unknown_table'))
        
        # Filter relationships relevant to this specific table
        table_rels = [
            rel for rel in global_relationships 
            if table_name in str(rel.get('from', '')) or table_name in str(rel.get('to', ''))
        ]
        
        # Filter metrics relevant to this specific table
        table_metrics = [
            metric for metric in global_metrics 
            if metric.get('entity') == table_name or metric.get('base_table') == table_name
        ]

        # Construct the comprehensive Master Profile for the table
        table_master_profile = {
            "type": "table_master_profile",
            "table_name": table_name,
            "description": entity.get('description', 'N/A'),
            "primary_key": entity.get('primary_key', 'N/A'),
            "grain": entity.get('grain', 'N/A'),
            
            # Inject all specific details directly into the table's main chunk
            "default_filters": entity.get('default_filters', []),
            "dimensions": entity.get('dimensions', []),
            "derived_dimensions": entity.get('derived_dimensions', []),
            
            # Attach the filtered metrics, relationships, and joins
            "metrics": table_metrics,
            "relationships": table_rels,
            "frequently_joins_with": join_graph.get(table_name, []),
            
            # Attach global rules to every table so they are NEVER missed
            "business_definitions": global_biz_defs,
            "ai_rules": global_ai_rules
        }
        
        # Append the massive, rich chunk
        chunks.append({
            "text": json.dumps(table_master_profile, indent=2), 
            "metadata": {
                "source_type": "structured", 
                "table": table_name, 
                "type": "table_master_profile"
            }
        })

    # 3. Fallback: If no entities exist but there are global rules, store them separately
    if not data.get('entities') and (global_biz_defs or global_ai_rules or global_metrics):
         global_profile = {
             "type": "global_schema_rules",
             "business_definitions": global_biz_defs,
             "ai_rules": global_ai_rules,
             "metrics": global_metrics,
             "relationships": global_relationships
         }
         chunks.append({
            "text": json.dumps(global_profile, indent=2),
            "metadata": {
                "source_type": "structured",
                "type": "global_schema_rules"
            }
        })

    return chunks

def process_unstructured_text(text: str, source_type: str) -> List[Dict[str, Any]]:
    """Standard recursive chunking for PDFs and DOCX."""
    if not text.strip():
        return []
    splitter = RecursiveCharacterTextSplitter(chunk_size=800, chunk_overlap=100)
    raw_chunks = splitter.split_text(text)
    return [{"text": chunk, "metadata": {"source_type": source_type, "type": "unstructured_text"}} for chunk in raw_chunks]

def extract_pdf(content: bytes) -> str:
    reader = PdfReader(BytesIO(content))
    return " ".join([page.extract_text() for page in reader.pages if page.extract_text()])

def extract_docx(content: bytes) -> str:
    doc = docx.Document(BytesIO(content))
    return " ".join([paragraph.text for paragraph in doc.paragraphs])

def delete_company_documents(company_code: str):
    """Deletes existing vector chunks for a specific company code"""
    try:
        get_qdrant_client().delete(
            collection_name=COLLECTION_NAME,
            points_selector=Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code))
                ]
            )
        )
        logger.info(f"Deleted existing documents for company: {company_code}")
    except Exception as e:
        logger.error(f"Error deleting documents for {company_code}: {e}")

def delete_file_embeddings(company_code: str, filename: str):
    """Deletes vector chunks for a specific file within a company."""
    try:
        get_qdrant_client().delete(
            collection_name=COLLECTION_NAME,
            points_selector=Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    FieldCondition(key="filename", match=MatchValue(value=filename))
                ]
            )
        )
        logger.info(f"Deleted embeddings for file '{filename}' (company: {company_code})")
    except Exception as e:
        logger.error(f"Error deleting embeddings for {filename} ({company_code}): {e}")

def delete_embeddings_by_source(company_code: str, source_ref: str):
    """Deletes vector chunks for a stable source reference within a company."""
    if not source_ref:
        return
    try:
        get_qdrant_client().delete(
            collection_name=COLLECTION_NAME,
            points_selector=Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                    FieldCondition(key="source_ref", match=MatchValue(value=source_ref)),
                ]
            )
        )
        logger.info(f"Deleted embeddings for source_ref '{source_ref}' (company: {company_code})")
    except Exception as e:
        logger.error(f"Error deleting embeddings for source_ref '{source_ref}' ({company_code}): {e}")

def process_and_store_file(
    company_code: str,
    filename: str,
    content: bytes,
    *,
    source_ref: Optional[str] = None,
    file_key: Optional[str] = None,
    document_id: Optional[int] = None,
):
    """Parses, chunks, vectorizes, and stores in Qdrant with source-level idempotency."""
    ext = filename.split('.')[-1].lower()
    chunks = []

    try:
        if source_ref:
            # Ensure re-indexing the same source replaces prior vectors instead of duplicating.
            delete_embeddings_by_source(company_code, source_ref)

        if ext in ['yaml', 'yml', 'json']:
            chunks = process_structured_schema(content)
        elif ext == 'pdf':
            text = extract_pdf(content)
            chunks = process_unstructured_text(text, ext)
        elif ext in ['doc', 'docx']:
            text = extract_docx(content)
            chunks = process_unstructured_text(text, ext)
        elif ext in ['txt', 'md', 'csv', 'sql']:
            chunks = process_unstructured_text(content.decode('utf-8', errors='ignore'), ext)
        else:
            # Fallback to pure text extraction (like the old document_context.py supported somewhat)
            chunks = process_unstructured_text(content.decode('utf-8', errors='ignore'), ext)

        if not chunks:
            logger.warning(f"No valid chunks extracted from {filename} for {company_code}.")
            return

        texts = [chunk["text"] for chunk in chunks]
        embeddings = get_gemini_embeddings(texts)

        points = []
        for i, chunk in enumerate(chunks):
            metadata = {
                **chunk["metadata"],
                "filename": filename,
                "company_code": company_code,
                "source_ref": source_ref,
                "file_key": file_key,
                "document_id": document_id,
            }
            points.append(
                PointStruct(
                    id=str(uuid.uuid4()),
                    vector=embeddings[i],
                    payload={"text": chunk["text"], **metadata}
                )
            )

        get_qdrant_client().upsert(
            collection_name=COLLECTION_NAME,
            points=points
        )
        logger.info(f"Successfully processed and stored {len(points)} chunks for {filename} ({company_code}).")

    except Exception as e:
        logger.error(f"Error processing {filename} for {company_code}: {str(e)}")
        raise

def search_context(company_code: str, query: str, top_k: int = 5) -> str:
    """Embeds user query and fetches top K most relevant chunks, optimized for Master Profiles."""
    if not query.strip():
        return ""
        
    try:
        client = _get_genai_client()
        response = client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=query,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=VECTOR_SIZE
            )
        )
        query_vector = response.embeddings[0].values

        # Fetch slightly more chunks (top_k=7) to ensure we get both Table Profiles and Text docs
        query_response = get_qdrant_client().query_points(
            collection_name=COLLECTION_NAME,
            query=query_vector,
            query_filter=Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code))
                ]
            ),
            limit=top_k
        )
        
        search_result = query_response.points
        if not search_result:
            return ""
            
        context_parts = []
        seen_tables = set()
        seen_texts = set()
        
        for hit in search_result:
            payload = hit.payload or {}
            text = payload.get("text", "")
            source = payload.get("filename", "unknown source")
            chunk_type = payload.get("type", "unknown_type")
            table_name = payload.get("table")
            
            if not text or text in seen_texts:
                continue
                
            seen_texts.add(text)

            # If this is a Table Master Profile, ensure we only load it once per query 
            # (prevents blowing up the context window if Qdrant returns multiple versions somehow)
            if chunk_type == "table_master_profile" and table_name:
                if table_name in seen_tables:
                    continue
                seen_tables.add(table_name)
                context_parts.append(f"--- [SCHEMA PROFILE: {table_name}] (Source: {source}) ---\n{text}\n")
            
            # If it's the global rules chunk
            elif chunk_type == "global_schema_rules":
                context_parts.append(f"--- [GLOBAL SCHEMA RULES] (Source: {source}) ---\n{text}\n")
                
            # If it's a standard unstructured document (PDF, Word doc)
            else:
                context_parts.append(f"--- [DOCUMENT EXCERPT] (Source: {source}) ---\n{text}\n")
                
        return "\n\n".join(context_parts)
        
    except Exception as e:
        logger.error(f"Vector search failed for {company_code}: {str(e)}")
        return ""


def has_company_vectors(company_code: str) -> bool:
    """
    Fast existence check to confirm whether local Qdrant contains any vectors
    for the given company code.
    """
    if not company_code:
        return False
    try:
        points, _ = get_qdrant_client().scroll(
            collection_name=COLLECTION_NAME,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code))
                ]
            ),
            limit=1,
            with_payload=False,
            with_vectors=False,
        )
        return bool(points)
    except Exception as e:
        logger.error(f"Failed company vector existence check for {company_code}: {e}")
        return False


# =============================================================================
# Training Example Management (Admin Query Playground)
# =============================================================================

def upsert_training_example(
    example_id: int,
    company_id: str,
    connection_id: int,
    question: str,
    sql_query: str,
    label: Optional[str] = None,
    is_active: bool = True,
    tables_used: Optional[list] = None,
    joins_used: Optional[list] = None,
    columns_used: Optional[list] = None,
    kb_tables: Optional[list] = None,
    kb_joins: Optional[list] = None,
    kb_metrics: Optional[list] = None,
    kb_constraints: Optional[list] = None,
    kb_derived_logic: Optional[list] = None,
    grounded_tables: Optional[list] = None,
    grounding_attempts: int = 0,
    confidence: Optional[dict] = None,
) -> None:
    try:
        embedding_text_parts = [f"Question: {question}"]
        if label:
            embedding_text_parts.append(f"Label: {label}")
        if tables_used:
            embedding_text_parts.append(f"Tables: {', '.join(tables_used)}")
        if columns_used:
            embedding_text_parts.append(f"Columns: {', '.join(str(c) for c in columns_used)}")
        if joins_used:
            join_tables = [j.get("table", "") if isinstance(j, dict) else str(j) for j in joins_used if j]
            join_tables = [t for t in join_tables if t]
            if join_tables:
                embedding_text_parts.append(f"Joins: {', '.join(join_tables)}")
        if kb_metrics:
            metric_names = [m.get("metric_name", "") if isinstance(m, dict) else str(m) for m in kb_metrics if m]
            metric_names = [n for n in metric_names if n]
            if metric_names:
                embedding_text_parts.append(f"Metrics: {', '.join(metric_names)}")
        embedding_text_parts.append(f"SQL Pattern: {sql_query}")
        embedding_text = "\n".join(embedding_text_parts)

        client = _get_genai_client()
        response = client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=embedding_text,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=VECTOR_SIZE
            )
        )
        vector = response.embeddings[0].values

        payload = {
            "doc_type": "training_example",
            "example_id": example_id,
            "company_id": company_id,
            "connection_id": connection_id,
            "question": question,
            "sql_query": sql_query,
            "label": label or "",
            "is_active": is_active,
            "tables_used": tables_used or [],
            "joins_used": joins_used or [],
            "columns_used": columns_used or [],
            "kb_tables": kb_tables or [],
            "kb_joins": kb_joins or [],
            "kb_metrics": kb_metrics or [],
            "kb_constraints": kb_constraints or [],
            "kb_derived_logic": kb_derived_logic or [],
            "grounded_tables": grounded_tables or [],
            "grounding_attempts": grounding_attempts,
            "confidence_score": (confidence or {}).get("score") or 0,
            "confidence_label": (confidence or {}).get("label") or "",
            "text": embedding_text,
        }

        # Training examples use IDs 1000000+ to avoid conflicts with other doc types
        point_id = 1000000 + example_id
        get_qdrant_client().upsert(
            collection_name=COLLECTION_NAME,
            points=[
                PointStruct(
                    id=point_id,
                    vector=vector,
                    payload=payload
                )
            ]
        )

        logger.info(f"Saved training example {example_id} to Qdrant (company: {company_id})")

    except Exception as e:
        logger.error(f"Failed to save training example {example_id} to Qdrant: {e}")
        raise


def search_training_examples(
    query: str,
    company_id: Optional[str] = None,
    connection_id: Optional[int] = None,
    top_k: int = 5,
    score_threshold: float = 0.7
) -> List[Dict[str, Any]]:
    """
    Semantic search for similar training examples using natural language.

    Args:
        query: Natural language search query
        company_id: Optional filter by company
        connection_id: Optional filter by database connection
        top_k: Maximum number of results to return
        score_threshold: Minimum similarity score (0.0 to 1.0)

    Returns:
        List of matching training examples with scores and metadata
    """
    if not query.strip():
        return []

    try:
        # Embed search query
        client = _get_genai_client()
        response = client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=query,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=VECTOR_SIZE
            )
        )
        query_vector = response.embeddings[0].values

        # Build filters
        filter_conditions = [
            FieldCondition(key="doc_type", match=MatchValue(value="training_example")),
            FieldCondition(key="is_active", match=MatchValue(value=True))
        ]

        if company_id:
            filter_conditions.append(
                FieldCondition(key="company_id", match=MatchValue(value=company_id))
            )

        if connection_id:
            filter_conditions.append(
                FieldCondition(key="connection_id", match=MatchValue(value=connection_id))
            )

        # Search Qdrant
        query_response = get_qdrant_client().query_points(
            collection_name=COLLECTION_NAME,
            query=query_vector,
            query_filter=Filter(must=filter_conditions),
            limit=top_k,
            score_threshold=score_threshold
        )

        # Format results
        results = []
        for hit in query_response.points:
            payload = hit.payload or {}
            results.append({
                "example_id": payload.get("example_id"),
                "company_id": payload.get("company_id"),
                "connection_id": payload.get("connection_id"),
                "question": payload.get("question"),
                "sql_query": payload.get("sql_query"),
                "label": payload.get("label") or None,
                "score": hit.score,
                "is_active": payload.get("is_active", True)
            })

        logger.info(f"Training example search returned {len(results)} results for query: '{query[:50]}...'")
        return results

    except Exception as e:
        logger.error(f"Training example search failed: {e}")
        return []


def delete_training_example(example_id: int) -> None:
    """
    Remove a training example from Qdrant (called when deactivated).

    Args:
        example_id: MySQL primary key from admin_query_training_examples table
    """
    try:
        point_id = 1000000 + example_id
        get_qdrant_client().delete(
            collection_name=COLLECTION_NAME,
            points_selector=[point_id]
        )
        logger.info(f"Deleted training example {example_id} from Qdrant")
    except Exception as e:
        logger.error(f"Failed to delete training example {example_id} from Qdrant: {e}")
        raise


def delete_context_rule(company_code: str, rule_id: str) -> None:
    """Remove a context rule (cr-{id}) from knowledge_base_{company_code} in Qdrant."""
    import uuid as _uuid
    try:
        collection = _context_kb_collection_name(company_code)
        point_uuid = str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"{company_code}:{rule_id}"))
        get_qdrant_client().delete(
            collection_name=collection,
            points_selector=[point_uuid],
        )
        logger.info("Deleted context rule %s (point_id=%s) from %s", rule_id, point_uuid, collection)
    except Exception as e:
        logger.error("Failed to delete context rule %s from %s: %s", rule_id, company_code, e)
        raise


# =============================================================================
# HITL KB — Qdrant-native CRUD for HITL agent records
# =============================================================================

def _hitl_point_id(company_code: str, agent_name: str, record_id: str) -> str:
    """Deterministic UUID5 point ID for a HITL record in knowledge_base_{company_code}."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{company_code}:{agent_name}:{record_id}"))


def upsert_hitl_record(
    company_code: str,
    agent_name: str,
    record_id: str,
    payload: dict,
    embedding_text: str,
) -> str:
    """Embed and upsert a HITL agent record to knowledge_base_{company_code}. Returns point_id."""
    init_context_kb_collection(company_code)
    collection = _context_kb_collection_name(company_code)
    client = _get_genai_client()
    response = client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=embedding_text or record_id,
        config=types.EmbedContentConfig(
            task_type="RETRIEVAL_DOCUMENT",
            output_dimensionality=VECTOR_SIZE,
        ),
    )
    vector = response.embeddings[0].values
    point_id = _hitl_point_id(company_code, agent_name, record_id)
    get_qdrant_client().upsert(
        collection_name=collection,
        points=[PointStruct(id=point_id, vector={"dense": vector}, payload=payload)],
    )
    logger.info("Upserted HITL %s/%s (point=%s) to %s", agent_name, record_id, point_id, collection)
    return point_id


def get_hitl_record(company_code: str, agent_name: str, record_id: str) -> Optional[dict]:
    """Retrieve a single HITL record payload from Qdrant."""
    collection = _context_kb_collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return None
    point_id = _hitl_point_id(company_code, agent_name, record_id)
    results = client.retrieve(collection_name=collection, ids=[point_id], with_payload=True)
    if not results:
        return None
    return results[0].payload


def scroll_hitl_by_agent(
    company_code: str,
    agent_name: str,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    """Paginated scroll of HITL records for one agent from knowledge_base_{company_code}."""
    collection = _context_kb_collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return {"total": 0, "items": []}

    agent_filter = Filter(must=[
        FieldCondition(key="sourceagent", match=MatchValue(value=agent_name)),
        FieldCondition(key="doc_type", match=MatchValue(value="hitl_record")),
    ])

    offset = None
    all_points = []
    while True:
        points, next_offset = client.scroll(
            collection_name=collection,
            scroll_filter=agent_filter,
            limit=250,
            with_payload=True,
            with_vectors=False,
            offset=offset,
        )
        all_points.extend(points)
        if not next_offset:
            break
        offset = next_offset

    all_points.sort(
        key=lambda p: (p.payload or {}).get("created_at", "") or "",
        reverse=True,
    )

    total = len(all_points)
    start = (page - 1) * page_size
    return {
        "total": total,
        "items": [p.payload for p in all_points[start: start + page_size]],
    }


def delete_hitl_record(company_code: str, agent_name: str, record_id: str) -> None:
    """Hard-delete a HITL record from knowledge_base_{company_code}."""
    collection = _context_kb_collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return
    point_id = _hitl_point_id(company_code, agent_name, record_id)
    client.delete(collection_name=collection, points_selector=[point_id])
    logger.info("Deleted HITL %s/%s (point=%s) from %s", agent_name, record_id, point_id, collection)


def list_hitl_record_ids(company_code: str) -> set[str]:
    """Every HITL record id that belongs to `company_code`.

    The version-history collection (`kb_versions_history`) is global -- one
    collection for the whole install, with no company field on the payload.
    The per-tenant record collection (`knowledge_base_{company_code}`) *is*
    tenant-scoped, so its record ids are the authority on which version
    snapshots belong to which tenant. Use this to filter the global
    collection down to one tenant.
    """
    from qdrant_client.models import Filter, FieldCondition, MatchValue

    collection = _context_kb_collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        return set()

    record_filter = Filter(must=[
        FieldCondition(key="doc_type", match=MatchValue(value="hitl_record")),
    ])
    ids: set[str] = set()
    offset = None
    try:
        while True:
            points, next_offset = client.scroll(
                collection_name=collection,
                scroll_filter=record_filter,
                limit=250,
                with_payload=True,
                with_vectors=False,
                offset=offset,
            )
            for point in points:
                payload = point.payload or {}
                record_id = payload.get("record_id") or payload.get("id")
                if record_id:
                    ids.add(str(record_id))
            if not next_offset:
                break
            offset = next_offset
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not list HITL record ids for %s: %s", company_code, exc)
        return set()
    return ids


def get_hitl_versions_from_qdrant(entry_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    """Retrieve version history for a HITL record from kb_versions_history collection."""
    from hitl.backend.qdrant_service import QdrantService
    try:
        svc = QdrantService()
        return svc.get_versions(entry_id=entry_id, limit=limit)
    except Exception as e:
        logger.error("Failed to get versions for %s: %s", entry_id, e)
        return []


def upsert_hitl_version(
    entry_id: str,
    version_number: int,
    agent: str,
    data_snapshot: dict,
    change_summary: str = "",
    edited_by: str = "",
) -> bool:
    """Write a version snapshot to kb_versions_history collection."""
    from hitl.backend.qdrant_service import QdrantService
    try:
        svc = QdrantService()
        return svc.upsert_version(
            entry_id=entry_id,
            version_number=version_number,
            agent=agent,
            data_snapshot=data_snapshot,
            change_summary=change_summary,
            edited_by=edited_by,
        )
    except Exception as e:
        logger.error("Failed to upsert version %s v%s: %s", entry_id, version_number, e)
        return False


# =============================================================================
# Context KB — per-company rule memory (company_code_contextKB)
# =============================================================================

def _context_kb_collection_name(company_code: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", company_code)
    return f"knowledge_base_{safe}"


def init_context_kb_collection(company_code: str) -> None:
    """Ensure the per-company knowledge_base collection exists in Qdrant."""
    collection = _context_kb_collection_name(company_code)
    client = get_qdrant_client()
    if not client.collection_exists(collection):
        client.create_collection(
            collection_name=collection,
            vectors_config={"dense": VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)},
        )
        logger.info("Created knowledge_base collection: %s", collection)


def _classify_kb_type(rule_text: str, question: str, sql_query: str) -> str:
    """Classify KB type from rule/question/SQL keywords. Mirrors the 10-agent taxonomy."""
    combined = f"{rule_text} {question} {sql_query}".lower()
    if any(k in combined for k in ["join", "left join", "right join", "inner join", "foreign key", "relationship between"]):
        return "join"
    if any(k in combined for k in ["kpi", "key performance indicator"]):
        return "kpi"
    if any(k in combined for k in ["sum(", "avg(", "count(", "min(", "max(", "aggregate", "aggregation", "total revenue", "total sales", "metric"]):
        return "metric"
    if any(k in combined for k in ["case when", "case\n", "derived column", "calculated column", "computed column", "output column"]):
        return "derived_logic"
    if any(k in combined for k in ["role", "access control", "permission", "user role", "match type", "role mapping"]):
        return "role_mapping"
    if any(k in combined for k in ["flow", "workflow", "stage", "status transition", "pipeline stage", "terminal state"]):
        return "flow"
    if any(k in combined for k in ["mandatory filter", "always filter", "required filter", "must filter", "constraint", "not null", "check constraint"]):
        return "constraint"
    if any(k in combined for k in ["column", "field", "datatype", "data type", "nullable", "column role"]):
        return "column"
    if any(k in combined for k in ["table name", "primary key", "table type", "table schema", "base table"]):
        return "table"
    return "business_rule"


def upsert_context_rule(
    company_code: str,
    connection_id: int,
    rule_id: str,
    rule_text: str,
    source_question: str,
    sql_query: str,
    extra_payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Embed and store a learned rule in the company's knowledge_base collection."""
    import datetime as _dt
    try:
        init_context_kb_collection(company_code)
        collection = _context_kb_collection_name(company_code)

        kb_type = _classify_kb_type(rule_text, source_question, sql_query)
        embedding_text = f"Rule: {rule_text}\nQuestion: {source_question}\nSQL: {sql_query}" if (source_question or sql_query) else f"Rule: {rule_text}"
        client = _get_genai_client()
        response = client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=embedding_text,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=VECTOR_SIZE,
            ),
        )
        vector = response.embeddings[0].values

        payload = {
            # KB-pipeline-compatible fields (read by NL agent grounding)
            "id": rule_id,
            "type": kb_type,
            "company_code": company_code,
            "sourceagent": "playground",
            "confidence": 0.9,
            "status": "accepted",
            "tags": [],
            "tables": [],
            "columns": [],
            "embedding_text": embedding_text,
            "structureddata": {
                "rule_id": rule_id,
                "rule_text": rule_text,
                "source_question": source_question,
                "sql_query": sql_query,
                "connection_id": connection_id,
            },
            # Flat fields kept for search_context_rules compatibility
            "doc_type": "context_rule",
            "rule_id": rule_id,
            "rule_text": rule_text,
            "source_question": source_question,
            "sql_query": sql_query,
            "connection_id": connection_id,
            "is_active": True,
            "text": embedding_text,
            "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat() + "Z",
        }
        # Merge caller-supplied extra fields (e.g. noted_at, sourceagent override)
        if extra_payload:
            payload.update(extra_payload)

        import uuid as _uuid
        point_uuid = str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"{company_code}:{rule_id}"))
        get_qdrant_client().upsert(
            collection_name=collection,
            points=[PointStruct(id=point_uuid, vector={"dense": vector}, payload=payload)],
        )
        logger.info("Upserted context rule %s (point_id=%s) to %s", rule_id, point_uuid, collection)
    except Exception as e:
        logger.error("Failed to upsert context rule to %s: %s", company_code, e)
        raise


def delete_context_rule(company_code: str, rule_id: str) -> bool:
    """Delete a context-rule point from the company's knowledge_base collection.

    Mirrors the deterministic UUID derivation used by upsert_context_rule, so
    callers only need to supply the original `rule_id` (e.g. feedback.qdrant_point_id).
    Returns True if a point with that derived UUID existed, False otherwise.
    Missing collection or missing point are NOT treated as errors — the function
    is idempotent so callers can safely use it on decline / regen-on-accepted.
    """
    import uuid as _uuid
    try:
        collection = _context_kb_collection_name(company_code)
        client = get_qdrant_client()
        if not client.collection_exists(collection):
            logger.info("delete_context_rule: collection %s does not exist; nothing to do", collection)
            return False
        point_uuid = str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"{company_code}:{rule_id}"))
        client.delete(
            collection_name=collection,
            points_selector=PointIdsList(points=[point_uuid]),
        )
        logger.info("Deleted context rule %s (point_id=%s) from %s", rule_id, point_uuid, collection)
        return True
    except Exception as e:
        logger.error("Failed to delete context rule %s from %s: %s", rule_id, company_code, e)
        raise


def search_context_rules(
    query: str,
    company_code: str,
    connection_id: int,
    top_k: int = 5,
    score_threshold: float = 0.65,
) -> List[str]:
    """Semantic search over the company's contextKB. Returns list of rule_text strings."""
    if not query.strip() or not company_code:
        return []
    try:
        collection = _context_kb_collection_name(company_code)
        client = get_qdrant_client()
        if not client.collection_exists(collection):
            return []

        genai_client = _get_genai_client()
        response = genai_client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=query,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=VECTOR_SIZE,
            ),
        )
        query_vector = response.embeddings[0].values

        filter_conditions = [
            FieldCondition(key="is_active", match=MatchValue(value=True)),
            FieldCondition(key="connection_id", match=MatchValue(value=connection_id)),
            FieldCondition(key="doc_type", match=MatchValue(value="context_rule")),
        ]

        query_response = client.query_points(
            collection_name=collection,
            query=query_vector,
            using="dense",
            query_filter=Filter(must=filter_conditions),
            limit=top_k,
            score_threshold=score_threshold,
        )

        results = []
        for hit in query_response.points:
            payload = hit.payload or {}
            rule_text = payload.get("rule_text", "")
            ts = payload.get("noted_at") or payload.get("created_at", "")
            if rule_text:
                results.append((ts, rule_text))

        # Sort newest → oldest so rule #1 is always the most recent and highest-priority
        results.sort(key=lambda x: x[0], reverse=True)
        logger.info("Context rules search returned %d results for '%s'", len(results), query[:50])
        return [r for _, r in results]
    except Exception as e:
        logger.error("Context rules search failed for %s: %s", company_code, e)
        return []


# ---------------------------------------------------------------------------
# Feedback collections — feedback_instruction_{cc} and feedback_sql_example_{cc}
# ---------------------------------------------------------------------------

def _feedback_instruction_col(company_code: str, connection_id: Any) -> str:
    if connection_id is None or str(connection_id).strip() == "":
        raise ValueError("connection_id is required for feedback Qdrant namers")
    cc = re.sub(r"[^a-zA-Z0-9_-]", "_", company_code)
    conn = re.sub(r"[^a-zA-Z0-9_-]", "_", str(connection_id))
    return f"feedback_instruction_{cc}_{conn}"


def _feedback_sql_example_col(company_code: str, connection_id: Any) -> str:
    if connection_id is None or str(connection_id).strip() == "":
        raise ValueError("connection_id is required for feedback Qdrant namers")
    cc = re.sub(r"[^a-zA-Z0-9_-]", "_", company_code)
    conn = re.sub(r"[^a-zA-Z0-9_-]", "_", str(connection_id))
    return f"feedback_sql_example_{cc}_{conn}"


def _require_feedback_connection_id(connection_id: Any) -> int:
    if connection_id is None or str(connection_id).strip() == "":
        raise ValueError("connection_id is required for connection-scoped feedback Qdrant operations")
    return int(connection_id)


def _init_feedback_instruction_collection_sync(company_code: str, connection_id: Any) -> str:
    col = _feedback_instruction_col(company_code, connection_id)
    client = get_qdrant_client()
    if not client.collection_exists(col):
        client.create_collection(
            collection_name=col,
            vectors_config={"dense": VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)},
        )
        logger.info("Created feedback_instruction collection: %s", col)
    return col


def _init_feedback_sql_example_collection_sync(company_code: str, connection_id: Any) -> str:
    col = _feedback_sql_example_col(company_code, connection_id)
    client = get_qdrant_client()
    if not client.collection_exists(col):
        client.create_collection(
            collection_name=col,
            vectors_config={"dense": VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)},
        )
        logger.info("Created feedback_sql_example collection: %s", col)
    return col


def count_qdrant_points(collection_name: str) -> int:
    """Return total point count for a Qdrant collection. Returns 0 if collection doesn't exist."""
    try:
        client = get_qdrant_client()
        if not client.collection_exists(collection_name):
            return 0
        info = client.get_collection(collection_name)
        return info.points_count
    except Exception:
        return 0


def count_feedback_instruction_points(company_code: str, connection_id: Any) -> int:
    """Total points in feedback_instruction_{cc}_{connection_id} collection."""
    return count_qdrant_points(_feedback_instruction_col(company_code, connection_id))


def count_feedback_sql_example_points(company_code: str, connection_id: Any) -> int:
    """Total points in feedback_sql_example_{cc}_{connection_id} collection."""
    return count_qdrant_points(_feedback_sql_example_col(company_code, connection_id))


def count_company_document_points(company_code: str) -> int:
    """Total document chunks in sql_context_knowledge_base filtered by company_code."""
    try:
        client = get_qdrant_client()
        if not client.collection_exists(COLLECTION_NAME):
            return 0
        result = client.count(
            collection_name=COLLECTION_NAME,
            count_filter=Filter(
                must=[
                    FieldCondition(key="company_code", match=MatchValue(value=company_code))
                ]
            ),
            exact=True,
        )
        return result.count
    except Exception:
        return 0


def get_feedback_instruction_collection_name(company_code: str, connection_id: Any) -> str:
    return _feedback_instruction_col(company_code, connection_id)


def get_feedback_sql_example_collection_name(company_code: str, connection_id: Any) -> str:
    return _feedback_sql_example_col(company_code, connection_id)


def get_knowledge_base_collection_name(company_code: str) -> str:
    return _context_kb_collection_name(company_code)


def scroll_qdrant_collection(collection_name: str) -> list[dict]:
    """Scroll ALL points from a Qdrant collection, return payload dicts (no vectors)."""
    try:
        client = get_qdrant_client()
        if not client.collection_exists(collection_name):
            return []
        results: list[dict] = []
        offset: str | None = None
        while True:
            points, offset = client.scroll(
                collection_name=collection_name,
                limit=200,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for p in points:
                results.append(p.payload or {})
            if offset is None:
                break
        return results
    except Exception:
        return []


async def upsert_feedback_instruction(
    company_code: str,
    connection_id: int,
    rule_id: str,
    rule_text: str,
    source_question: str,
    extra_payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Embed and store an admin-approved instruction rule in feedback_instruction_{company_code}.

    LLM prose via enrich_records_with_llm_embedding_text(); deterministic fallback string
    pre-set so a failed LLM call never blocks the write. Qdrant sync client wrapped in
    asyncio.to_thread so callers (async FastAPI handlers) can await without blocking.
    """
    import datetime as _dt
    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text

    logger.info(
        "[EMBED->QDRANT] upsert_feedback_instruction start company=%s connection_id=%s "
        "rule_id=%s rule_text=%r source_question=%r",
        company_code, connection_id, rule_id,
        rule_text[:120] if rule_text else "",
        source_question[:80] if source_question else "",
    )

    _require_feedback_connection_id(connection_id)
    record = {
        "embeddingtext": (
            f"feedback instruction: {rule_text} | question: {source_question}"
            if source_question else f"feedback instruction: {rule_text}"
        ),
        "structureddata": {
            "rule_text": rule_text,
            "source_question": source_question,
            "connection_id": connection_id,
            "sourceagent": (extra_payload or {}).get("sourceagent", ""),
            "feedback_id": (extra_payload or {}).get("feedback_id"),
        },
    }

    await enrich_records_with_llm_embedding_text([record], record_type="feedback_instruction")
    embedding_text = record["embeddingtext"]

    payload = {
        "doc_type": "instruction",
        "company_code": company_code,
        "rule_text": rule_text,
        "source_question": source_question,
        "connection_id": connection_id,
        "is_active": True,
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat() + "Z",
        "embeddingtext": embedding_text,
        "structureddata": record["structureddata"],
    }
    if extra_payload:
        payload.update(extra_payload)

    point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{company_code}:{connection_id}:{rule_id}"))

    def _write() -> None:
        col = _init_feedback_instruction_collection_sync(company_code, connection_id)
        genai_client = _get_genai_client()
        response = genai_client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=embedding_text,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=VECTOR_SIZE,
            ),
        )
        vector = response.embeddings[0].values
        get_qdrant_client().upsert(
            collection_name=col,
            points=[PointStruct(id=point_id, vector={"dense": vector}, payload=payload)],
        )
        logger.info("Upserted feedback_instruction %s (point=%s) to %s", rule_id, point_id, col)

    await asyncio.to_thread(_write)


async def upsert_feedback_sql_example(
    company_code: str,
    connection_id: int,
    rule_id: str,
    user_question: str,
    approved_sql: str,
    rationale: str = "",
    strategy: str = "",
    confidence: Optional[float] = None,
    extra_payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Embed and store an admin-approved SQL example in feedback_sql_example_{company_code}.

    Full structureddata (including raw SQL) sent to LLM as input context — LLM writes pure
    business prose. _strip_sql_leaks guards the output. Qdrant call in asyncio.to_thread.
    """
    import datetime as _dt
    from knowledge_base.utils.embedding_text import enrich_records_with_llm_embedding_text

    logger.info(
        "[EMBED->QDRANT] upsert_feedback_sql_example start company=%s connection_id=%s "
        "rule_id=%s user_question=%r strategy=%s confidence=%s sql_preview=%r",
        company_code, connection_id, rule_id,
        user_question[:80] if user_question else "",
        strategy, confidence,
        approved_sql[:80].replace("\n", " ") if approved_sql else "",
    )

    _require_feedback_connection_id(connection_id)
    record = {
        "embeddingtext": f"approved sql example: {user_question} | SQL: {approved_sql[:200]}",
        "structureddata": {
            "user_question": user_question,
            "approved_sql": approved_sql,
            "rationale": rationale,
            "strategy": strategy,
            "confidence": confidence,
            "connection_id": connection_id,
        },
    }

    await enrich_records_with_llm_embedding_text([record], record_type="feedback_sql_example")
    embedding_text = record["embeddingtext"]

    payload = {
        "doc_type": "sql_example",
        "company_code": company_code,
        "user_question": user_question,
        "approved_sql": approved_sql,
        "rationale": rationale,
        "strategy": strategy,
        "confidence": confidence,
        "connection_id": connection_id,
        "is_active": True,
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat() + "Z",
        "embeddingtext": embedding_text,
        "structureddata": record["structureddata"],
    }
    if extra_payload:
        payload.update(extra_payload)

    point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{company_code}:{connection_id}:{rule_id}:sql"))

    def _write() -> None:
        col = _init_feedback_sql_example_collection_sync(company_code, connection_id)
        genai_client = _get_genai_client()
        response = genai_client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=embedding_text,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=VECTOR_SIZE,
            ),
        )
        vector = response.embeddings[0].values
        get_qdrant_client().upsert(
            collection_name=col,
            points=[PointStruct(id=point_id, vector={"dense": vector}, payload=payload)],
        )
        logger.info("Upserted feedback_sql_example %s (point=%s) to %s", rule_id, point_id, col)

    await asyncio.to_thread(_write)


async def delete_feedback_instruction(company_code: str, connection_id: Any, rule_id: str) -> bool:
    """Idempotently delete an instruction point. Never raises on missing collection/point."""
    _require_feedback_connection_id(connection_id)

    def _delete() -> bool:
        col = _feedback_instruction_col(company_code, connection_id)
        client = get_qdrant_client()
        if not client.collection_exists(col):
            return False
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{company_code}:{connection_id}:{rule_id}"))
        client.delete(collection_name=col, points_selector=PointIdsList(points=[point_id]))
        logger.info("Deleted feedback_instruction %s (point=%s) from %s", rule_id, point_id, col)
        return True

    try:
        return await asyncio.to_thread(_delete)
    except Exception as e:
        logger.error("Failed to delete feedback_instruction %s: %s", rule_id, e)
        raise


async def delete_feedback_sql_example(company_code: str, connection_id: Any, rule_id: str) -> bool:
    """Idempotently delete a SQL example point. Never raises on missing collection/point."""
    _require_feedback_connection_id(connection_id)

    def _delete() -> bool:
        col = _feedback_sql_example_col(company_code, connection_id)
        client = get_qdrant_client()
        if not client.collection_exists(col):
            return False
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{company_code}:{connection_id}:{rule_id}:sql"))
        client.delete(collection_name=col, points_selector=PointIdsList(points=[point_id]))
        logger.info("Deleted feedback_sql_example %s (point=%s) from %s", rule_id, point_id, col)
        return True

    try:
        return await asyncio.to_thread(_delete)
    except Exception as e:
        logger.error("Failed to delete feedback_sql_example %s: %s", rule_id, e)
        raise


async def search_feedback_instructions(
    query: str,
    company_code: str,
    connection_id: Optional[int] = None,
    top_k: int = 5,
    score_threshold: float = 0.65,
) -> List[Dict[str, Any]]:
    """
    Return feedback instructions for a company.

    Two-pass strategy:
    1. Scroll all points with always_apply=True (KB Chat notes) — no score threshold,
       these are explicit user-curated rules that must always inject.
    2. Semantic search remaining points (feedback-accept rules) against the query.
    """
    if not company_code:
        return []
    if connection_id is None:
        raise ValueError("connection_id is required for search_feedback_instructions")

    def _search() -> List[Dict[str, Any]]:
        col = _feedback_instruction_col(company_code, connection_id)
        client = get_qdrant_client()
        if not client.collection_exists(col):
            return []

        if not query.strip():
            return []

        def _norm_question(text: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", (text or "").lower())

        norm_query = _norm_question(query)

        conn_filter = [
            FieldCondition(key="connection_id", match=MatchValue(value=connection_id)),
        ]

        active_filter = Filter(must=[
            FieldCondition(key="is_active", match=MatchValue(value=True)),
            *conn_filter,
        ])

        # Exact source_question match — re-asking the same definition must always hit,
        # even when semantic score would fall below the threshold.
        exact_matches: List[Dict[str, Any]] = []
        if norm_query:
            scroll_offset = None
            while True:
                scroll_points, scroll_offset = client.scroll(
                    collection_name=col,
                    scroll_filter=active_filter,
                    limit=64,
                    offset=scroll_offset,
                    with_payload=True,
                    with_vectors=False,
                )
                for point in scroll_points:
                    p = point.payload or {}
                    rule = (p.get("rule_text") or "").strip()
                    source_q = (p.get("source_question") or "").strip()
                    if not rule or _norm_question(source_q) != norm_query:
                        continue
                    exact_matches.append({
                        "rule_text": rule,
                        "source_question": source_q,
                        "feedback_id": p.get("feedback_id"),
                        "sourceagent": p.get("sourceagent", ""),
                        "always_apply": p.get("always_apply", False),
                        "score": 1.0,
                    })
                if scroll_offset is None:
                    break

        genai_client = _get_genai_client()
        response = genai_client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=query,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=VECTOR_SIZE,
            ),
        )
        query_vector = response.embeddings[0].values

        semantic_filter = active_filter
        hits = client.query_points(
            collection_name=col,
            query=query_vector,
            using="dense",
            query_filter=semantic_filter,
            limit=top_k * 2,
        )
        results: List[Dict[str, Any]] = list(exact_matches)
        seen_rules = {(r.get("rule_text") or "").strip() for r in results}
        for hit in hits.points:
            if hit.score < score_threshold:
                continue
            p = hit.payload or {}
            rule = (p.get("rule_text") or "").strip()
            if not rule or rule in seen_rules:
                continue
            results.append({
                "rule_text": rule,
                "source_question": p.get("source_question", ""),
                "feedback_id": p.get("feedback_id"),
                "sourceagent": p.get("sourceagent", ""),
                "always_apply": p.get("always_apply", False),
                "score": hit.score,
            })
            seen_rules.add(rule)
            if len(results) >= top_k:
                break
        logger.info(
            "search_feedback_instructions semantic_search=%d exact=%d for %s",
            len(results), len(exact_matches), company_code,
        )
        return results[:top_k]

    try:
        return await asyncio.to_thread(_search)
    except Exception as e:
        logger.error("search_feedback_instructions failed for %s: %s", company_code, e)
        return []


async def search_feedback_sql_examples(
    query: str,
    company_code: str,
    connection_id: Optional[int] = None,
    top_k: int = 5,
    score_threshold: float = 0.60,
) -> List[Dict[str, Any]]:
    """Semantic search over feedback_sql_example_{cc}. Returns list of payload dicts with score."""
    if not query.strip() or not company_code:
        return []
    if connection_id is None:
        raise ValueError("connection_id is required for search_feedback_sql_examples")

    def _search() -> List[Dict[str, Any]]:
        col = _feedback_sql_example_col(company_code, connection_id)
        client = get_qdrant_client()
        if not client.collection_exists(col):
            return []

        genai_client = _get_genai_client()
        response = genai_client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=query,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=VECTOR_SIZE,
            ),
        )
        query_vector = response.embeddings[0].values

        filter_conditions: List[Any] = [
            FieldCondition(key="is_active", match=MatchValue(value=True)),
            FieldCondition(key="connection_id", match=MatchValue(value=connection_id)),
        ]

        hits = client.query_points(
            collection_name=col,
            query=query_vector,
            using="dense",
            query_filter=Filter(must=filter_conditions),
            limit=top_k * 2,
        )
        results = []
        for hit in hits.points:
            if hit.score < score_threshold:
                continue
            p = hit.payload or {}
            results.append({
                "user_question": p.get("user_question", ""),
                "approved_sql": p.get("approved_sql", ""),
                "rationale": p.get("rationale", ""),
                "strategy": p.get("strategy", ""),
                "confidence": p.get("confidence"),
                "feedback_id": p.get("feedback_id"),
                "sourceagent": p.get("sourceagent", ""),
                "score": hit.score,
            })
            if len(results) >= top_k:
                break
        return results

    try:
        return await asyncio.to_thread(_search)
    except Exception as e:
        logger.error("search_feedback_sql_examples failed for %s: %s", company_code, e)
        return []


# ---------------------------------------------------------------------------
# User-defined join helpers — KB Qdrant collection
# ---------------------------------------------------------------------------

def _join_content_hash(
    company_code: str,
    connection_id: Any,
    left_table: str,
    right_table: str,
    left_column: str,
    right_column: str,
    join_sql: str,
) -> str:
    """Deterministic Qdrant point ID for a join — matches _stable_point_id in qdrant_kb_store."""
    import hashlib as _hashlib
    key = "|".join([
        company_code, str(connection_id), "join",
        left_table, right_table, left_column, right_column, join_sql,
    ])
    return _hashlib.md5(key.encode()).hexdigest()


def upsert_join_point(
    join_id: str,
    company_code: str,
    connection_id: int,
    left_table: str,
    right_table: str,
    left_column: str,
    right_column: str,
    join_sql: str,
    join_type: str,
    edge_type: str,
    join_desc: Optional[str] = None,
) -> None:
    import hashlib as _hashlib
    from datetime import datetime as _dt
    from knowledge_base.storage.qdrant_kb_store import (
        get_qdrant_client as get_kb_client,
        get_kb_collection_name,
        create_sparse_vector,
        _UNIT_VEC,
    )

    embedding_text = (
        f"join: {left_table}.{left_column} → {right_table}.{right_column} "
        f"[{edge_type}] | {join_desc or ''}"
    )

    # Content-hash point ID — same formula as _stable_point_id for joins.
    # This makes user-defined and pipeline-discovered joins share the same
    # Qdrant point when they describe the same column pair, preventing duplicates.
    point_id = _join_content_hash(
        company_code, connection_id,
        left_table, right_table, left_column, right_column, join_sql,
    )

    input_hash = _hashlib.md5(
        f"{left_table}:{left_column}:{right_table}:{right_column}".encode()
    ).hexdigest()

    payload = {
        # --- top-level universal KB record fields ---
        "id":          join_id,
        "type":        "join",
        "sourceagent": "user_defined",
        "version":     1,
        "status":      "accepted",
        "confidence":  1.0,
        "fallbackused": False,
        "error":       None,
        "inputhash":   input_hash,
        "createdat":   _dt.utcnow().isoformat() + "Z",
        "embeddingtext": embedding_text,
        # --- structured join data ---
        "structureddata": {
            "left_table":   left_table,
            "right_table":  right_table,
            "left_column":  left_column,
            "right_column": right_column,
            "joinsql":      join_sql,
            "edgetype":     edge_type,
            "jointype":     join_type,
            "origin":       "user_defined",
            "nullable":     True,
            "annotations": {
                "confidence_reason":  join_desc or "",
                "flagged_for_review": False,
            },
        },
        "metadata": {
            "tables":  [left_table, right_table],
            "columns": [left_column, right_column],
            "tags":    ["join", edge_type.lower()],
        },
        # --- filter helpers stored flat for Qdrant scroll/filter queries ---
        "company_code":  company_code,
        "connection_id": str(connection_id),
        "tables":        [left_table, right_table],
        "source":        "user_defined",
        "join_id":       join_id,
    }

    logger.warning("[upsert_join_point] Step 1/3 — creating BM25 sparse vector for join %s", join_id)
    try:
        sparse_vector = create_sparse_vector(embedding_text)
    except Exception as e:
        logger.error("[upsert_join_point] Sparse vector creation FAILED for join %s: %s", join_id, e)
        raise

    collection = get_kb_collection_name(company_code, connection_id)
    logger.warning("[upsert_join_point] Step 2/3 — ensuring KB collection '%s' exists", collection)
    try:
        from qdrant_client.models import SparseVectorParams as _SparseVectorParams
        kb_client = get_kb_client()
        if not kb_client.collection_exists(collection):
            logger.warning("[upsert_join_point] Collection '%s' not found — creating it now", collection)
            kb_client.create_collection(
                collection_name=collection,
                vectors_config={"dense": VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)},
                sparse_vectors_config={"sparse": _SparseVectorParams()},
            )

        logger.warning("[upsert_join_point] Step 3/3 — writing point_id=%s to '%s'", point_id, collection)
        kb_client.upsert(
            collection_name=collection,
            points=[PointStruct(id=point_id, vector={"dense": _UNIT_VEC, "sparse": sparse_vector}, payload=payload)],
        )
        logger.warning("[upsert_join_point] ✓ Join %s stored in Qdrant KB (collection: %s)", join_id, collection)
    except Exception as e:
        logger.error("[upsert_join_point] Qdrant upsert FAILED for join %s: %s", join_id, e)
        raise


def delete_join_point(
    join_id: str,
    company_code: str,
    connection_id: Any,
    left_table: str = "",
    right_table: str = "",
    left_column: str = "",
    right_column: str = "",
    join_sql: str = "",
) -> None:
    """Delete a join point from Qdrant using the content-hash point ID.

    All table/column args are needed to recompute the content-hash. When they
    are unavailable pass empty strings and the function will fall back to a
    best-effort delete (no-op if hash can't be computed).
    """
    from knowledge_base.storage.qdrant_kb_store import (
        get_qdrant_client as get_kb_client,
        get_kb_collection_name,
    )
    collection = get_kb_collection_name(company_code, connection_id)
    try:
        point_id = _join_content_hash(
            company_code, connection_id,
            left_table, right_table, left_column, right_column, join_sql,
        )
        get_kb_client().delete(
            collection_name=collection,
            points_selector=[point_id],
        )
        logger.info("[delete_join_point] Deleted join %s (point_id=%s) from %s", join_id, point_id, collection)
    except Exception as e:
        logger.error("[delete_join_point] Qdrant delete failed for join %s: %s", join_id, e)
        raise
