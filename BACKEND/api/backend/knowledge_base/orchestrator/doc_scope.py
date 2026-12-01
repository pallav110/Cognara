"""
Doc Scope Check Node (doc_update mode)

Discovers which existing tables the SOP mentions and filters state["sop"]
to relevant paragraphs for agents 4-9.

state["sop_original"] is preserved — doc_relationships_node needs the full
unfiltered text for prepare_doc_context() which splits by filename separators.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


async def doc_scope_check(state: Dict[str, Any]) -> Dict[str, Any]:
    """Scan full SOP for known table names; filter state["sop"] to relevant paragraphs.

    Sets state["affected_tables"] to the tables found.
    Does NOT touch state["sop_original"].
    """
    sop      = state.get("sop", "") or ""
    snapshot = state.get("snapshot") or {}

    if not sop.strip():
        state["sop"]             = ""
        state["affected_tables"] = []
        logger.info("doc_scope_check: empty SOP")
        return state

    known_tables: List[str] = list(snapshot.keys())
    if not known_tables:
        logger.warning("doc_scope_check: no known tables in snapshot — running with full SOP")
        state["affected_tables"] = []
        return state

    paragraphs = [p.strip() for p in sop.split("\n\n") if p.strip()]

    # Case-insensitive table name lookup
    table_lower_map = {t.lower(): t for t in known_tables}
    sop_lower       = sop.lower()

    found_tables: List[str] = [
        original for lower, original in table_lower_map.items()
        if lower in sop_lower
    ]

    if found_tables:
        found_lower = {t.lower() for t in found_tables}
        matching    = [p for p in paragraphs if any(t in p.lower() for t in found_lower)]
        state["affected_tables"] = sorted(found_tables)
        state["sop"]             = "\n\n".join(matching) if matching else sop
        logger.info(
            "doc_scope_check: %d tables found, %d/%d paragraphs matched",
            len(found_tables), len(matching), len(paragraphs),
        )
    else:
        # No table names matched — pass full SOP, agents will decide what's relevant
        state["affected_tables"] = []
        state["sop"]             = sop
        logger.info("doc_scope_check: no known table names in SOP — agents receive full SOP")

    return state
