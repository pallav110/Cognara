"""Batched, non-authoritative business-language rewriting for HITL and review UI."""

import asyncio
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from pydantic import BaseModel, Field, field_validator

from config.settings import KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

_BATCH_SIZE = 25
_TECHNICAL_COPY = re.compile(
    r"(?:\b(?:select|from|where|join|group\s+by|nullif|ifnull)\b|"
    r"\b[a-zA-Z_][\w]*\.[a-zA-Z_][\w]*\b|->|=>|=)",
    re.IGNORECASE,
)


class BusinessCopyItem(BaseModel):
    item_id: str
    title: Optional[str] = Field(default=None, max_length=160)
    summary: Optional[str] = Field(default=None, max_length=600)
    question_text: Optional[str] = Field(default=None, max_length=600)
    why_this_matters: Optional[str] = Field(default=None, max_length=600)
    option_labels: Dict[str, str] = Field(default_factory=dict)

    @field_validator("option_labels", mode="before")
    @classmethod
    def _coerce_option_labels(cls, value: Any) -> Any:
        if isinstance(value, str):
            import json

            try:
                parsed = json.loads(value)
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return value


class BusinessCopyBatch(BaseModel):
    items: List[BusinessCopyItem] = Field(default_factory=list)


_PROMPT = """Rewrite the supplied UI copy for a non-technical business user.

Rules:
- Preserve every item_id and option_id exactly.
- Preserve meaning. Do not add facts, recommendations, approvals, or evidence.
- Never mention SQL, joins, schemas, tables, columns, keys, identifiers, formulas,
  database types, record keys, dotted names, or implementation details.
- Questions must ask only a business decision the system cannot determine.
- Options must describe business outcomes, not implementation choices.
- Use short, plain language. Return every input item exactly once.

Items:
{items}
"""


def _safe_text(candidate: Any, fallback: Any) -> Any:
    text = str(candidate or "").strip()
    return fallback if not text or _TECHNICAL_COPY.search(text) else text


async def rewrite_business_copy_batch(items: List[Dict[str, Any]]) -> Dict[str, BusinessCopyItem]:
    """Return validated rewrites keyed by ID; unavailable/unsafe output falls back."""
    if not items:
        return {}
    rewritten: Dict[str, BusinessCopyItem] = {}
    for offset in range(0, len(items), _BATCH_SIZE):
        batch = items[offset : offset + _BATCH_SIZE]
        allowed = {str(item["item_id"]): item for item in batch}
        try:
            from knowledge_base.utils.llm_provider import get_gemini_llm

            # Gemini Flash rejects nested $defs under function_calling; json_mode works.
            structured = get_gemini_llm().with_structured_output(
                BusinessCopyBatch,
                method="json_mode",
            )
            result = await asyncio.wait_for(
                structured.ainvoke(_PROMPT.format(items=batch)),
                timeout=max(1.0, KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS),
            )
            for candidate in result.items:
                source = allowed.get(candidate.item_id)
                if source is None:
                    continue
                option_fallbacks = source.get("option_labels") or {}
                candidate.title = _safe_text(candidate.title, source.get("title"))
                candidate.summary = _safe_text(candidate.summary, source.get("summary"))
                candidate.question_text = _safe_text(
                    candidate.question_text, source.get("question_text")
                )
                candidate.why_this_matters = _safe_text(
                    candidate.why_this_matters, source.get("why_this_matters")
                )
                candidate.option_labels = {
                    option_id: _safe_text(candidate.option_labels.get(option_id), fallback)
                    for option_id, fallback in option_fallbacks.items()
                }
                rewritten[candidate.item_id] = candidate
            logger.info(
                "KB_BUSINESS_COPY_BATCH_COMPLETE requested=%s accepted=%s batch_offset=%s",
                len(batch),
                sum(item_id in rewritten for item_id in allowed),
                offset,
            )
        except Exception as exc:
            logger.warning(
                "KB_BUSINESS_COPY_BATCH_FALLBACK requested=%s batch_offset=%s error_type=%s",
                len(batch),
                offset,
                type(exc).__name__,
            )
    return rewritten


async def rewrite_question_payloads(payloads: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    requests = [
        {
            "item_id": str(payload["question_id"]),
            "question_text": payload.get("question_text"),
            "why_this_matters": payload.get("why_this_matters"),
            "option_labels": {
                str(option["option_id"]): option.get("label")
                for option in payload.get("options", [])
            },
        }
        for payload in payloads
    ]
    rewrites = await rewrite_business_copy_batch(requests)
    for payload in payloads:
        rewrite = rewrites.get(str(payload["question_id"]))
        if rewrite is None:
            continue
        payload["question_text"] = rewrite.question_text
        payload["why_this_matters"] = rewrite.why_this_matters
        labels = rewrite.option_labels
        for option in payload.get("options", []):
            option["label"] = labels.get(str(option["option_id"]), option.get("label"))
    return payloads


ProgressCallback = Callable[[int, int], Union[None, Awaitable[None]]]


async def rewrite_review_displays(
    items: List[Dict[str, Any]],
    *,
    progress_callback: Optional[ProgressCallback] = None,
) -> None:
    """Rewrite review row display copy in batches; optional progress (done, total items)."""
    total = len(items)
    if total == 0:
        return
    done = 0
    for offset in range(0, total, _BATCH_SIZE):
        batch = items[offset : offset + _BATCH_SIZE]
        requests = [
            {
                "item_id": str(item["item_id"]),
                "title": (item.get("display") or {}).get("title"),
                "summary": (item.get("display") or {}).get("summary"),
            }
            for item in batch
        ]
        rewrites = await rewrite_business_copy_batch(requests)
        for item in batch:
            rewrite = rewrites.get(str(item["item_id"]))
            if rewrite is None:
                continue
            display = item.setdefault("display", {})
            if not isinstance(display, dict):
                display = {}
                item["display"] = display
            display["title"] = rewrite.title
            display["summary"] = rewrite.summary
        done = min(total, offset + len(batch))
        if progress_callback is not None:
            result = progress_callback(done, total)
            if asyncio.iscoroutine(result):
                await result
