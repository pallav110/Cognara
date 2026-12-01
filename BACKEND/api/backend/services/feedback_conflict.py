"""Write-time feedback conflict detection and live-rule supersede."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import Feedback
from services.llm_provider import get_llm_lite

_log = logging.getLogger(__name__)

SEARCH_SCORE_GATE = 0.60
LLM_FAIL_SCORE_GATE = 0.65

_VERDICT_PROMPT = """You compare a NEW feedback rule against EXISTING live rules.

A conflict means the existing rule applies to the SAME kind of question AND
disagrees with (or would override) the new rule. Similar topic + different
instruction = conflict. Unrelated questions = not a conflict.

New user question: {query}
New rule: {new_rule}

Existing live rules:
{existing_json}

Return JSON only:
{{"conflict_ids": [<feedback_id integers that conflict>]}}
If none conflict, return {{"conflict_ids": []}}.
"""


def _parse_json(content: str) -> dict:
    clean = re.sub(r"```[a-z]*", "", content or "").strip().strip("`")
    try:
        data = json.loads(clean)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", content or "")
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}


async def search_live_neighbors(
    *,
    query: str,
    company_code: str,
    connection_id: int,
    top_k: int = 8,
) -> list[dict[str, Any]]:
    search = (query or "").strip()
    if not search or not company_code or not connection_id:
        return []
    try:
        from services.vector_db import search_feedback_instructions

        hits = await search_feedback_instructions(
            query=search,
            company_code=company_code,
            connection_id=connection_id,
            top_k=top_k,
            score_threshold=SEARCH_SCORE_GATE,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("search_live_neighbors failed: %s", exc)
        return []
    out: list[dict[str, Any]] = []
    for hit in hits or []:
        text = (hit.get("rule_text") or "").strip()
        if not text:
            continue
        score = float(hit.get("score") or 0.0)
        if score < SEARCH_SCORE_GATE and not hit.get("always_apply"):
            continue
        out.append({
            "feedback_id": hit.get("feedback_id"),
            "rule_text": text,
            "source_question": (hit.get("source_question") or "").strip(),
            "score": round(score, 4),
            "always_apply": bool(hit.get("always_apply", False)),
        })
    return out


async def _resolve_mysql_row(
    db: AsyncSession,
    *,
    company_id: str,
    connection_id: int,
    hit: dict[str, Any],
    exclude_id: Optional[int] = None,
) -> Optional[Feedback]:
    fid = hit.get("feedback_id")
    if fid not in (None, ""):
        try:
            row = await db.get(Feedback, int(fid))
        except (TypeError, ValueError):
            row = None
        if (
            row is not None
            and row.connection_id == connection_id
            and row.company_id == company_id
            and (exclude_id is None or row.id != exclude_id)
            and bool(row.is_active)
        ):
            return row
    text = (hit.get("rule_text") or "").strip()
    if not text:
        return None
    result = await db.execute(
        select(Feedback).where(
            Feedback.company_id == company_id,
            Feedback.connection_id == connection_id,
            Feedback.is_active == 1,
            Feedback.review_status == "accepted",
            Feedback.rule_text == text,
        ).limit(1)
    )
    row = result.scalar_one_or_none()
    if row is not None and (exclude_id is None or row.id != exclude_id):
        return row
    return None


async def llm_conflict_ids(
    *,
    query: str,
    new_rule: str,
    neighbors: list[dict[str, Any]],
) -> Optional[set[int]]:
    """Return conflicting neighbor ids, or None if the LLM call failed."""
    numbered = []
    for hit in neighbors:
        fid = hit.get("feedback_id")
        if fid in (None, ""):
            continue
        try:
            numbered.append({
                "feedback_id": int(fid),
                "source_question": hit.get("source_question") or "",
                "rule_text": hit.get("rule_text") or "",
            })
        except (TypeError, ValueError):
            continue
    if not numbered:
        return set()
    prompt = _VERDICT_PROMPT.format(
        query=(query or "")[:400],
        new_rule=(new_rule or "")[:400],
        existing_json=json.dumps(numbered, indent=2)[:3000],
    )
    try:
        response = await get_llm_lite().ainvoke([{"role": "user", "content": prompt}])
        data = _parse_json(getattr(response, "content", "") or "")
        raw_ids = data.get("conflict_ids") or []
        allowed = {item["feedback_id"] for item in numbered}
        out: set[int] = set()
        for item in raw_ids:
            try:
                fid = int(item)
            except (TypeError, ValueError):
                continue
            if fid in allowed:
                out.add(fid)
        return out
    except Exception as exc:  # noqa: BLE001
        _log.warning("llm_conflict_ids failed: %s", exc)
        return None


async def find_conflicting(
    db: AsyncSession,
    *,
    query: str,
    new_rule: str,
    company_code: str,
    connection_id: int,
    exclude_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Live approved neighbors that conflict with new_rule. Empty = no picker."""
    rule = (new_rule or "").strip()
    if not rule:
        return []
    neighbors = await search_live_neighbors(
        query=query or rule,
        company_code=company_code,
        connection_id=connection_id,
    )
    if not neighbors:
        return []

    hydrated: list[dict[str, Any]] = []
    for hit in neighbors:
        row = await _resolve_mysql_row(
            db,
            company_id=company_code,
            connection_id=connection_id,
            hit=hit,
            exclude_id=exclude_id,
        )
        if row is None:
            continue
        hydrated.append({
            "feedback_id": row.id,
            "rule_text": (row.rule_text or hit.get("rule_text") or "").strip(),
            "source_question": (row.original_query or hit.get("source_question") or "").strip(),
            "score": hit.get("score"),
        })
    if not hydrated:
        return []

    verdict = await llm_conflict_ids(query=query, new_rule=rule, neighbors=hydrated)
    if verdict is None:
        return [
            item for item in hydrated
            if float(item.get("score") or 0.0) >= LLM_FAIL_SCORE_GATE
        ]
    if not verdict:
        return []
    return [item for item in hydrated if item["feedback_id"] in verdict]


async def deactivate_live_conflicts(
    db: AsyncSession,
    *,
    winner: Feedback,
    company_code: str,
    conflicts: list[dict[str, Any]],
) -> list[int]:
    """Turn off other live conflicting rows and delete their Qdrant points."""
    from services.vector_db import delete_feedback_instruction, delete_feedback_sql_example

    if winner.company_id != company_code:
        raise ValueError("Feedback winner does not belong to the requested company")

    deactivated: list[int] = []
    seen: set[int] = set()
    for item in conflicts:
        fid = item.get("feedback_id")
        if fid in (None, "", winner.id) or fid in seen:
            continue
        try:
            fid_int = int(fid)
        except (TypeError, ValueError):
            continue
        seen.add(fid_int)
        row = await db.get(Feedback, fid_int)
        if (
            row is None
            or row.company_id != company_code
            or row.connection_id != winner.connection_id
            or not bool(row.is_active)
        ):
            continue
        row.is_active = 0
        note = (row.review_notes or "").strip()
        extra = f"Superseded by feedback {winner.id}"
        row.review_notes = f"{note}\n{extra}".strip() if note else extra
        try:
            await delete_feedback_instruction(
                company_code, row.connection_id, row.qdrant_point_id,
            )
            await delete_feedback_sql_example(
                company_code, row.connection_id, row.qdrant_point_id,
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("deactivate qdrant failed feedback_id=%s: %s", row.id, exc)
        deactivated.append(row.id)
        _log.info(
            "superseded feedback_id=%s by winner=%s company=%s",
            row.id, winner.id, company_code,
        )
    return deactivated
