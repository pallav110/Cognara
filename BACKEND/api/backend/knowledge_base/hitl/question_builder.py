"""
Gate-1 Question Builder — transforms Agent 3's raw join_clarification_queue
into structured JoinQuestion Pydantic models and persists them via the
HITL queue service.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.hitl.queue_service import bulk_add_questions
from knowledge_base.hitl.schemas import JoinCandidate, JoinQuestion, VALID_QUESTION_KINDS

logger = logging.getLogger(__name__)


def build_question_id(left_table: str, left_column: str) -> str:
    """Deterministic, stable question ID based on source table + column."""
    return f"{left_table}.{left_column}"


def build_join_questions(
    run_id: str,
    join_clarification_queue: List[Dict[str, Any]],
) -> List[JoinQuestion]:
    """Transform Agent 3's raw join_clarification_queue into JoinQuestion models.

    Expected input format (one dict per uncertain join)::

        {
            "left_table": "proposals",
            "left_column": "vendor_fk",
            "candidate_targets": [
                {
                    "right_table": "vendors",
                    "right_column": "id",
                    "confidence": 0.62,
                    "reason": "heuristic_name_match",
                },
            ],
            "question_kind": "low_confidence",   # optional, defaults to "uncertain_join"
        }

    Returns a list of validated JoinQuestion Pydantic models.
    Returns an empty list if the input is empty or all items are malformed.
    """
    if not join_clarification_queue:
        logger.debug("build_join_questions: empty queue — nothing to build")
        return []

    questions: List[JoinQuestion] = []
    skipped = 0

    for idx, raw in enumerate(join_clarification_queue):
        if isinstance(raw, JoinQuestion):
            questions.append(raw)
            continue
        try:
            left_table = str(raw.get("left_table", "")).strip()
            left_column = str(raw.get("left_column", "")).strip()
            raw_targets: List[Dict[str, Any]] = raw.get("candidate_targets") or []

            if not left_table or not left_column:
                logger.warning(
                    "build_join_questions[%d]: missing left_table or left_column — skipping",
                    idx,
                )
                skipped += 1
                continue

            if not raw_targets:
                logger.warning(
                    "build_join_questions[%d]: %s.%s has no candidate_targets — skipping",
                    idx, left_table, left_column,
                )
                skipped += 1
                continue

            question_kind = str(raw.get("question_kind", "low_confidence"))
            if question_kind not in VALID_QUESTION_KINDS:
                logger.warning(
                    "build_join_questions[%d]: %s.%s has invalid question_kind=%r — skipping",
                    idx, left_table, left_column, question_kind,
                )
                skipped += 1
                continue

            candidate_targets = []
            for t in raw_targets:
                rt = str(t.get("right_table", ""))
                rc = str(t.get("right_column", ""))
                if not (rt and rc):
                    continue
                raw_r = str(t.get("reason", ""))
                if raw_r and ("We think" in raw_r or "Is that correct" in raw_r):
                    q_reason = raw_r
                elif question_kind == "type_mismatch":
                    q_reason = (
                        f"Should {left_table}.{left_column} be joined to {rt}.{rc}? "
                        "Their data types differ, so select yes only if this match is correct."
                    )
                elif question_kind == "orphan":
                    q_reason = (
                        f"Should {left_table}.{left_column} be joined to {rt}.{rc}? "
                        "The target table is otherwise disconnected, so please confirm or reject this join."
                    )
                elif question_kind == "multi_target":
                    q_reason = (
                        f"{left_table}.{left_column} references {rt}.{rc} — "
                        "flag this if incorrect, or confirm all if all are valid."
                    )
                elif question_kind == "disagreement":
                    q_reason = (
                        f"Heuristic suggests {left_table}.{left_column} → {rt}.{rc}. "
                        "Select if this is correct, or pick the LLM's alternative."
                    )
                else:
                    q_reason = (
                        f"Should {left_table}.{left_column} be joined to {rt}.{rc}? "
                        "Select yes if this is correct, or reject it if these columns should not be joined."
                    )

                candidate_targets.append(
                    JoinCandidate(
                        right_table=rt,
                        right_column=rc,
                        confidence=float(t.get("confidence", 0.0)),
                        reason=q_reason,
                    )
                )

            if not candidate_targets:
                logger.warning(
                    "build_join_questions[%d]: %s.%s has zero valid candidates after "
                    "filtering — skipping",
                    idx, left_table, left_column,
                )
                skipped += 1
                continue

            question = JoinQuestion(
                question_id=build_question_id(left_table, left_column),
                left_table=left_table,
                left_column=left_column,
                candidate_targets=candidate_targets,
                question_kind=question_kind,
            )
            questions.append(question)

        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            logger.warning(
                "build_join_questions[%d]: malformed entry — %s: %s",
                idx, type(exc).__name__, exc,
            )
            skipped += 1

    if skipped:
        logger.info(
            "build_join_questions: %d built, %d skipped due to missing/invalid fields",
            len(questions), skipped,
        )

    return questions


async def persist_join_questions(
    db: AsyncSession,
    run_id: str,
    company_code: str,
    connection_id: int,
    questions: List[JoinQuestion],
) -> int:
    """Persist a list of JoinQuestion models to kb_hitl_queue.

    Each question is stored as a row with ``gate = 'join_clarification'``
    and the full Pydantic model serialised to JSON as ``payload_json``.

    Returns the number of rows passed to the queue service (inserts may be
    fewer if duplicates are silently skipped).
    """
    if not questions:
        logger.debug("persist_join_questions: no questions to persist")
        return 0

    rows = [
        {
            "company_code": company_code,
            "connection_id": connection_id,
            "run_id": run_id,
            "gate": "join_clarification",
            "question_id": q.question_id,
            "payload_json": q.model_dump_json(),
        }
        for q in questions
    ]

    count = await bulk_add_questions(db, rows)
    logger.info(
        "persist_join_questions: run=%s company=%s → %d questions queued (gate=join_clarification)",
        run_id, company_code, len(questions),
    )
    return count
