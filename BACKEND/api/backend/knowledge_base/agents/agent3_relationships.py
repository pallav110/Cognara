"""
Agent 3 — Relationship Engine  (v3 — Pattern 1 & 3 convention joins)

Sub-steps:
  3A: Declared joins only              (DDL FOREIGN KEY + SOP doc_context)
  3B: Pattern 1 + Pattern 3 extractor  (deterministic *_fk → stem_id; shared *_fk peers)
  3C: LLM inference                    (disabled by default; KB_AGENT3_LLM_JOIN_INFERENCE)
  3D: Pre-validator                    (dedup, join_pattern metadata, KB records)
  3E: Coverage auditor                 (orphans + P1 resolver gap report)
  3F: Gate 1 join clarification queue
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from knowledge_base.models.schema_contract import make_column_id, validate_foreign_key
from knowledge_base.hitl.schemas import JoinCandidate, JoinQuestion
from knowledge_base.agents.join_pattern_resolver import (
    JOIN_PATTERN_DIRECT_KEY,
    JOIN_PATTERN_SHARED_POINTER,
    extract_pattern1_edges,
    extract_pattern3_edges,
)
from config.settings import KB_AGENT3_LLM_JOIN_INFERENCE
try:
    from knowledge_base.governance.constants import JOIN_CONFIDENCE_FLOOR, JOIN_SCORE_MARGIN_THRESHOLD
except ImportError:
    JOIN_CONFIDENCE_FLOOR = 0.50
    JOIN_SCORE_MARGIN_THRESHOLD = 0.20


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_EDGE_WEIGHTS = {"FK": 1, "INFERRED": 2, "SEMANTIC": 3}

# Minimum confidence thresholds by edge type — 3D drops candidates below these,
# 3F derives its "gray zone" (uncertain, needs HITL) as [MIN_CONFIDENCE - 0.20, MIN_CONFIDENCE).
MIN_CONFIDENCE: Dict[str, float] = {
    "FK":       0.90,
    "INFERRED": 0.70,  # ← Raised to 0.70 so heuristic joins below 0.70 require Gate 1 HITL review
    "SEMANTIC": 0.60,
}
_GRAY_ZONE_WIDTH = 0.20

ROLE_SUFFIXES = ("_fk", "_id", "_key", "_ref", "_code", "_uuid", "_no", "_num")

# Tables that are backups, temp, or deprecated — excluded from orphan reporting
_SKIP_TABLE_PATTERNS: List[str] = [
    "_bkp", "bkp_", "_bk_", "_bk2", "_dead_", "_bkp_",
    "temp_", "tmp_", "ravi_", "tablename",
    "fix_prod_", "addresses_bkp", "status_bkp", "invoices_bkp",
    "email_templates_bkp", "oauth_access_tokens_bk",
    "tbl_ar_aging_payments_bkp", "maven_masters_bkp",
    "preferences_bkp", "product_tax_categories_bk",
    "module_status_logs_summary_bkp", "backup_18_nov",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_skip_table(table_name: str) -> bool:
    lo = table_name.lower()
    return any(p in lo for p in _SKIP_TABLE_PATTERNS)


def _make_pair_id(lt: str, lc: str, rt: str, rc: str) -> str:
    """Canonical pair id — always sorted so A→B and B→A produce the same key."""
    left = make_column_id(lt, lc)
    right = make_column_id(rt, rc)
    if left > right:
        left, right = right, left
    return f"{left}={right}"


def _base_type(datatype: str) -> str:
    return re.split(r"[\s(]", datatype.strip().lower())[0]


def strip_role_suffix(col_name: str) -> str:
    lo = col_name.lower().strip()
    for sfx in ROLE_SUFFIXES:
        if lo.endswith(sfx) and len(lo) > len(sfx):
            return lo[:-len(sfx)]
    return lo


def _is_boolean_type(datatype: str) -> bool:
    if not datatype:
        return False
    dt_lo = datatype.lower().strip()
    base = _base_type(dt_lo)
    if base in ("bool", "boolean"):
        return True
    if bool(re.search(r"\btinyint\(1\)", dt_lo)):
        return True
    return False


FLAG_COLUMN_NAMES = {
    "active_status", "is_active", "active", "enabled", "status_flag",
    "deleted", "is_deleted", "deleted_flag", "is_system", "is_default"
}


def _is_flag_column(col_name: str, datatype: str = "") -> bool:
    if _is_boolean_type(datatype):
        return True
    lo = col_name.lower().strip()
    if lo in FLAG_COLUMN_NAMES:
        return True
    if lo.startswith("is_") or lo.startswith("has_") or lo.endswith("_flag"):
        return True
    return False



def _types_compatible(dt1: str, dt2: str) -> bool:
    if _is_boolean_type(dt1) or _is_boolean_type(dt2):
        return _is_boolean_type(dt1) == _is_boolean_type(dt2)
    t1, t2 = _base_type(dt1), _base_type(dt2)
    numeric = {"int", "integer", "bigint", "smallint", "tinyint",
               "float", "double", "decimal", "numeric", "real", "mediumint"}
    text    = {"varchar", "char", "text", "nvarchar", "nchar",
               "mediumtext", "longtext", "tinytext"}
    if t1 in numeric and t2 in numeric:
        dt1_lo, dt2_lo = dt1.lower(), dt2.lower()
        # Signed/unsigned drift is common on MySQL FK columns (e.g. job_fk INT → job_id INT UNSIGNED).
        int_family = {"int", "integer", "mediumint", "smallint", "tinyint"}
        if t1 in int_family and t2 in int_family:
            if ("bigint" in dt1_lo) ^ ("bigint" in dt2_lo):
                return False
            return True
        if ("unsigned" in dt1_lo) != ("unsigned" in dt2_lo):
            return False
        if ("bigint" in (t1, t2)) and t1 != t2:
            return False
        return True
    if t1 in text and t2 in text:
        return True
    return t1 == t2


def _find_table(tables: List[Dict], name: str) -> Optional[Dict]:
    """Match by exact name, then simple singular/plural variants."""
    lo = name.lower()
    for t in tables:
        tn = t["table_name"].lower()
        if tn == lo:
            return t
        if tn in (lo + "s", lo + "es"):
            return t
        if lo in (tn + "s", tn + "es"):
            return t
        # Compound table name: match prefix against last segment after `_`
        if "_" in tn:
            last = tn.rsplit("_", 1)[-1]
            if lo == last:
                return t
            if last in (lo + "s", lo + "es"):
                return t
            if lo in (last + "s", last + "es"):
                return t
    return None


def _col_dtype(table: Dict, col: str) -> Optional[str]:
    for c in table.get("columns", []):
        if c["name"].lower() == col.lower():
            return c.get("type", "unknown")
    return None


def _col_exists(table: Dict, col: str) -> bool:
    return _col_dtype(table, col) is not None


def _rel(lt, lc, rt, rc, *, origin, edge_type, confidence,
         join_type="INNER", reason="", flagged=False,
         join_pattern: Optional[str] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "type": "join",
        "left_table": lt, "left_column": lc,
        "right_table": rt, "right_column": rc,
        "join_sql": f"{lt}.{lc} = {rt}.{rc}",
        "join_type": join_type,
        "origin": origin,
        "edge_type": edge_type,
        "confidence": confidence,
        "reason": reason,
        "column_pair_id": _make_pair_id(lt, lc, rt, rc),
        "flagged_for_review": flagged,
    }
    if join_pattern:
        out["join_pattern"] = join_pattern
    return out


def _backoff_sleep(attempt: int, max_wait: float = 32.0) -> None:
    wait = min(2 ** attempt, max_wait)
    time.sleep(wait)


# ---------------------------------------------------------------------------
# Agent 3A — Explicit FK extractor  (DDL-declared FOREIGN KEY constraints)
# ---------------------------------------------------------------------------


def agent3a_fk_mapper(state: dict) -> dict:
    """
    Agent 3A: Extract explicit FK relationships from DDL and doc_context.
    
    VERBOSE LOGGING: Logs all FK sources and counts.
    """
    tables = state.get("tables", [])
    relationships: List[Dict[str, Any]] = []

    logger.info("3A: [FK MAPPER START] Processing %d tables for explicit FKs", len(tables))
    print(f"[AGENT 3A] FK Mapper: Extracting from {len(tables)} tables")

    fk_count = 0
    for table in tables:
        lt = table.get("table_name") or table.get("tablename", "")
        for fk in table.get("foreign_keys", []):
            if not validate_foreign_key(fk):
                logger.warning("3A: Invalid FK in '%s': %s", lt, fk)
                continue
            lc, rt, rc = fk["column"], fk["ref_table"], fk["ref_column"]
            relationships.append(_rel(
                lt, lc, rt, rc,
                origin="ddl", edge_type="FK", confidence=0.98,
                reason="explicit_foreign_key_constraint",
            ))
            fk_count += 1
            logger.debug("3A: FK extracted: %s.%s → %s.%s", lt, lc, rt, rc)

    logger.info("3A: [DDL FKs] Extracted %d explicit FK relationship(s)", fk_count)
    print(f"[AGENT 3A] DDL FKs extracted: {fk_count} explicit FK relationship(s)")

    ddl_covered_pairs: Set[str] = {
        _make_pair_id(r["left_table"], r["left_column"], r["right_table"], r["right_column"])
        for r in relationships if r.get("origin") == "ddl"
    }

    # Inject doc_context relationships as confirmed FKs
    doc_context = state.get("doc_context")
    doc_covered_pairs: Set[str] = set()
    doc_unresolved_rels: List[Dict[str, Any]] = []

    if doc_context and hasattr(doc_context, "relationships"):
        # Build filename→hash lookup so we can stamp _source_doc_hash on each relationship.
        # doc_context_extractor embeds _source_filename on each relationship dict.
        _sop_hashes = state.get("sop_doc_hashes") or state.get("new_sop_hashes") or {}
        _hash_by_fname: Dict[str, str] = {fname: h for fname, h in _sop_hashes.items()}
        doc_rel_count = 0

        valid_tables = {t.get("table_name", "").lower() for t in tables if t.get("table_name")}

        for rel in doc_context.relationships:
            lt = rel.get("left_table", "")
            lc = rel.get("left_column", "")
            rt = rel.get("right_table", "")
            rc = rel.get("right_column", "")
            _src_fname = rel.get("_source_filename", "")
            _src_hash = _hash_by_fname.get(_src_fname, "")
            _src_loc = rel.get("_source_locator") or {"document": _src_fname}
            reason = rel.get("reason") or "explicit_in_uploaded_document"

            is_valid_endpoint = (
                lt and lc and rt and rc
                and lt.lower() in valid_tables
                and rt.lower() in valid_tables
            )

            if is_valid_endpoint:
                pid = _make_pair_id(lt, lc, rt, rc)
                is_ddl_backed = pid in ddl_covered_pairs
                if is_ddl_backed:
                    doc_conf = 1.0
                else:
                    l_tbl = _find_table(tables, lt)
                    r_tbl = _find_table(tables, rt)
                    l_dt = _col_dtype(l_tbl, lc) if l_tbl else None
                    r_dt = _col_dtype(r_tbl, rc) if r_tbl else None
                    if l_dt and r_dt and not _types_compatible(l_dt, r_dt):
                        doc_conf = 0.60
                    else:
                        doc_conf = 0.70

                _r = _rel(
                    lt, lc, rt, rc,
                    origin="document",
                    edge_type="FK",
                    confidence=doc_conf,
                    reason=reason,
                )
                _r["is_ddl_backed"] = is_ddl_backed
                if _src_hash:
                    _r["_source_doc_hash"] = _src_hash
                if _src_loc:
                    _r["_source_locator"] = _src_loc
                relationships.append(_r)
                doc_covered_pairs.add(pid)
                doc_rel_count += 1
                logger.debug("3A: Doc-context FK: %s.%s → %s.%s (conf=%.2f ddl_backed=%s source=%s hash=%s)",
                             lt, lc, rt, rc, doc_conf, is_ddl_backed, _src_fname, _src_hash[:8] if _src_hash else "")
            else:
                _unres = {
                    "left_table": lt,
                    "left_column": lc,
                    "right_table": rt,
                    "right_column": rc,
                    "origin": "document",
                    "edge_type": "FK",
                    "confidence": 0.70,
                    "reason": reason or f"Document claim with unresolved endpoint: {lt}.{lc} -> {rt}.{rc}",
                    "_source_doc_hash": _src_hash,
                    "_source_locator": _src_loc,
                    "_valid_endpoint": False,
                    "is_ddl_backed": False,
                }
                doc_unresolved_rels.append(_unres)
                logger.info("3A: Unresolved doc-context relationship preserved: %s.%s → %s.%s (loc=%s)",
                            lt, lc, rt, rc, _src_loc)
        
        logger.info("3A: [DOC CONTEXT] Added %d valid relationships (%d unresolved preserved for Gate 1)",
                    doc_rel_count, len(doc_unresolved_rels))
        print(f"[AGENT 3A] Added {doc_rel_count} valid doc relationships ({len(doc_unresolved_rels)} unresolved preserved)")
        
        if doc_rel_count:
            sample = [r for r in relationships if r.get("origin") == "document"][:3]
            for r in sample:
                logger.debug("3A: [SAMPLE] %s.%s → %s.%s", r['left_table'], r['left_column'], r['right_table'], r['right_column'])
                print(f"[AGENT 3A]   doc-rel: {r['left_table']}.{r['left_column']} → {r['right_table']}.{r['right_column']}")
            if doc_rel_count > 3:
                logger.debug("3A: [SAMPLE] ... and %d more doc relationships", doc_rel_count - 3)
                print(f"[AGENT 3A]   … and {doc_rel_count - 3} more doc relationships")
    else:
        logger.info("3A: [DOC CONTEXT] No doc_context — only DDL FKs used in 3A")
        print("[AGENT 3A] No doc_context — only DDL FKs used in 3A")

    state["doc_covered_pairs"] = doc_covered_pairs
    state["doc_unresolved_relationships"] = doc_unresolved_rels
    logger.info("3A: [SUMMARY] Total after 3A: %d relationships (%d from doc, %d unresolved doc claims)",
                len(relationships), len(doc_covered_pairs), len(doc_unresolved_rels))
    print(f"[AGENT 3A] Total after 3A: {len(relationships)} relationships ({len(doc_covered_pairs)} from doc, {len(doc_unresolved_rels)} unresolved doc claims)")
    
    state["relationships"] = relationships
    return state


# ---------------------------------------------------------------------------
# Agent 3B — Pattern 1 (direct_key) + Pattern 3 (shared_pointer) only
# ---------------------------------------------------------------------------


def agent3b_heuristic_relation_generator(state: dict) -> dict:
    tables = state.get("tables", [])
    columns = state.get("columns", [])
    existing = state.get("relationships", [])

    _kb = logging.getLogger(f"kb_run.{state.get('company_code', '')}")
    _kb.info("[AGENT 3B] START — %d tables, %d columns (P1 + P3 only)", len(tables), len(columns))

    seen_pairs: Set[str] = set()
    ddl_constrained_cols: Set[Tuple[str, str]] = set()
    for r in existing:
        if r.get("origin") == "ddl":
            seen_pairs.add(r["column_pair_id"])
            lt = (r.get("left_table") or "").lower()
            lc = (r.get("left_column") or "").lower()
            if lt and lc:
                ddl_constrained_cols.add((lt, lc))

    p1_edges, p1_gaps = extract_pattern1_edges(
        columns,
        tables,
        skip_table_fn=_is_skip_table,
        is_flag_column_fn=_is_flag_column,
        types_compatible_fn=_types_compatible,
        make_rel_fn=_rel,
        ddl_constrained_cols=ddl_constrained_cols,
        seen_pair_ids=seen_pairs,
    )
    p3_edges = extract_pattern3_edges(
        columns,
        skip_table_fn=_is_skip_table,
        is_flag_column_fn=_is_flag_column,
        types_compatible_fn=_types_compatible,
        make_rel_fn=_rel,
        seen_pair_ids=seen_pairs,
    )

    candidates = p1_edges + p3_edges
    state["relationship_candidates"] = candidates
    state["p1_resolver_gaps"] = p1_gaps

    _kb.info(
        "[AGENT 3B] COMPLETE — %d candidates (pattern1=%d pattern3=%d p1_gaps=%d)",
        len(candidates),
        len(p1_edges),
        len(p3_edges),
        len(p1_gaps),
    )
    print(
        f"[AGENT 3B] Pattern joins: {len(candidates)} "
        f"(P1={len(p1_edges)}, P3={len(p3_edges)}, P1 gaps={len(p1_gaps)})"
    )
    if p1_gaps:
        for gap in p1_gaps[:5]:
            logger.info(
                "3B: P1 gap %s.%s stem=%s — %s",
                gap.get("table"), gap.get("column"), gap.get("stem"), gap.get("reason"),
            )

    return state


# ---------------------------------------------------------------------------
# Agent 3C — LLM inference  (focused on uncovered tables)
# ---------------------------------------------------------------------------

_INFERENCE_SYSTEM = """\
You are a senior database architect specialising in ERP systems.
Your task: discover JOIN relationships that are NOT yet known.
Return ONLY a valid JSON array — no markdown, no preamble, no explanation.
Each element:
{
  "left_table": "...",
  "left_column": "...",
  "right_table": "...",
  "right_column": "...",
  "confidence": 0.0-1.0,
  "reason": "one-sentence business explanation"
}
Do NOT hallucinate tables or columns not present in the schema.
Return [] if you cannot identify any additional relationships."""

_INFERENCE_USER = """\
SCHEMA (tables and their columns):
{schema}

ALREADY KNOWN JOINS (do NOT repeat):
{known}

FOCUS: Identify relationships for these currently-unlinked tables:
{focus}

Explore:
- FK columns ending _fk or _id that reference other tables
- Business domain links (e.g. sales_rep_fk → contacts, vendor_fk → groups)
- Shared key columns (po_number, job_fk appearing in multiple tables)
- Audit/log tables that reference a primary entity
- Bridge/junction tables connecting two entities
"""


def _build_schema_summary(tables: List[Dict]) -> str:
    lines = []
    for t in tables:
        if _is_skip_table(t["table_name"]):
            continue
        col_names = [c["name"] for c in t.get("columns", [])]
        lines.append(f"  {t['table_name']}: {', '.join(col_names)}")
    return "\n".join(lines)


def _build_known_summary(relationships: List[Dict], candidates: List[Dict]) -> str:
    all_j = relationships + candidates
    if not all_j:
        return "  (none)"
    return "\n".join(
        f"  {r['left_table']}.{r['left_column']} = {r['right_table']}.{r['right_column']}"
        for r in all_j
    )


async def agent3c_relation_inference(state: dict) -> dict:
    import asyncio
    tables = state.get("tables", [])
    _kb = logging.getLogger(f"kb_run.{state.get('company_code', '')}")
    if not tables:
        return state

    if not KB_AGENT3_LLM_JOIN_INFERENCE:
        _kb.info("[AGENT 3C] Skipped — LLM join inference disabled (KB_AGENT3_LLM_JOIN_INFERENCE)")
        logger.info("3C: [SKIPPED] Pattern 1/3 convention joins handled in 3B only")
        return state

    llm = state.get("llm")
    if not llm:
        try:
            from knowledge_base.utils.llm_provider import get_llm
            llm = get_llm()
        except Exception as e:
            logger.warning("3C: could not load LLM, skipping: %s", e)
            _kb.warning("[AGENT 3C] Could not load LLM, skipping: %s", e)
            return state

    existing    = state.get("relationships", [])
    candidates  = state.get("relationship_candidates", [])
    # Exclude doc-origin relationships from 3C's context so the LLM discovers joins
    # independently from the schema. Doc joins must not populate seen_pairs, covered,
    # or known_summary — otherwise, when a doc covers all tables, 3C is completely
    # pre-empted and cannot cross-validate or supplement the document.
    non_doc_existing = [r for r in existing if r.get("origin") != "document"]
    doc_count = len(existing) - len(non_doc_existing)
    _kb.info("[AGENT 3C] START — %d tables, %d existing candidates, %d doc relationships (excluded from LLM context)",
             len(tables), len(candidates), doc_count)

    seen_pairs: Set[str] = {
        r["column_pair_id"] for r in non_doc_existing + candidates
    }

    valid_tables: Set[str] = {t["table_name"].lower() for t in tables}
    valid_cols: Dict[str, Set[str]] = {
        t["table_name"].lower(): {c["name"].lower() for c in t.get("columns", [])}
        for t in tables
    }

    covered: Set[str] = set()
    for r in non_doc_existing + candidates:
        covered.add(r["left_table"].lower())
        covered.add(r["right_table"].lower())

    uncovered_tables = [
        t for t in tables
        if t["table_name"].lower() not in covered
        and not _is_skip_table(t["table_name"])
    ]

    focus_tables = uncovered_tables if uncovered_tables else tables[:30]
    _kb.info("[AGENT 3C] Uncovered tables: %d — focusing LLM on %d table(s)%s",
             len(uncovered_tables), len(focus_tables), " (fallback: first 30)" if not uncovered_tables else "")

    focus_lines = "\n".join(
        f"  {t['table_name']}: {', '.join(c['name'] for c in t.get('columns', []))}"
        for t in focus_tables
    )

    schema_summary = _build_schema_summary(tables)
    known_summary  = _build_known_summary(non_doc_existing, candidates)

    prompt = _INFERENCE_USER.format(
        schema=schema_summary,
        known=known_summary,
        focus=focus_lines,
    )

    from knowledge_base.models.agent_outputs import RelationsOutput

    structured_llm = llm.with_structured_output(
        RelationsOutput,
        method="function_calling",
    )
    messages = [
        {"role": "system", "content": _INFERENCE_SYSTEM},
        {"role": "user",   "content": prompt},
    ]

    inferred: List[Dict] = []
    try:
        result: RelationsOutput = await structured_llm.ainvoke(messages)
        inferred = [item.model_dump() for item in result.items]
        logger.debug("3C: LLM returned %d proposals", len(inferred))
    except Exception as e:
        logger.warning("3C: LLM inference failed: %s", e)

    new_candidates = list(candidates)
    for item in inferred:
        try:
            lt = item.get("left_table", "")
            lc = item.get("left_column", "")
            rt = item.get("right_table", "")
            rc = item.get("right_column", "")

            if lt.lower() not in valid_tables:
                continue
            if rt.lower() not in valid_tables:
                continue
            if lc.lower() not in valid_cols.get(lt.lower(), set()):
                continue
            if rc.lower() not in valid_cols.get(rt.lower(), set()):
                continue

            pair_id = _make_pair_id(lt, lc, rt, rc)
            if pair_id in seen_pairs:
                continue

            confidence = min(float(item.get("confidence", 0.5)), 0.85)
            new_candidates.append(_rel(
                lt, lc, rt, rc,
                origin="llmparser", edge_type="SEMANTIC",
                confidence=confidence,
                reason=item.get("reason", "llm_inference"),
                flagged=True,
            ))
            seen_pairs.add(pair_id)
        except Exception as e:
            logger.warning("3C: skipping malformed item %s: %s", item, e)

    added = len(new_candidates) - len(candidates)
    state["relationship_candidates"] = new_candidates

    logger.info(
        "3C: [LLM INFERENCE COMPLETE] Added %d new candidate(s) (total candidates: %d)",
        added, len(new_candidates)
    )
    logger.info(
        "3C: [COVERAGE] Uncovered tables: %d, Focus tables: %d, LLM proposals: %d",
        len(uncovered_tables), len(focus_tables), len(inferred)
    )
    _kb.info(
        "[AGENT 3C] COMPLETE — LLM returned %d proposals, added %d new candidates (total: %d)",
        len(inferred), added, len(new_candidates),
    )
    print(f"[AGENT 3C] LLM inference added {added} new candidate(s) (total candidates: {len(new_candidates)})")
    
    return state


# ---------------------------------------------------------------------------
# Agent 3D — Pre-validator: dedup, normalise, existence check, KB records
# ---------------------------------------------------------------------------

_CONFIDENCE_MAP = {
    "FK":       0.98,
    "INFERRED": 0.65,  # FIX 2: raised from 0.55 to 0.65 (minimum threshold)
    "SEMANTIC": 0.60,
}


def _kb_join_tags(rel: Dict[str, Any], edge_type: str) -> List[str]:
    tags = ["join", edge_type.lower()]
    jp = rel.get("join_pattern")
    if jp:
        tags.append(str(jp))
    return tags


def _normalise_direction(rel: Dict) -> Dict:
    left  = make_column_id(rel["left_table"],  rel["left_column"])
    right = make_column_id(rel["right_table"], rel["right_column"])
    if left <= right:
        return rel
    return {
        **rel,
        "left_table":   rel["right_table"],
        "left_column":  rel["right_column"],
        "right_table":  rel["left_table"],
        "right_column": rel["left_column"],
        "join_sql": (
            f"{rel['right_table']}.{rel['right_column']} = "
            f"{rel['left_table']}.{rel['left_column']}"
        ),
        "reason": _rewrite_reason_after_direction_swap(rel),
    }


def _rewrite_reason_after_direction_swap(rel: Dict) -> Optional[str]:
    """Keep reason text aligned with the post-normalize left/right pair."""
    reason = rel.get("reason")
    if not isinstance(reason, str) or not reason:
        return reason
    old_left = f"{rel['left_table']}.{rel['left_column']}"
    old_right = f"{rel['right_table']}.{rel['right_column']}"
    new_left = old_right
    new_right = old_left
    # Replace longer token first so a substring name cannot corrupt the other side.
    pairs = sorted(
        ((old_left, new_left), (old_right, new_right)),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    rewritten = reason
    for src, dest in pairs:
        rewritten = rewritten.replace(src, dest)
    return rewritten


_3D_CHUNK_SIZE = 50
_3D_CHUNK_TIMEOUT = 300  # FIX P2: Increased from 180s to 300s (5 minutes) for 50-item chunks
                         # Rationale: 50 items × 4-5s per item (LLM inference + JSON parsing + network) = 200-250s minimum
_3D_LLM_SKIP_MIN_CONFIDENCE = 0.9


def _template_embedding_explanation(rel: Dict[str, Any]) -> str:
    """Deterministic embedding text for high-confidence structural joins."""
    left_table = rel.get("left_table", "")
    left_column = rel.get("left_column", "")
    right_table = rel.get("right_table", "")
    right_column = rel.get("right_column", "")
    edge_type = rel.get("edge_type", "INFERRED")
    jp = rel.get("join_pattern") or ""
    if jp == JOIN_PATTERN_DIRECT_KEY:
        return (
            f"Pattern 1 direct key join: {left_table}.{left_column} references parent key "
            f"{right_table}.{right_column}. Foreign-key naming convention stem_fk to stem_id. "
            f"Also known as: parent lookup, dimension join, {left_table} to {right_table}."
        )
    if jp == JOIN_PATTERN_SHARED_POINTER:
        return (
            f"Pattern 3 shared pointer join: {left_table}.{left_column} equals {right_table}.{right_column} "
            f"(same parent id on both tables without joining the parent in this hop). "
            f"Also known as: sibling join, shared foreign key, {left_table}-{right_table} link."
        )
    return (
        f"Relationship between {left_table} and {right_table} ({str(edge_type).lower()} join). "
        f"Also known as: {left_table}-{right_table} link, {left_table}-{right_table} association."
    )


def _should_skip_llm_enrichment(rel: Dict[str, Any]) -> bool:
    """Tiered enrichment: DDL/FK joins above confidence threshold use template text."""
    edge_type = str(rel.get("edge_type") or rel.get("type") or "").upper()
    origin = str(rel.get("origin") or "").lower()
    is_fk = edge_type == "FK" or origin == "ddl"
    confidence = float(rel.get("confidence", 0.0) or 0.0)
    if rel.get("join_pattern") in (JOIN_PATTERN_DIRECT_KEY, JOIN_PATTERN_SHARED_POINTER):
        return confidence >= 0.88
    return is_fk and confidence >= _3D_LLM_SKIP_MIN_CONFIDENCE


def _build_3d_prompt(rel_descriptions: List[str]) -> str:
    """
    Build prompt for LLM to generate business explanations for relationships.
    
    CRITICAL: Explicitly states 1-indexed numbering to prevent LLM from defaulting to 0-indexing.
    This is the root cause of the chunking issue — LLMs often return 0-indexed JSON arrays.
    """
    return f"""You are a database architect. For each join relationship below, provide a business explanation (2-4 sentences).

Include:
- What business entities this relationship connects and why
- How it is typically used (filtering, enrichment, aggregation, etc.)
- "Also known as:" with 3-6 common business synonyms or alternative names for this relationship.

Natural business language only. No SQL, no column paths, no technical symbols.

CRITICAL INSTRUCTION: Number each relationship starting from 1 (NOT 0). Use the exact numeric index shown below.

Relationships (numbered 1 to {len(rel_descriptions)}, starting from 1):
{chr(10).join(rel_descriptions)}

Return a JSON object with key "explanations" as a list, one entry per relationship:
{{
  "explanations": [
    {{"index": 1, "explanation": "business explanation here"}},
    {{"index": 2, "explanation": "business explanation here"}}
  ]
}}

IMPORTANT:
- Include ALL {len(rel_descriptions)} relationships listed above
- Each index MUST be 1-indexed (1, 2, 3, ..., {len(rel_descriptions)})
- Do NOT use 0-indexing
- Provide ONLY the JSON object, no other text"""


async def _enrich_chunk_with_llm(
    chunk: List[Dict],
    rel_descriptions: List[str],
    structured_llm: Any,
    chunk_index: int,
    total_chunks: int,
    index_to_pair_id: Dict[int, str],
) -> Dict[str, str]:
    """
    Call LLM for a single chunk of relationships. Returns pair_id → explanation dict.
    
    FIX P0: Robust index mapping with bounds checking and partial result handling.
    FIX P1: Returns partial results + fallback instead of empty dict.
    FIX P3: Improved retry logic that only retries on actual LLM failure.
    
    VERBOSE LOGGING: Logs every step for production debugging.
    """
    from knowledge_base.models.agent_outputs import RelationExplanations
    prompt = _build_3d_prompt(rel_descriptions)
    
    chunk_size = len(chunk)
    logger.info(
        "3D: [CHUNK %d/%d] Starting enrichment for %d relationships (timeout=%ds)",
        chunk_index, total_chunks, chunk_size, _3D_CHUNK_TIMEOUT
    )
    print(f"[AGENT 3D] Chunk {chunk_index}/{total_chunks}: Processing {chunk_size} relationships...")

    _MAX_RETRIES = 2
    last_exception = None
    partial_results: Dict[str, str] = {}  # FIX P1: Track partial results
    
    for attempt in range(_MAX_RETRIES):
        try:
            logger.debug(
                "3D: [CHUNK %d/%d] Attempt %d/%d — calling LLM with timeout=%ds",
                chunk_index, total_chunks, attempt + 1, _MAX_RETRIES, _3D_CHUNK_TIMEOUT
            )
            
            result: RelationExplanations = await asyncio.wait_for(
                structured_llm.ainvoke(prompt),
                timeout=_3D_CHUNK_TIMEOUT,
            )
            
            logger.debug(
                "3D: [CHUNK %d/%d] LLM returned %d items (attempt %d)",
                chunk_index, total_chunks, len(result.explanations or []), attempt + 1
            )
            
            # FIX P0: Robust index mapping with bounds checking
            explanations: Dict[str, str] = {}
            index_errors: List[str] = []
            
            for item in (result.explanations or []):
                try:
                    # FIX P0: Validate index is 1-indexed and within bounds
                    if item.index < 1 or item.index > chunk_size:
                        index_errors.append(
                            f"index {item.index} out of bounds [1, {chunk_size}]"
                        )
                        logger.warning(
                            "3D: [CHUNK %d/%d] Skipping item with invalid index %d (bounds: 1-%d)",
                            chunk_index, total_chunks, item.index, chunk_size
                        )
                        continue
                    
                    if item.index not in index_to_pair_id:
                        index_errors.append(
                            f"index {item.index} not in mapping (mapping has keys: {list(index_to_pair_id.keys())})"
                        )
                        logger.warning(
                            "3D: [CHUNK %d/%d] Index %d not in mapping. Available: %s",
                            chunk_index, total_chunks, item.index, list(index_to_pair_id.keys())
                        )
                        continue
                    
                    if not item.explanation or not item.explanation.strip():
                        logger.debug(
                            "3D: [CHUNK %d/%d] Skipping item %d — empty explanation",
                            chunk_index, total_chunks, item.index
                        )
                        continue
                    
                    pair_id = index_to_pair_id[item.index]
                    explanations[pair_id] = item.explanation
                    logger.debug(
                        "3D: [CHUNK %d/%d] Item %d → %s: %s...",
                        chunk_index, total_chunks, item.index, pair_id,
                        item.explanation[:60]
                    )
                    
                except Exception as e:
                    logger.warning(
                        "3D: [CHUNK %d/%d] Error processing item %s: %s",
                        chunk_index, total_chunks, item, e
                    )
                    index_errors.append(str(e))
                    continue
            
            # FIX P1: Log index mapping errors if any
            if index_errors:
                logger.warning(
                    "3D: [CHUNK %d/%d] Index mapping errors: %s",
                    chunk_index, total_chunks, "; ".join(index_errors)
                )
            
            # FIX P1: Return partial results immediately (don't retry on partial)
            if explanations:
                logger.info(
                    "3D: [CHUNK %d/%d] ✓ SUCCESS: %d/%d explanations generated (attempt %d)",
                    chunk_index, total_chunks, len(explanations), chunk_size, attempt + 1
                )
                print(f"[AGENT 3D] Chunk {chunk_index}/{total_chunks}: {len(explanations)}/{chunk_size} explanations ✓")
                return explanations
            
            # FIX P3: Only retry if we got 0 results AND have retries left
            if attempt < _MAX_RETRIES - 1:
                logger.warning(
                    "3D: [CHUNK %d/%d] Got 0 explanations on attempt %d, retrying...",
                    chunk_index, total_chunks, attempt + 1
                )
                await asyncio.sleep(1)  # Brief backoff before retry
                continue
            
            # Last attempt returned 0 results
            logger.warning(
                "3D: [CHUNK %d/%d] All %d attempts exhausted with 0 explanations",
                chunk_index, total_chunks, _MAX_RETRIES
            )
            
        except asyncio.TimeoutError:
            logger.warning(
                "3D: [CHUNK %d/%d] TIMEOUT on attempt %d after %ds",
                chunk_index, total_chunks, attempt + 1, _3D_CHUNK_TIMEOUT
            )
            last_exception = asyncio.TimeoutError(f"Timeout after {_3D_CHUNK_TIMEOUT}s")
            if attempt < _MAX_RETRIES - 1:
                logger.info(
                    "3D: [CHUNK %d/%d] Retrying after timeout (attempt %d/%d)...",
                    chunk_index, total_chunks, attempt + 1, _MAX_RETRIES
                )
                await asyncio.sleep(2)  # Longer backoff after timeout
                continue
                
        except Exception as e:
            logger.warning(
                "3D: [CHUNK %d/%d] FAILED on attempt %d — %s: %s",
                chunk_index, total_chunks, attempt + 1, type(e).__name__, e
            )
            last_exception = e
            if attempt < _MAX_RETRIES - 1:
                logger.info(
                    "3D: [CHUNK %d/%d] Retrying after error (attempt %d/%d)...",
                    chunk_index, total_chunks, attempt + 1, _MAX_RETRIES
                )
                await asyncio.sleep(1)
                continue

    # FIX P1: Return partial results + fallback for all items
    logger.warning(
        "3D: [CHUNK %d/%d] All %d attempts exhausted. Returning fallback for %d items.",
        chunk_index, total_chunks, _MAX_RETRIES, chunk_size
    )
    print(f"[AGENT 3D] Chunk {chunk_index}/{total_chunks}: Using fallback for {chunk_size} items (LLM failed)")
    
    # Return empty dict — fallback will be applied in _enrich_all_embedding_texts_with_llm
    return {}


async def _enrich_all_embedding_texts_with_llm(relationships: List[Dict], tables: List[Dict]) -> Dict[str, str]:
    """
    Enrich all relationship embedding texts by sending relationships in chunks of
    _3D_CHUNK_SIZE to LLM. Results from all chunks are merged.
    
    FIX P1: Returns partial results + fallback for all items (never empty dict).
    VERBOSE LOGGING: Logs every chunk and aggregation step.
    """
    if not relationships:
        logger.info("3D: No relationships to enrich")
        return {}

    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        from knowledge_base.models.agent_outputs import RelationExplanations
        llm = get_llm_lite()
        structured_llm_3d = llm.with_structured_output(RelationExplanations, method="function_calling")
        logger.info("3D: LLM loaded successfully for batch enrichment")
    except Exception as e:
        logger.warning("3D: could not load LLM for batch enrichment: %s", e)
        print(f"[AGENT 3D] ERROR: Could not load LLM — {e}")
        return {}

    # Build table column lookup for context
    table_info: Dict[str, str] = {}
    for table in tables:
        cols = [c["name"] for c in table.get("columns", [])[:5]]
        table_info[table["table_name"]] = ", ".join(cols)

    from config.settings import KB_AGENT3D_CHUNK_CONCURRENCY

    # Flatten relationships into structured list
    rel_list = [
        {
            "pair_id": (
                rel.get("column_pair_id")
                or f"{rel['left_table']}.{rel['left_column']}__{rel['right_table']}.{rel['right_column']}"
            ),
            "left_table":   rel["left_table"],
            "left_column":  rel["left_column"],
            "right_table":  rel["right_table"],
            "right_column": rel["right_column"],
            "edge_type":    rel.get("edge_type", "INFERRED"),
            "confidence":   rel.get("confidence", 0.5),
            "origin":       rel.get("origin"),
            "type":         rel.get("type"),
        }
        for rel in relationships
    ]

    all_explanations: Dict[str, str] = {}
    template_skipped = 0
    llm_rel_list: List[Dict[str, Any]] = []
    for rel_item in rel_list:
        if _should_skip_llm_enrichment(rel_item):
            all_explanations[rel_item["pair_id"]] = _template_embedding_explanation(rel_item)
            template_skipped += 1
        else:
            llm_rel_list.append(rel_item)

    chunks = [llm_rel_list[i:i + _3D_CHUNK_SIZE] for i in range(0, len(llm_rel_list), _3D_CHUNK_SIZE)]
    total_chunks = len(chunks)
    semaphore = asyncio.Semaphore(KB_AGENT3D_CHUNK_CONCURRENCY)

    logger.info(
        "3D: [BATCH START] Enriching %d relationships (%d template-skipped, %d via LLM in %d chunks, concurrency=%d)",
        len(rel_list),
        template_skipped,
        len(llm_rel_list),
        total_chunks,
        KB_AGENT3D_CHUNK_CONCURRENCY,
    )
    print(
        f"[AGENT 3D] Starting batch enrichment: {len(rel_list)} relationships "
        f"({template_skipped} template, {len(llm_rel_list)} LLM) in {total_chunks} chunks"
    )

    chunk_stats: List[Dict] = []

    async def _process_chunk(chunk_index: int, chunk: List[Dict[str, Any]]) -> Dict[str, str]:
        chunk_size = len(chunk)
        rel_descriptions = [
            f"  {i}: {r['left_table']}.{r['left_column']} → "
            f"{r['right_table']}.{r['right_column']} "
            f"[{r['edge_type']}, confidence {r['confidence']:.2f}]"
            for i, r in enumerate(chunk, start=1)
        ]
        index_to_pair_id = {i: r["pair_id"] for i, r in enumerate(chunk, start=1)}
        async with semaphore:
            return await _enrich_chunk_with_llm(
                chunk,
                rel_descriptions,
                structured_llm_3d,
                chunk_index,
                total_chunks,
                index_to_pair_id,
            )

    if chunks:
        chunk_results = await asyncio.gather(*[
            _process_chunk(chunk_index, chunk)
            for chunk_index, chunk in enumerate(chunks, start=1)
        ])
        for chunk_index, (chunk, chunk_result) in enumerate(zip(chunks, chunk_results), start=1):
            chunk_size = len(chunk)
            llm_hits = len(chunk_result)
            chunk_stats.append({
                "chunk_index": chunk_index,
                "total_chunks": total_chunks,
                "chunk_size": chunk_size,
                "llm_hits": llm_hits,
                "fallback_count": chunk_size - llm_hits,
            })
            logger.info(
                "3D: [CHUNK %d/%d] Results: %d LLM hits, %d will use fallback",
                chunk_index, total_chunks, llm_hits, chunk_size - llm_hits,
            )
            all_explanations.update(chunk_result)

    # FIX P1: Log aggregation summary
    total_llm_hits = len(all_explanations)
    total_fallback = len(rel_list) - total_llm_hits
    
    logger.info(
        "3D: [BATCH COMPLETE] Enrichment complete — %d/%d relationships got LLM descriptions, %d will use fallback",
        total_llm_hits, len(rel_list), total_fallback,
    )
    
    # Log per-chunk breakdown
    for stat in chunk_stats:
        logger.debug(
            "3D: [CHUNK STATS] Chunk %d/%d: %d items, %d LLM, %d fallback",
            stat["chunk_index"], stat["total_chunks"], stat["chunk_size"],
            stat["llm_hits"], stat["fallback_count"]
        )
    
    print(f"[AGENT 3D] Batch enrichment complete: {total_llm_hits}/{len(rel_list)} LLM, {total_fallback} fallback")
    
    return all_explanations


def _enrich_embedding_text_with_llm(rel: Dict, tables: List[Dict], batch_explanations: Dict[str, str]) -> Tuple[str, bool]:
    """
    Create embedding text using pre-computed batch explanations.
    Falls back to deterministic format if no explanation available.
    
    Returns: (embedding_text, fallback_used)
    
    VERBOSE LOGGING: Logs whether LLM or fallback was used.
    """
    pair_id = (
        rel.get("column_pair_id")
        or f"{rel.get('left_table', '')}.{rel.get('left_column', '')}__{rel.get('right_table', '')}.{rel.get('right_column', '')}"
    )

    if pair_id in batch_explanations:
        explanation = batch_explanations[pair_id]
        logger.debug(
            "3D: Using LLM explanation for %s: %s...",
            pair_id, explanation[:80]
        )
        return explanation, False

    # Fallback: pure business prose without schema paths
    left_table = rel.get("left_table", "")
    right_table = rel.get("right_table", "")
    edge_type = rel.get("edge_type", "INFERRED")
    fallback_text = (
        f"Relationship between {left_table} and {right_table} ({edge_type.lower()} join). "
        f"Also known as: {left_table}-{right_table} link, {left_table}-{right_table} association."
    )
    
    logger.debug(
        "3D: Using fallback explanation for %s (edge_type=%s)",
        pair_id, edge_type
    )
    
    return fallback_text, True


async def agent3d_relation_prevalidator(state: dict) -> dict:
    """
    Pre-validate relationships: dedup, normalize, existence check, KB records.
    
    FIX P1: Ensures every relationship gets either LLM explanation or fallback.
    VERBOSE LOGGING: Logs validation, confidence filtering, and fallback usage.
    """
    tables      = state.get("tables", [])
    fk_rels     = state.get("relationships", [])
    raw_heuristics = state.get("relationship_candidates", [])
    _ALLOWED_HEURISTIC_PATTERNS = {JOIN_PATTERN_DIRECT_KEY, JOIN_PATTERN_SHARED_POINTER}
    heuristics = [
        h for h in raw_heuristics
        if h.get("join_pattern") in _ALLOWED_HEURISTIC_PATTERNS
    ]
    dropped_non_pattern = len(raw_heuristics) - len(heuristics)

    _kb = logging.getLogger(f"kb_run.{state.get('company_code', '')}")
    _kb.info(
        "[AGENT 3D] START — %d FK + %d heuristic (dropped %d non-P1/P3)",
        len(fk_rels), len(heuristics), dropped_non_pattern,
    )
    logger.info(
        "3D: [PREVALIDATOR START] Processing %d FK + %d heuristic relationships",
        len(fk_rels), len(heuristics)
    )
    print(f"[AGENT 3D] Pre-validator: {len(fk_rels)} FK + {len(heuristics)} heuristic relationships")

    tbl_col_lookup: Dict[str, Set[str]] = {
        t["table_name"].lower(): {c["name"].lower() for c in t.get("columns", [])}
        for t in tables
    }
    valid_tables = set(tbl_col_lookup.keys())

    def _exists(table: str, col: str) -> bool:
        return (table.lower() in valid_tables
                and col.lower() in tbl_col_lookup.get(table.lower(), set()))

    seen: Set[str] = set()
    validated: List[Dict] = []
    kb_records: List[Dict] = []
    record_counts = state.get("record_counts", {})
    idx = record_counts.get("agent3", 0) + 1
    
    # Tracking stats for logging
    dropped_low_confidence: int = 0
    dropped_unknown_table: int = 0
    dropped_duplicate: int = 0

    # BATCH ENRICHMENT: Call LLM once for ALL relationships to get semantic embedding text
    # Combine FK + heuristic relationships for batch processing
    all_relationships = fk_rels + heuristics
    logger.info(
        "3D: [BATCH ENRICHMENT] Starting LLM enrichment for %d total relationships",
        len(all_relationships)
    )
    batch_explanations = await _enrich_all_embedding_texts_with_llm(all_relationships, tables)
    logger.info(
        "3D: [BATCH ENRICHMENT] Complete — got %d LLM explanations",
        len(batch_explanations)
    )
    _kb.info("[AGENT 3D] LLM batch enrichment done — %d/%d relationships have explanations", len(batch_explanations), len(all_relationships))

    # Task 7 Fix: Preserve raw candidate relationships (prior to Agent 3D confidence threshold filtering)
    # in state["relationship_candidates_raw"] so Agent 3F can identify gray-zone candidate relationships
    # and emit Gate 1 HITL clarification questions.
    raw_candidates: List[Dict[str, Any]] = []
    raw_seen: Set[str] = set()
    for rel_item in all_relationships:
        r_copy = _normalise_direction(dict(rel_item))
        pid = r_copy.get("column_pair_id") or _make_pair_id(r_copy["left_table"], r_copy["left_column"], r_copy["right_table"], r_copy["right_column"])
        r_copy["column_pair_id"] = pid
        if pid in raw_seen:
            continue
        raw_seen.add(pid)
        is_fk = (r_copy.get("origin") == "ddl") or (r_copy.get("edge_type") == "FK")
        edge_type = r_copy.get("edge_type", "FK" if is_fk else "INFERRED")
        confidence = r_copy.get("confidence") if r_copy.get("confidence") is not None else _CONFIDENCE_MAP.get(edge_type, 0.65)
        r_copy["edge_type"] = edge_type
        r_copy["confidence"] = confidence
        raw_candidates.append(r_copy)

    state["relationship_candidates_raw"] = raw_candidates

    def _process(rel: Dict, is_fk: bool) -> None:
        nonlocal idx, dropped_low_confidence, dropped_unknown_table, dropped_duplicate
        
        rel = _normalise_direction(rel)
        pid = rel.get("column_pair_id") or _make_pair_id(rel["left_table"], rel["left_column"], rel["right_table"], rel["right_column"])
        rel["column_pair_id"] = pid

        # Never keep same-endpoint edges (purchases.order_id → purchases.order_id).
        if (
            str(rel.get("left_table") or "").strip().lower()
            == str(rel.get("right_table") or "").strip().lower()
            and str(rel.get("left_column") or "").strip().lower()
            == str(rel.get("right_column") or "").strip().lower()
        ):
            logger.debug("3D: Dropping same-endpoint self-join: %s", pid)
            return
        
        if pid in seen:
            dropped_duplicate += 1
            logger.debug("3D: Skipping duplicate: %s", pid)
            return

        edge_type = rel.get("edge_type", "FK" if is_fk else "INFERRED")
        confidence = rel.get("confidence") if rel.get("confidence") is not None else _CONFIDENCE_MAP.get(edge_type, 0.65)
        rel["confidence"] = confidence

        # FIX 2: Drop relationships below minimum confidence threshold
        min_conf = MIN_CONFIDENCE.get(edge_type, 0.60)
        if confidence < min_conf:
            dropped_low_confidence += 1
            logger.debug(
                "3D: Dropping low-confidence %s: %.2f < %.2f (reason: %s)",
                edge_type, confidence, min_conf, rel.get("reason", "")
            )
            return

        ok = _exists(rel["left_table"], rel["left_column"]) and \
             _exists(rel["right_table"], rel["right_column"])

        rel["weight"]    = _EDGE_WEIGHTS.get(edge_type, 2)
        rel["validated"] = ok
        rel["edge_type"] = edge_type  # Store edge_type back into rel
        
        # FIX P1: Get embedding text with fallback tracking
        embedding_text, fallback_used = _enrich_embedding_text_with_llm(rel, tables, batch_explanations)
        rel["embedding_text"] = embedding_text
        rel["fallback_used"] = fallback_used

        if not ok:
            dropped_unknown_table += 1
            level = logger.warning if is_fk else logger.debug
            level("3D: Dropping %s (unknown table/col): %s", edge_type, pid)
            return

        seen.add(pid)
        validated.append(rel)

        input_str  = f"{rel['left_table']}:{rel['left_column']}:{rel['right_table']}:{rel['right_column']}"
        input_hash = hashlib.md5(input_str.encode()).hexdigest()

        kb_records.append({
            "id":           f"a3-{idx:04d}",
            "type":         "join",
            "sourceagent":  "agent3",
            "version":      1,
            "structureddata": {
                "left_table":   rel["left_table"],
                "left_column":  rel["left_column"],
                "right_table":  rel["right_table"],
                "right_column": rel["right_column"],
                "jointype":     rel.get("join_type", "INNER"),
                "joinsql":      rel.get("join_sql", ""),
                "origin":       rel.get("origin", "unknown"),
                "edgetype":     edge_type,
                "join_pattern": rel.get("join_pattern") or "",
                "nullable":     rel.get("nullable", True),
                "annotations": {
                    "confidence_reason": rel.get("reason", ""),
                    "flagged_for_review": rel.get("flagged_for_review", False),
                },
            },
            "embeddingtext": embedding_text,
            "metadata": {
                "tables":  [rel["left_table"], rel["right_table"]],
                "columns": [rel["left_column"], rel["right_column"]],
                "tags":    _kb_join_tags(rel, edge_type),
            },
            "createdat":    datetime.utcnow().isoformat() + "Z",
            "error":        None,
            "inputhash":    input_hash,
            "status":       "extracted",
            "confidence":   round(confidence, 3),
            "fallbackused": fallback_used,  # FIX P1: Track fallback usage
        })
        # Carry per-document attribution stamped by agent3A (doc-context relationships only)
        _rel_src_hash = rel.get("_source_doc_hash", "")
        if _rel_src_hash:
            kb_records[-1]["_source_doc_hash"] = _rel_src_hash

        logger.debug(
            "3D: Validated %s: %s.%s → %s.%s (confidence=%.2f, fallback=%s)",
            edge_type, rel["left_table"], rel["left_column"],
            rel["right_table"], rel["right_column"], confidence, fallback_used
        )
        
        idx += 1

    # Priority: DDL → doc-context → 3B Pattern 1/3 (P1 before P3 on same merge pass)
    ddl_rels = [r for r in fk_rels if r.get("origin") == "ddl"]
    doc_rels = [r for r in fk_rels if r.get("origin") != "ddl"]
    b_rels = list(heuristics)
    b_rels.sort(
        key=lambda r: 0 if r.get("join_pattern") == JOIN_PATTERN_DIRECT_KEY else 1
    )
    c_rels = []
    if KB_AGENT3_LLM_JOIN_INFERENCE:
        c_rels = [
            r for r in raw_heuristics
            if r.get("origin") != "heuristic"
            and r.get("join_pattern") not in (JOIN_PATTERN_DIRECT_KEY, JOIN_PATTERN_SHARED_POINTER)
        ]

    logger.info("3D: Processing %d DDL FK relationships", len(ddl_rels))
    for rel in ddl_rels:
        _process(rel, is_fk=True)

    logger.info("3D: Processing %d doc-context relationships", len(doc_rels))
    for rel in doc_rels:
        _process(rel, is_fk=False)

    logger.info("3D: Processing %d heuristic (3B P1/P3) relationships", len(b_rels))
    for rel in b_rels:
        _process(rel, is_fk=False)

    if c_rels:
        logger.info("3D: Processing %d LLM-inferred (3C) relationships", len(c_rels))
        for rel in c_rels:
            _process(rel, is_fk=False)

    # DEBUG — log every surviving relationship so we can confirm origin in KB_run_logs.txt
    _kb.info("[3D DEBUG] Final survivors: %d relationships", len(validated))
    for i, r in enumerate(validated, 1):
        _kb.info(
            "[3D DEBUG] #%d  %s.%s → %s.%s  origin=%-12s  edge_type=%-10s  confidence=%.3f",
            i,
            r["left_table"], r["left_column"],
            r["right_table"], r["right_column"],
            r.get("origin", "?"),
            r.get("edge_type", "?"),
            r.get("confidence", 0.0),
        )

    state["relationships_all"]        = validated
    state["relationship_annotations"] = kb_records
    
    # Log comprehensive stats
    logger.info(
        "3D: [PREVALIDATOR COMPLETE] %d validated relationships, %d KB records",
        len(validated), len(kb_records)
    )
    logger.info(
        "3D: [VALIDATION STATS] Dropped: %d duplicates, %d low-confidence, %d unknown-table",
        dropped_duplicate, dropped_low_confidence, dropped_unknown_table
    )
    
    # Count fallback usage
    fallback_count = sum(1 for r in kb_records if r.get("fallbackused", False))
    logger.info(
        "3D: [EMBEDDING STATS] %d/%d relationships using fallback text (%.1f%%)",
        fallback_count, len(kb_records),
        100 * fallback_count / len(kb_records) if kb_records else 0
    )
    
    _kb.info(
        "[AGENT 3D] COMPLETE — %d relationship annotations (dropped: %d dup, %d low-conf, %d unknown-table | fallback embedding: %d)",
        len(kb_records), dropped_duplicate, dropped_low_confidence, dropped_unknown_table, fallback_count,
    )
    print(f"[AGENT 3D] Pre-validator complete: {len(validated)} validated, {fallback_count}/{len(kb_records)} fallback")

    return state


# ---------------------------------------------------------------------------
# Agent 3E — Coverage auditor
# ---------------------------------------------------------------------------


def agent3e_coverage_auditor(state: dict) -> dict:
    """
    Coverage auditor: report orphan tables, coverage stats, by-type breakdown.
    
    VERBOSE LOGGING: Logs detailed coverage metrics.
    """
    tables    = state.get("tables", [])
    validated = state.get("relationships_all", [])

    logger.info("3E: [COVERAGE AUDIT START] Analyzing %d tables with %d relationships", len(tables), len(validated))
    print(f"[AGENT 3E] Coverage audit: {len(tables)} tables, {len(validated)} relationships")

    covered: Set[str] = set()
    for r in validated:
        covered.add(r["left_table"].lower())
        covered.add(r["right_table"].lower())

    all_non_skip = [t["table_name"] for t in tables if not _is_skip_table(t["table_name"])]
    all_tables   = {t["table_name"] for t in tables}

    orphan_tables = [t for t in all_non_skip if t.lower() not in covered]

    # Per-edge-type counts
    by_type: Dict[str, int] = defaultdict(int)
    by_origin: Dict[str, int] = defaultdict(int)
    for r in validated:
        by_type[r.get("edge_type", "UNKNOWN")] += 1
        by_origin[r.get("origin", "unknown")] += 1

    coverage_pct = (
        round(100 * len(covered) / len(all_non_skip), 1)
        if all_non_skip else 0.0
    )

    p1_gaps = state.get("p1_resolver_gaps") or []
    by_join_pattern: Dict[str, int] = defaultdict(int)
    for r in validated:
        jp = r.get("join_pattern") or "declared"
        by_join_pattern[jp] += 1

    report = {
        "total_tables":          len(all_tables),
        "skip_tables":           len(all_tables) - len(all_non_skip),
        "active_tables":         len(all_non_skip),
        "tables_with_relations": len(covered),
        "orphan_tables":         orphan_tables,
        "orphan_count":          len(orphan_tables),
        "coverage_pct":          coverage_pct,
        "total_relationships":   len(validated),
        "by_edge_type":          dict(by_type),
        "by_origin":             dict(by_origin),
        "by_join_pattern":       dict(by_join_pattern),
        "p1_resolver_gaps":      p1_gaps,
        "p1_gap_count":          len(p1_gaps),
    }

    state["coverage_report"] = report
    
    logger.info(
        "3E: [COVERAGE STATS] %d/%d active tables linked (%.1f%%), %d orphans, %d total relationships",
        len(covered), len(all_non_skip), coverage_pct,
        len(orphan_tables), len(validated),
    )
    
    # Log by-type breakdown
    for edge_type, count in sorted(by_type.items()):
        logger.info("3E: [BY TYPE] %s: %d relationships", edge_type, count)
    
    # Log by-origin breakdown
    for origin, count in sorted(by_origin.items()):
        logger.info("3E: [BY ORIGIN] %s: %d relationships", origin, count)
    
    if orphan_tables:
        logger.info("3E: [ORPHAN TABLES] %d orphans: %s", len(orphan_tables), orphan_tables[:10])
        if len(orphan_tables) > 10:
            logger.info("3E: [ORPHAN TABLES] ... and %d more", len(orphan_tables) - 10)
        print(f"[AGENT 3E] Orphan tables: {orphan_tables[:5]}{'...' if len(orphan_tables) > 5 else ''}")
    else:
        logger.info("3E: [ORPHAN TABLES] No orphan tables — all tables have relationships!")
        print("[AGENT 3E] No orphan tables — all tables have relationships!")
    
    print(f"[AGENT 3E] Coverage: {len(covered)}/{len(all_non_skip)} tables ({coverage_pct}%), {len(orphan_tables)} orphans")
    
    return state


# ---------------------------------------------------------------------------
# Agent 3F — Gate 1 Uncertain Join Queue Emitter
# ---------------------------------------------------------------------------


async def _load_user_confirmed_joins(company_code: str, connection_id: int, db_session: Optional[Any] = None) -> Set[str]:
    """
    Load user-confirmed / approved joins from database `kb_knowledge_relationships`.
    Supports both AsyncSession (`db.execute`) and legacy sync Session (`db.query`).
    Returns a set of canonical pair IDs `(left_table.left_column=right_table.right_column)`.
    """
    if not company_code or not db_session:
        return set()
    try:
        from models import KBKnowledgeRelationship
        from sqlalchemy import select

        stmt = select(KBKnowledgeRelationship).where(
            KBKnowledgeRelationship.company_code == company_code,
            KBKnowledgeRelationship.connection_id == connection_id,
            KBKnowledgeRelationship.approval_status == "approved"
        )
        if hasattr(db_session, "execute"):
            res = await db_session.execute(stmt)
            rows = res.scalars().all()
        elif hasattr(db_session, "query"):
            rows = db_session.query(KBKnowledgeRelationship).filter(
                KBKnowledgeRelationship.company_code == company_code,
                KBKnowledgeRelationship.connection_id == connection_id,
                KBKnowledgeRelationship.approval_status == "approved"
            ).all()
        else:
            rows = []

        confirmed = set()
        for r in rows:
            lt = getattr(r, "left_table", "")
            lc = getattr(r, "left_column", "")
            rt = getattr(r, "right_table", "")
            rc = getattr(r, "right_column", "")
            if lt and lc and rt and rc:
                pid = _make_pair_id(lt, lc, rt, rc)
                confirmed.add(pid)
        return confirmed
    except Exception as e:
        logger.debug("3F: Could not load user-confirmed joins from DB: %s", e)
        return set()


async def agent3f_join_clarification_queue_emitter(state: dict) -> dict:
    """
    Agent 3F — Gate 1 Uncertain Join Queue Emitter.
    Identifies uncertain, ambiguous, type-mismatched, or conflicting joins and
    emits JoinQuestion objects into state["join_clarification_queue"].
    """
    tables = state.get("tables", [])
    columns = state.get("columns", [])
    company_code = state.get("company_code", "")
    connection_id = state.get("connection_id", 0)

    # 1. Load confirmed joins to skip
    confirmed_pairs: Set[str] = set()
    constrained_left_cols: Set[Tuple[str, str]] = set()

    # Pre-computed / explicitly passed user confirmed joins in state
    if state.get("user_confirmed_joins"):
        for pair in state["user_confirmed_joins"]:
            if isinstance(pair, str):
                confirmed_pairs.add(pair)
            elif isinstance(pair, dict) and "left_table" in pair:
                confirmed_pairs.add(_make_pair_id(pair["left_table"], pair["left_column"], pair["right_table"], pair["right_column"]))
                constrained_left_cols.add((pair["left_table"].lower(), pair["left_column"].lower()))

    # Add explicit DDL FKs (genuine DDL foreign keys only)
    for r in state.get("relationships", []):
        if r.get("origin") == "ddl":
            confirmed_pairs.add(r["column_pair_id"])
            if r.get("left_table") and r.get("left_column"):
                constrained_left_cols.add((r["left_table"].lower(), r["left_column"].lower()))

    # Add DB-approved user confirmed joins from AsyncSession or Session ("db" or "db_session")
    db = state.get("db") or state.get("db_session")
    if db:
        db_confirmed = await _load_user_confirmed_joins(company_code, connection_id, db)
        confirmed_pairs.update(db_confirmed)

    # Column datatype lookup
    col_type_lookup: Dict[str, str] = {
        make_column_id(c["table"], c["column"]): c.get("datatype", c.get("type", "unknown"))
        for c in columns
    }

    # Get orphan tables from coverage report
    coverage_report = state.get("coverage_report", {})
    orphan_tables = set(coverage_report.get("orphan_tables", []))

    # 2. Gather candidates for Gate 1 evaluation:
    # Task 7 Fix: Prefer relationship_candidates_raw (which retains candidates prior to Agent 3D threshold pruning)
    # so gray-zone candidate relationships are evaluated by Agent 3F.
    if state.get("relationship_candidates_raw"):
        candidates = [r for r in state["relationship_candidates_raw"] if r.get("origin") != "ddl"]
    elif state.get("relationship_candidates"):
        candidates = [r for r in state["relationship_candidates"] if r.get("origin") != "ddl"]
    elif state.get("relationships_all"):
        candidates = [r for r in state["relationships_all"] if r.get("origin") != "ddl"]
    else:
        candidates = []


    # Group candidate targets by (left_table, left_column)
    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    seen_in_group: Dict[Tuple[str, str], Set[str]] = defaultdict(set)

    for c in candidates:
        lt, lc = c["left_table"], c["left_column"]
        rt, rc = c["right_table"], c["right_column"]

        # Skip if left column is already constrained by a declared DDL/user confirmed FK
        if (lt.lower(), lc.lower()) in constrained_left_cols:
            continue

        pid = _make_pair_id(lt, lc, rt, rc)

        # Skip if pair already confirmed by DDL or user DB
        if pid in confirmed_pairs:
            continue

        target_key = f"{rt.lower()}.{rc.lower()}"
        if target_key not in seen_in_group[(lt, lc)]:
            seen_in_group[(lt, lc)].add(target_key)
            grouped[(lt, lc)].append(c)

    join_questions: List[JoinQuestion] = []

    for (lt, lc), cand_list in grouped.items():
        if not cand_list:
            continue

        # Confidence floor filtering (noise reduction)
        valid_cands = [
            c for c in cand_list
            if float(c.get("confidence", 0.0)) >= JOIN_CONFIDENCE_FLOOR
        ]
        if not valid_cands:
            continue

        # Sort candidates descending by confidence
        valid_cands.sort(key=lambda x: float(x.get("confidence", 0.0)), reverse=True)

        lt_type = col_type_lookup.get(make_column_id(lt, lc), "unknown")

        # Conditions for queueing
        has_confidence_range = False
        has_type_mismatch = False
        has_3b_3c_disagreement = False

        # Multi-target candidate score margin evaluation
        top_score = float(valid_cands[0].get("confidence", 0.0))
        target_tables = set(c["right_table"].lower() for c in valid_cands)
        has_multiple_targets = False

        if len(target_tables) > 1:
            # Find score of second candidate pointing to a different table
            second_score = 0.0
            for c in valid_cands[1:]:
                if c["right_table"].lower() != valid_cands[0]["right_table"].lower():
                    second_score = float(c.get("confidence", 0.0))
                    break
            margin = top_score - second_score
            # If top score doesn't dominate by margin, treat as ambiguous multi-target
            if margin < JOIN_SCORE_MARGIN_THRESHOLD:
                has_multiple_targets = True

            # Prune options falling further than JOIN_SCORE_MARGIN_THRESHOLD below top score
            valid_cands = [
                c for c in valid_cands
                if float(c.get("confidence", 0.0)) >= (top_score - JOIN_SCORE_MARGIN_THRESHOLD)
            ]

        # Orphan involvement queues only if candidate confidence is uncertain (< 0.70)
        has_orphan_involvement = (lt in orphan_tables or any(c["right_table"] in orphan_tables for c in valid_cands)) and top_score < 0.70

        origins = set(c.get("origin") for c in valid_cands)
        if "heuristic" in origins and "llmparser" in origins:
            h_targets = {(c["right_table"].lower(), c["right_column"].lower()) for c in valid_cands if c.get("origin") == "heuristic"}
            l_targets = {(c["right_table"].lower(), c["right_column"].lower()) for c in valid_cands if c.get("origin") == "llmparser"}
            if h_targets != l_targets:
                has_3b_3c_disagreement = True

        for c in valid_cands:
            conf = float(c.get("confidence", 0.0))
            edge_type = c.get("edge_type") or c.get("type") or "INFERRED"
            min_conf = MIN_CONFIDENCE.get(edge_type, MIN_CONFIDENCE["INFERRED"])
            if (min_conf - _GRAY_ZONE_WIDTH) <= conf < min_conf:
                has_confidence_range = True

            rt, rc = c["right_table"], c["right_column"]
            rt_type = col_type_lookup.get(make_column_id(rt, rc), "unknown")
            if lt_type != "unknown" and rt_type != "unknown" and not _types_compatible(lt_type, rt_type):
                has_type_mismatch = True

        should_queue = (
            has_confidence_range
            or has_multiple_targets
            or has_3b_3c_disagreement
            or has_orphan_involvement
        )
        # Type mismatches are hard structural fails — never Gate 1 confirmations.
        # They are rejected by the relationship validator as type_incompatible.

        if should_queue:
            if has_multiple_targets:
                question_kind = "multi_target"
            elif has_3b_3c_disagreement:
                question_kind = "disagreement"
            elif has_orphan_involvement:
                question_kind = "orphan"
            else:
                question_kind = "low_confidence"

            candidate_targets = []
            for c in valid_cands:
                rt, rc = c["right_table"], c["right_column"]
                raw_r = c.get("reason", "")
                if raw_r and ("We think" in raw_r or "Is that correct" in raw_r):
                    # Strip legacy technical confirm prompts; keep evidence only
                    q_reason = (
                        f"Candidate link {lt}.{lc} → {rt}.{rc} "
                        f"(confidence={float(c.get('confidence', 0.5)):.2f})"
                    )
                elif question_kind == "orphan":
                    q_reason = (
                        f"Orphan-table candidate: {lt}.{lc} → {rt}.{rc}. "
                        "Choose the business identity grain or defer analytics."
                    )
                else:
                    q_reason = (
                        f"Ambiguous identity candidate: {lt}.{lc} → {rt}.{rc}"
                    )

                candidate_targets.append(
                    JoinCandidate(
                        right_table=rt,
                        right_column=rc,
                        confidence=round(float(c.get("confidence", 0.5)), 3),
                        reason=q_reason,
                    )
                )

            q_hash = hashlib.md5(f"{company_code}:{connection_id}:{lt}:{lc}".encode()).hexdigest()[:12]
            q_id = f"jq_{lt.lower()}_{lc.lower()}_{q_hash}"

            jq = JoinQuestion(
                question_id=q_id,
                left_table=lt,
                left_column=lc,
                candidate_targets=candidate_targets,
                question_kind=question_kind
            )
            join_questions.append(jq)


    state["join_clarification_queue"] = join_questions
    logger.info("3F: [JOIN CLARIFICATION QUEUE] Emitted %d JoinQuestion(s)", len(join_questions))

    # A join is approved exactly once, at exactly one gate: any pair queued here for
    # Gate 1 (join_clarification) must NOT also be staged as a confident relationship
    # for Gate 2 (approval_gate).
    queued_pairs: Set[str] = {
        _make_pair_id(q.left_table, q.left_column, cand.right_table, cand.right_column)
        for q in join_questions
        for cand in q.candidate_targets
    }
    state["confident_relationships"] = [
        r for r in state.get("relationships_all", [])
        if _make_pair_id(r["left_table"], r["left_column"], r["right_table"], r["right_column"]) not in queued_pairs
    ]
    logger.info(
        "3F: [CONFIDENT RELATIONSHIPS] %d of %d relationships remain confident after excluding %d queued pair(s)",
        len(state["confident_relationships"]), len(state.get("relationships_all", [])), len(queued_pairs),
    )

    return state


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


async def agent3_relationships(state: dict) -> dict:
    """Run Agent 3A → 3B → 3C → 3D → 3E → 3F in sequence.

    MongoDB catalogs have no FK/`keys` metadata — skip SQL join construction so
    Segment A can publish tables/columns without Agent-3 failures.
    """
    dialect = str(state.get("dialect") or "").strip().lower()
    if dialect == "mongodb":
        logger.info(
            "Agent 3: dialect=mongodb — skipping FK/join substeps "
            "(no keys metadata; $lookup is handled at chat time)"
        )
        state.setdefault("relationships", [])
        state.setdefault("relationship_candidates", [])
        state.setdefault("join_clarification_queue", [])
        state.setdefault("doc_covered_pairs", set())
        return state

    state = agent3a_fk_mapper(state)
    state = agent3b_heuristic_relation_generator(state)
    state = await agent3c_relation_inference(state)
    state = await agent3d_relation_prevalidator(state)
    state = agent3e_coverage_auditor(state)
    state = await agent3f_join_clarification_queue_emitter(state)
    return state


# ---------------------------------------------------------------------------
# Standalone sub-step wrappers (used by ddl_update sub-paths)
# ---------------------------------------------------------------------------

def run_agent3a(tables: List[Dict], doc_context=None) -> dict:
    """Explicit FK extraction + doc_context relationships. Returns partial state."""
    s = {"tables": tables, "doc_context": doc_context, "doc_covered_pairs": set()}
    return agent3a_fk_mapper(s)


def run_agent3b(
    tables: List[Dict],
    columns: List[Dict],
    existing_seen_pairs: Set[str],
    company_code: str = "",
    relationships: Optional[List[Dict]] = None,
) -> List[Dict]:
    """Pattern 1/3 convention joins. Returns relationship_candidates list."""
    s = {
        "tables": tables,
        "columns": columns,
        "relationships": relationships or [],
        "doc_covered_pairs": existing_seen_pairs,
        "company_code": company_code,
    }
    result = agent3b_heuristic_relation_generator(s)
    return result.get("relationship_candidates", [])


async def run_agent3c(tables: List[Dict], columns: List[Dict],
                      relationships: List[Dict], existing_seen_pairs: Set[str], company_code: str = "") -> List[Dict]:
    """LLM inference for uncovered tables. Returns relationship_candidates list."""
    s = {
        "tables": tables,
        "columns": columns,
        "relationships": relationships,
        "relationship_candidates": [],
        "doc_covered_pairs": existing_seen_pairs,
        "company_code": company_code,
    }
    result = await agent3c_relation_inference(s)
    return result.get("relationship_candidates", [])


async def run_agent3d(relationships: List[Dict], relationship_candidates: List[Dict],
                      tables: List[Dict], columns: List[Dict], company_code: str = "") -> List[Dict]:
    """Pre-validator + KB record builder. Returns relationship_annotations list."""
    s = {
        "tables": tables,
        "columns": columns,
        "relationships": relationships,
        "relationship_candidates": relationship_candidates,
        "company_code": company_code,
    }
    result = await agent3d_relation_prevalidator(s)
    return result.get("relationship_annotations", [])


def run_agent3e(tables: List[Dict], relationships: List[Dict]) -> dict:
    """Coverage auditor. Returns full state update dict."""
    s = {"tables": tables, "relationships_all": relationships}
    return agent3e_coverage_auditor(s)


async def run_agent3f(state: dict) -> List[JoinQuestion]:
    """Gate 1 emitter wrapper. Returns join_clarification_queue list."""
    res = await agent3f_join_clarification_queue_emitter(state)
    return res.get("join_clarification_queue", [])
