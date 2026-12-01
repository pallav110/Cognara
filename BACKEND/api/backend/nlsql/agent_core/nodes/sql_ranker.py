"""sql_ranker — feedback_regenerate graph variant.

Hybrid scoring of candidates produced upstream. Each candidate is scored on
three dimensions and fused into a single confidence in [0, 1]:

  M1 — structural (continuous):
       parse_ok (sqlglot)         x 0.40
       explain_ok (from executor) x 0.20
       table_coverage             x 0.20  (tables_in_sql ∩ grounded) / tables_in_sql
       filter_coverage            x 0.20  mandatory filter fragment match ratio

  M2 — LLM judge rubric (single call rates ALL candidates together):
       intent_match, schema_correctness, filter_completeness, efficiency
       judge_score = mean(dims) / 100

  M3 — KB pattern similarity (Qdrant cosine vs accepted patterns):
       max cosine vs doc_type in {query_pattern, feedback_rule, training_example}

  Fusion (when parse_ok):
       confidence = 0.30 * structural + 0.50 * judge_score + 0.20 * pattern_score

  Hard gate:
       parse_ok = 0  →  confidence = 0.0  (M2 + M3 skipped)

The sql_ranker is the ONLY ranking authority. batch_executor and batch_validator
publish raw flags (exec_ok, validator_ok, findings) onto each candidate; ranker
reads them and converts them to numbers.
"""
import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional

from nlsql.agent_core.state import SQLAgentState
from nlsql.agent_core.prompts import JUDGE_RUBRIC_PROMPT
from nlsql.agent_core.reasoning import stream_reasoning
from services.llm_provider import get_llm

_log = logging.getLogger("nlsql.agent_core.nodes.sql_ranker")

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


# ── Structural helpers ──────────────────────────────────────────────────────

def _try_parse(sql: str, dialect: str) -> bool:
    if not sql.strip():
        return False
    try:
        import sqlglot  # type: ignore
        try:
            sqlglot.parse_one(sql, read=dialect)
            return True
        except Exception:
            try:
                sqlglot.parse_one(sql)
                return True
            except Exception:
                return False
    except ImportError:
        # Fallback: very lenient SELECT detection
        return bool(re.match(r"\s*(WITH|SELECT)\b", sql, re.IGNORECASE))


def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower().replace("`", "")).strip()


_TABLE_REF_RE = re.compile(r'\b(?:FROM|JOIN)\s+`?([A-Za-z_][A-Za-z0-9_.]*)`?', re.IGNORECASE)


def _extract_referenced_tables(sql: str) -> List[str]:
    """Pull every identifier that follows FROM / JOIN. Heuristic, not AST-perfect."""
    return list({m.group(1) for m in _TABLE_REF_RE.finditer(sql or "")})


def _table_coverage(sql: str, grounded_tables: List[str]) -> float:
    """No-hallucination metric: every table the SQL references must be in the
    grounded set. A SQL that touches only 2 of 12 grounded tables is fine if
    those 2 are both grounded — what we're guarding against is fabricated names.
    """
    if not grounded_tables:
        return 1.0
    refs = _extract_referenced_tables(sql)
    if not refs:
        return 1.0  # nothing to evaluate (e.g. SELECT 1) — neutral
    grounded_set = {_normalize(t) for t in grounded_tables}
    in_grounded = sum(1 for t in refs if _normalize(t) in grounded_set)
    return in_grounded / len(refs)


def _filter_coverage(sql: str, mandatory_filters: List[Dict[str, Any]]) -> float:
    if not mandatory_filters:
        return 1.0
    sql_norm = _normalize(sql)
    fragments = [
        _normalize(mf.get("sql_fragment") or "")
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
    state: SQLAgentState,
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

    user_msg = (
        f"User question:\n{state.get('query', '')}\n\n"
        f"Assembled context (KB rules, schema, mandatory filters):\n"
        f"{state.get('assembled_context', '')[:8000]}\n\n"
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
    except Exception as exc:  # noqa: BLE001
        _log.warning("[sql_ranker] LLM judge failed: %s", exc)
        return {}


# ── Pattern similarity (Qdrant cosine vs accepted KB) ──────────────────────

async def _run_pattern_similarity(
    candidates: List[Dict[str, Any]],
    company_code: str,
    connection_id: Optional[int],
) -> Dict[int, float]:
    runnables = [
        (i, c) for i, c in enumerate(candidates)
        if (c.get("sql") or "").strip() and c.get("validator_ok") is not False
    ]
    if not runnables or not company_code:
        return {}

    def _sync() -> Dict[int, float]:
        try:
            from services.vector_db import (
                _context_kb_collection_name,
                _get_genai_client,
                EMBEDDING_MODEL,
                VECTOR_SIZE,
                get_qdrant_client,
            )
            from google.genai import types as genai_types  # type: ignore
            from qdrant_client.models import (
                FieldCondition,
                Filter,
                MatchAny,
                MatchValue,
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[sql_ranker] pattern similarity deps unavailable: %s", exc)
            return {}

        try:
            client = get_qdrant_client()
            collection = _context_kb_collection_name(company_code)
            if not client.collection_exists(collection):
                return {}
        except Exception as exc:  # noqa: BLE001
            _log.warning("[sql_ranker] qdrant client init failed: %s", exc)
            return {}

        try:
            genai_client = _get_genai_client()
            texts = [c.get("sql") or "" for _, c in runnables]
            embeddings = []
            for t in texts:
                resp = genai_client.models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=t,
                    config=genai_types.EmbedContentConfig(
                        task_type="RETRIEVAL_QUERY",
                        output_dimensionality=VECTOR_SIZE,
                    ),
                )
                embeddings.append(resp.embeddings[0].values)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[sql_ranker] embed failed: %s", exc)
            return {}

        out: Dict[int, float] = {}
        must = [
            FieldCondition(
                key="doc_type",
                match=MatchAny(any=["query_pattern", "feedback_rule", "training_example", "context_rule"]),
            ),
            FieldCondition(key="is_active", match=MatchValue(value=True)),
        ]
        if connection_id is not None:
            must.append(FieldCondition(key="connection_id", match=MatchValue(value=connection_id)))
        for (idx, _), vec in zip(runnables, embeddings):
            try:
                resp = client.query_points(
                    collection_name=collection,
                    query=vec,
                    using="dense",
                    query_filter=Filter(must=must),
                    limit=5,
                )
                top = max((float(p.score) for p in resp.points), default=0.0)
            except Exception as exc:  # noqa: BLE001
                _log.warning("[sql_ranker] qdrant search failed for cand %d: %s", idx, exc)
                top = 0.0
            out[idx] = max(0.0, min(1.0, top))
        return out

    try:
        return await asyncio.to_thread(_sync)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[sql_ranker] pattern similarity wrapper failed: %s", exc)
        return {}


# ── Main node ───────────────────────────────────────────────────────────────

async def sql_ranker_node(state: SQLAgentState) -> dict:
    candidates: List[Dict[str, Any]] = list(state.get("candidates") or [])
    if not candidates:
        return {"candidates": []}

    dialect = (state.get("sql_dialect") or state.get("db_type") or "mysql").lower()
    grounded_tables = list(state.get("grounded_tables") or [])
    mandatory_filters = list(state.get("mandatory_filters") or [])
    company_code = state.get("company_code", "") or ""
    connection_id = state.get("connection_id")

    await stream_reasoning(
        "sql_ranker",
        "sql_ranker",
        f"Scoring {len(candidates)} candidate(s) on structural, LLM judge, and KB pattern similarity.",
    )

    # Run M2 (judge) + M3 (pattern) in parallel
    judge_task = asyncio.create_task(_run_llm_judge(candidates, state))
    pattern_task = asyncio.create_task(_run_pattern_similarity(candidates, company_code, connection_id))
    judge_scores, pattern_scores = await asyncio.gather(judge_task, pattern_task)

    enriched: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        sql = (cand.get("sql") or "").strip()
        parse_ok = _try_parse(sql, dialect)
        # batch_validator marks clarification stubs / empty SQL invalid before
        # we get here. Honour that flag so the ranker can't accidentally
        # promote a non-query candidate above a real one.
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

        # Renormalize weights when pattern_score is unavailable. An empty KB
        # (or a fresh tenant with no accepted query_patterns / feedback_rules)
        # would otherwise cap every candidate at 0.80 even when both other
        # signals are perfect — turning every score into "low" or "medium".
        # Treat `pattern == 0` as "no signal" rather than "bad signal" and
        # redistribute its weight across structural + judge proportionally.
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
