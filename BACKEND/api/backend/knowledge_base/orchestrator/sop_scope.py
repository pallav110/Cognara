"""
SOP Scope Check Node (ddl_update mode)

Two modes:
  - Fresh SOP (new_sop_hashes is non-empty): SOP is being processed for the first time.
    Skip the scope filter — pass the full SOP to all agents. Business-rules docs typically
    don't reference specific table names, so paragraph-level filtering would blank them.
  - Existing SOP (new_sop_hashes empty): SOP was already processed in a prior run and is
    only being re-used for context. Filter to paragraphs that mention affected_tables so
    agents don't re-process irrelevant content.

If the filtered SOP is empty, agents 4-9 run in schema-only mode.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)


async def sop_scope_check(state: Dict[str, Any]) -> Dict[str, Any]:
    sop             = state.get("sop", "") or ""
    affected_tables = state.get("affected_tables", [])
    new_sop_hashes  = state.get("new_sop_hashes") or {}
    company_code    = state.get("company_code", "unknown")

    kb_log = logging.getLogger(f"kb_run.{company_code}")

    kb_log.info(
        "[SOP_SCOPE_CHECK] ENTER — sop_len=%d  affected_tables=%s  new_sop_hashes=%s",
        len(sop), affected_tables, list(new_sop_hashes.keys()),
    )

    if not sop.strip():
        state["sop"] = ""
        kb_log.info(
            "[SOP_SCOPE_CHECK] EXIT (empty SOP) — sop_len=0  "
            "agents 4-9 will run schema-only"
        )
        return state

    # ── Fresh SOP: bypass scope filter ────────────────────────────────────────
    # When new_sop_hashes is non-empty, this SOP hasn't been processed before.
    # Business-rules / metrics docs don't name specific tables — filtering would
    # blank them. Pass the full SOP through so all triggered agents can extract
    # rules, metrics, etc. from the document.
    if new_sop_hashes:
        kb_log.info(
            "[SOP_SCOPE_CHECK] EXIT (fresh SOP — scope filter BYPASSED) — "
            "new_sop_files=%s  sop_len=%d passed through unchanged  "
            "agents 4-9 WILL receive full SOP context",
            list(new_sop_hashes.keys()), len(sop),
        )
        # state["sop"] is unchanged — full SOP passes to all agents
        return state

    # ── Existing SOP: scope to affected tables ────────────────────────────────
    if not affected_tables:
        state["sop"] = ""
        kb_log.info(
            "[SOP_SCOPE_CHECK] EXIT (no affected_tables) — SOP blanked  "
            "agents 4-9 will run schema-only"
        )
        return state

    paragraphs = [p.strip() for p in sop.split("\n\n") if p.strip()]
    table_set_lower = {t.lower() for t in affected_tables}

    kb_log.info(
        "[SOP_SCOPE_CHECK] Scanning %d paragraphs for table mentions: %s",
        len(paragraphs), affected_tables,
    )

    matching = []
    for p in paragraphs:
        p_lower = p.lower()
        hit_tables = [t for t in table_set_lower if t in p_lower]
        if hit_tables:
            matching.append(p)
            kb_log.info(
                "[SOP_SCOPE_CHECK] MATCH — tables=%s  paragraph_preview=%s",
                hit_tables, p[:120].replace("\n", " "),
            )

    if matching:
        scoped_sop = "\n\n".join(matching)
        state["sop"] = scoped_sop
        kb_log.info(
            "[SOP_SCOPE_CHECK] EXIT (scoped) — %d/%d paragraphs matched → sop_len=%d  "
            "agents 4-9 WILL receive SOP context",
            len(matching), len(paragraphs), len(scoped_sop),
        )
        logger.info(
            "sop_scope_check: %d/%d paragraphs matched affected_tables %s",
            len(matching), len(paragraphs), affected_tables,
        )
    else:
        state["sop"] = ""
        kb_log.warning(
            "[SOP_SCOPE_CHECK] EXIT (no match) — 0/%d paragraphs mention %s → SOP BLANKED  "
            "agents 4-9 will run schema-only.  "
            "The existing SOP has no paragraphs referencing the affected tables.",
            len(paragraphs), affected_tables,
        )
        logger.info(
            "sop_scope_check: no SOP paragraphs mention affected_tables %s — schema-only mode",
            affected_tables,
        )

    return state
