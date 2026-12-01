"""sql_ranker — feedback_regenerate graph variant inside nlsql.

Scores candidates along three dimensions (structural, LLM judge, and KB
pattern similarity), and computes a weighted confidence score.
"""
import asyncio
import json
import logging
import re
from typing import Any, Dict, List

from nlsql.state import NLSQLState
from nlsql.agent_core.prompts import JUDGE_RUBRIC_PROMPT
from nlsql.agent_core.reasoning import stream_reasoning
from services.llm_provider import get_llm
from services.vector_db import get_qdrant_client

_log = logging.getLogger("nlsql.feedback_sql.sql_ranker")

_FENCE_RE = re.compile(r"^```(?:json)?\s*|```\s*$", re.MULTILINE)


# ── Structural probes ────────────────────────────────────────────────────────

def _try_parse(sql: str, dialect: str) -> bool:
    try:
        from sqlglot import parse_one
        parse_one(sql, read=dialect)
        return True
    except Exception:
        return False


def _table_coverage(sql: str, grounded_tables: List[str]) -> float:
    if not grounded_tables:
        return 1.0
    sql_norm = sql.lower().replace("`", "").replace('"', "").replace("[", "").replace("]", "")
    matched = sum(1 for t in grounded_tables if t.lower() in sql_norm)
    return matched / len(grounded_tables)


def _filter_coverage(sql: str, mandatory_filters: List[dict]) -> float:
    sql_norm = sql.lower()
    fragments = [
        mf.get("sql_fragment", "").lower().strip()
        for mf in mandatory_filters
        if mf.get("sql_fragment")
    ]
    fragments = [f for f in fragments if f]
    if not fragments:
        return 1.0
    matched = sum(1 for f in fragments if f in sql_norm)
    return matched / len(fragments)


# ── LLM judge ───────────────────────────────────────────────────────────────

def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub("", text or "").strip()


def _extract_json_object(text: str) -> Dict[str, Any]:
    text = _strip_fences(text)
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start < 0:
        return {}
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return {}
    return {}


async def _run_llm_judge(
    candidates: List[Dict[str, Any]],
    state: NLSQLState,
) -> Dict[int, float]:
    runnables = [
        (i, c) for i, c in enumerate(candidates)
        if (c.get("sql") or "").strip() and c.get("validator_ok") is not False
    ]
    if not runnables:
        return {}

    cand_lines = []
    for i, c in runnables:
        cand_lines.append(
            f"--- Candidate id={i} (strategy={c.get('strategy', '')}) ---\n"
            f"{c.get('sql', '')}"
        )
    candidates_block = "\n\n".join(cand_lines)

    assembled_context = state.get("assembled_context", "") or ""
    if isinstance(assembled_context, dict):
        context_str = json.dumps(assembled_context, indent=2, default=str)
    else:
        context_str = str(assembled_context)

    user_msg = (
        f"User question:\n{state.get('query', '')}\n\n"
        f"Assembled context (KB rules, schema, mandatory filters):\n"
        f"{context_str[:8000]}\n\n"
        f"Candidates:\n{candidates_block}\n\n"
        f"Score each candidate 0-100 on the four dimensions and return the JSON."
    )

    try:
        response = await get_llm().ainvoke([
            {"role": "system", "content": JUDGE_RUBRIC_PROMPT},
            {"role": "user", "content": user_msg},
        ])
        raw = getattr(response, "content", "") or ""
        parsed = _extract_json_object(raw)
        ratings = parsed.get("ratings") if isinstance(parsed, dict) else None
        out: Dict[int, float] = {}
        if isinstance(ratings, list):
            for r in ratings:
                if not isinstance(r, dict):
                    continue
                try:
                    cid = int(r.get("id"))
                except (TypeError, ValueError):
                    continue
                dims = [
                    r.get("intent_match"),
                    r.get("schema_correctness"),
                    r.get("filter_completeness"),
                    r.get("efficiency"),
                ]
                vals = [float(v) for v in dims if isinstance(v, (int, float))]
                if not vals:
                    continue
                out[cid] = max(0.0, min(1.0, sum(vals) / (100.0 * len(vals))))
        return out
    except Exception as exc:
        _log.warning("[sql_ranker] LLM judge failed: %s", exc)
        return {}


# ── Pattern similarity ────────────────────────────────────────────────────────

async def _run_pattern_similarity(
    candidates: List[Dict[str, Any]],
    company_code: str,
    connection_id: str | int | None,
) -> Dict[int, float]:
    from qdrant_client import models as q_models

    q_client = get_qdrant_client()
    if not q_client:
        return {}

    runnables = [
        (i, c) for i, c in enumerate(candidates)
        if (c.get("sql") or "").strip() and c.get("validator_ok") is not False
    ]
    if not runnables:
        return {}

    try:
        from services.vector_db import get_gemini_embeddings
    except Exception as exc:
        _log.warning("[sql_ranker] embeddings helper unavailable: %s", exc)
        return {}

    sql_strings = [c.get("sql", "").strip() for _, c in runnables]
    try:
        vectors = await asyncio.to_thread(
            get_gemini_embeddings, sql_strings, task_type="RETRIEVAL_QUERY"
        )
    except Exception as exc:
        _log.warning("[sql_ranker] batch embedding failed: %s", exc)
        return {}

    out: Dict[int, float] = {}
    for (idx, _), vec in zip(runnables, vectors):
        try:
            # Query Qdrant for semantic match against accepted query_patterns or feedback_rules
            cid_filter = []
            if connection_id:
                try:
                    cid_val = int(connection_id)
                    cid_filter = [q_models.FieldCondition(
                        key="connection_id",
                        match=q_models.MatchValue(value=cid_val)
                    )]
                except (ValueError, TypeError):
                    pass

            results = q_client.search(
                collection_name="business_rules",
                query_vector=vec,
                query_filter=q_models.Filter(
                    must=[
                        q_models.FieldCondition(
                            key="company_code",
                            match=q_models.MatchValue(value=company_code)
                        ),
                        q_models.FieldCondition(
                            key="doc_type",
                            match=q_models.MatchAny(any=["query_pattern", "feedback_rule", "training_example"]),
                        ),
                    ] + cid_filter
                ),
                limit=1,
            )
            if results:
                out[idx] = float(results[0].score)
            else:
                out[idx] = 0.0
        except Exception as exc:
            _log.warning("[sql_ranker] pattern lookup failed for candidate %d: %s", idx, exc)
            out[idx] = 0.0
    return out


async def sql_ranker_node(state: NLSQLState) -> dict:
    candidates: List[Dict[str, Any]] = list(state.get("candidates") or [])
    if not candidates:
        return {"candidates": []}

    dialect = (state.get("sql_dialect") or state.get("db_type") or "mysql").lower()
    grounded_tables = list(state.get("grounded_tables") or [])
    
    # Sourced from assembled_context dictionary first
    assembled = state.get("assembled_context")
    if isinstance(assembled, dict):
        mandatory_filters = (assembled.get("p3_planner") or {}).get("mandatory_filters") or []
    else:
        mandatory_filters = list(state.get("mandatory_filters") or [])
        
    company_code = state.get("company_code", "") or ""
    connection_id = state.get("connection_id")

    await stream_reasoning(
        "sql_ranker",
        "sql_ranker",
        f"Scoring {len(candidates)} candidate(s) on structural, LLM judge, and KB pattern similarity.",
    )

    # Run judge (LLM) + pattern similarity in parallel
    judge_task = asyncio.create_task(_run_llm_judge(candidates, state))
    pattern_task = asyncio.create_task(_run_pattern_similarity(candidates, company_code, connection_id))
    judge_scores, pattern_scores = await asyncio.gather(judge_task, pattern_task)

    enriched: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        sql = (cand.get("sql") or "").strip()
        parse_ok = _try_parse(sql, dialect)
        
        validator_ok = cand.get("validator_ok")
        if validator_ok is False:
            cand["scores"] = {
                "parse_ok": float(parse_ok),
                "explain_ok": float(bool(cand.get("exec_ok"))),
                "table_coverage": 0.0,
                "filter_coverage": 0.0,
                "structural": 0.0,
                "judge": 0.0,
                "pattern": 0.0,
                "pattern_available": False,
            }
            cand["confidence"] = 0.0
            enriched.append(cand)
            continue
        if not sql or not parse_ok:
            cand["scores"] = {
                "parse_ok": float(parse_ok),
                "explain_ok": float(bool(cand.get("exec_ok"))),
                "table_coverage": 0.0,
                "filter_coverage": 0.0,
                "structural": 0.0,
                "judge": 0.0,
                "pattern": 0.0,
            }
            cand["confidence"] = 0.0
            enriched.append(cand)
            continue

        explain_ok = bool(cand.get("exec_ok"))
        table_cov = _table_coverage(sql, grounded_tables)
        filter_cov = _filter_coverage(sql, mandatory_filters)
        structural = (
            0.40 * 1.0  # parse passed
            + 0.20 * (1.0 if explain_ok else 0.0)
            + 0.20 * table_cov
            + 0.20 * filter_cov
        )
        judge = float(judge_scores.get(idx, 0.0))
        pattern = float(pattern_scores.get(idx, 0.0))

        if pattern <= 0:
            confidence = 0.375 * structural + 0.625 * judge
        else:
            confidence = 0.30 * structural + 0.50 * judge + 0.20 * pattern
        confidence = max(0.0, min(1.0, confidence))

        cand["scores"] = {
            "parse_ok": 1.0,
            "explain_ok": float(explain_ok),
            "table_coverage": round(table_cov, 4),
            "filter_coverage": round(filter_cov, 4),
            "structural": round(structural, 4),
            "judge": round(judge, 4),
            "pattern": round(pattern, 4),
            "pattern_available": bool(pattern > 0),
        }
        cand["confidence"] = round(confidence, 4)
        enriched.append(cand)

    # Sort highest-confidence first so frontend renders best-first
    enriched.sort(key=lambda c: float(c.get("confidence") or 0.0), reverse=True)
    _log.info(
        "[sql_ranker] Scored %d candidate(s); confidences=%s",
        len(enriched), [c.get("confidence") for c in enriched],
    )
    return {"candidates": enriched}
