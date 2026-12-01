"""
Doc Relationships Node (doc_update mode)

Three responsibilities:
  1. Fetch existing join pair_ids from Qdrant (for dedup) + table records (for agent context).
  2. For each new doc in new_sop_hashes: run prepare_doc_context() on that doc's content,
     filter to NEW joins only, run agent3a + agent3d, then stamp _source_doc_hash on every
     output KB record so doc_record_map attribution works correctly for multi-doc uploads.
  3. Accumulate per-doc relationship_annotations across all new docs.

Sets state["needs_graph_rebuild"] = True iff new join records were created.
Always sets state["tables"] from Qdrant so agents 4-9 have schema context.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Set

logger = logging.getLogger(__name__)


def _route_after_doc_relationships(state: Dict[str, Any]) -> str:
    """Conditional edge after doc_relationships_node."""
    return "graph_builder_temp" if state.get("needs_graph_rebuild") else "agents_gate"


async def _agents_gate_node(state: Dict[str, Any]) -> Dict[str, Any]:
    """No-op convergence node. Both join and no-join paths meet here before fan-out."""
    return state


def _extract_doc_content(sop: str, fname: str, all_fnames: List[str]) -> str:
    """Extract a single doc's content from the merged SOP string using --- markers."""
    marker = f"--- {fname} ---"
    start = sop.find(marker)
    if start == -1:
        return ""
    content_start = start + len(marker)
    if content_start < len(sop) and sop[content_start] == "\n":
        content_start += 1

    next_pos = len(sop)
    for other_fname in all_fnames:
        if other_fname == fname:
            continue
        p = sop.find(f"--- {other_fname} ---", content_start)
        if p != -1 and p < next_pos:
            next_pos = p

    return sop[content_start:next_pos].strip()


async def doc_relationships_node(state: Dict[str, Any]) -> Dict[str, Any]:
    """Extract new FK relationships from each uploaded document and build KB records."""
    from knowledge_base.doc_context_extractor import prepare_doc_context, DocContext
    from knowledge_base.agents.agent3_relationships import (
        agent3a_fk_mapper,
        agent3d_relation_prevalidator,
        _make_pair_id,
    )
    from knowledge_base.storage.qdrant_kb_store import (
        get_kb_collection_name,
        get_qdrant_client_async,
    )
    from qdrant_client.models import Filter, FieldCondition, MatchAny, MatchValue

    sop_original: str            = state.get("sop_original") or state.get("sop", "")
    snapshot:     Dict           = state.get("snapshot") or {}
    company_code: str            = state.get("company_code", "")
    connection_id                = state.get("connection_id")
    new_sop_hashes: Dict[str, str] = state.get("new_sop_hashes") or {}

    client     = await get_qdrant_client_async()
    collection = get_kb_collection_name(company_code, connection_id)
    conn       = str(connection_id)

    # ── STEP 1: Fetch existing joins + table records from Qdrant ─────────────
    existing_join_pairs: Set[str]   = set()
    qdrant_tables:       List[Dict] = []
    offset = None

    while True:
        batch, offset = await client.scroll(
            collection_name=collection,
            scroll_filter=Filter(must=[
                FieldCondition(key="company_code", match=MatchValue(value=company_code)),
                FieldCondition(key="connection_id", match=MatchValue(value=conn)),
                FieldCondition(key="type", match=MatchAny(any=["table", "join"])),
            ]),
            limit=5000,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for pt in batch:
            p  = pt.payload or {}
            sd = p.get("structureddata", {})
            if p.get("type") == "join":
                lt = sd.get("left_table", "")
                lc = sd.get("left_column", "")
                rt = sd.get("right_table", "")
                rc = sd.get("right_column", "")
                if lt and rt:
                    existing_join_pairs.add(_make_pair_id(lt, lc, rt, rc))
            elif p.get("type") == "table":
                col_names = p.get("columns", []) or sd.get("columns", [])
                qdrant_tables.append({
                    "table_name": sd.get("tablename") or p.get("tablename") or p.get("name", ""),
                    "columns": [{"name": c} for c in col_names] if col_names else [],
                })
        if offset is None:
            break

    # Always populate state["tables"] so agents 4-9 have schema context
    state["tables"] = qdrant_tables
    logger.info(
        "doc_relationships_node: loaded %d existing join pair_ids, %d table records from Qdrant",
        len(existing_join_pairs), len(qdrant_tables),
    )

    known_table_names: set = set(snapshot.keys())
    if not sop_original.strip() or not known_table_names or not new_sop_hashes:
        state["relationship_annotations"] = []
        state["needs_graph_rebuild"]      = False
        return state

    try:
        from knowledge_base.utils.llm_provider import get_llm
        llm = get_llm()
    except Exception as exc:
        logger.error("doc_relationships_node: could not get LLM — %s", exc)
        state["relationship_annotations"] = []
        state["needs_graph_rebuild"]      = False
        return state

    # ── STEP 2: Per-doc loop ──────────────────────────────────────────────────
    # Each doc is processed independently so _source_doc_hash can be stamped
    # on its joins, enabling correct doc_record_map attribution for multi-doc uploads.
    all_annotations: List[Dict] = []
    accumulated_pairs: Set[str] = set()   # joins found so far this run (cross-doc dedup)
    record_counts = dict(state.get("record_counts") or {})
    all_fnames    = list(new_sop_hashes.keys())

    for doc_fname, doc_hash in new_sop_hashes.items():
        doc_content = _extract_doc_content(sop_original, doc_fname, all_fnames)
        if not doc_content:
            logger.warning(
                "doc_relationships_node: no content found for '%s' in sop_original — skipping",
                doc_fname,
            )
            continue

        # Wrap with marker so prepare_doc_context sets _source_filename on relationships
        wrapped_content = f"--- {doc_fname} ---\n{doc_content}\n"
        doc_context = await prepare_doc_context(wrapped_content, known_table_names, llm)
        if not doc_context or not doc_context.relationships:
            logger.info("doc_relationships_node: no FK relationships found in '%s'", doc_fname)
            continue

        # Filter: not already in Qdrant, not already found by a prior doc this run
        new_relationships = []
        already_existing  = 0
        cross_doc_deduped = 0
        for r in doc_context.relationships:
            pid = _make_pair_id(
                r["left_table"], r["left_column"],
                r["right_table"], r["right_column"],
            )
            if pid in existing_join_pairs:
                already_existing += 1
            elif pid in accumulated_pairs:
                cross_doc_deduped += 1
            else:
                new_relationships.append(r)

        logger.info(
            "doc_relationships_node [%s]: %d new joins, %d already in Qdrant, %d cross-doc deduped",
            doc_fname, len(new_relationships), already_existing, cross_doc_deduped,
        )

        if not new_relationships:
            continue

        new_doc_context = DocContext(
            table_descriptions = doc_context.table_descriptions,
            relationships      = new_relationships,
            column_hints       = doc_context.column_hints,
            source_docs        = doc_context.source_docs,
        )

        agent3_state: Dict[str, Any] = {
            "tables":                  qdrant_tables,
            "doc_context":             new_doc_context,
            "doc_covered_pairs":       set(),
            "relationship_candidates": [],
            "record_counts":           record_counts,
            "company_code":            company_code,
        }
        agent3_state = agent3a_fk_mapper(agent3_state)
        agent3_state = await agent3d_relation_prevalidator(agent3_state)

        annotations: List[Dict] = agent3_state.get("relationship_annotations", [])

        # Stamp _source_doc_hash on every KB record produced for this doc
        for rec in annotations:
            rec["_source_doc_hash"] = doc_hash

        # Track pair_ids found this run to prevent cross-doc re-discovery
        for rec in annotations:
            sd  = rec.get("structureddata") or {}
            pid = _make_pair_id(
                sd.get("left_table", ""), sd.get("left_column", ""),
                sd.get("right_table", ""), sd.get("right_column", ""),
            )
            if pid:
                accumulated_pairs.add(pid)

        # Advance record counter so the next doc's agent3D generates non-colliding IDs
        record_counts["agent3"] = record_counts.get("agent3", 0) + len(annotations)

        all_annotations.extend(annotations)
        logger.info(
            "doc_relationships_node [%s]: %d join KB records created (hash=%s)",
            doc_fname, len(annotations), doc_hash,
        )

    state["relationship_annotations"] = all_annotations
    state["needs_graph_rebuild"]      = bool(all_annotations)

    logger.info(
        "doc_relationships_node: total %d join KB records across %d doc(s) (graph_rebuild=%s)",
        len(all_annotations), len(new_sop_hashes), state["needs_graph_rebuild"],
    )
    return state
