"""Merge branch evidence into one user-facing answer (streamed).

Only used when 2+ branches produced evidence. The prompt is evidence-bound:
every claim must come from a branch, sources are cited as [S1], [S2] …, and
parts no source covers are reported as not available.
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator, Optional

from models import User
from proactive_engine.executors import (
    ABSTAINED,
    ANSWERED,
    CLARIFICATION,
    FAILED,
    PENDING,
    BranchResult,
)
from proactive_engine.tracing import log_stage

_MAX_ROWS_IN_PROMPT = 20


def _user_context(user: User) -> str:
    name = str(getattr(user, "name", "") or getattr(user, "username", "") or "").strip()
    roles_raw = getattr(user, "roles", None)
    try:
        roles = json.loads(roles_raw) if isinstance(roles_raw, str) else (roles_raw or [])
    except ValueError:
        roles = []
    bits = []
    if name:
        bits.append(f"name: {name}")
    if roles:
        bits.append("roles: " + ", ".join(map(str, roles)))
    return "; ".join(bits)


def evidence_label(index: int) -> str:
    return f"S{index + 1}"


def _evidence_block(index: int, result: BranchResult) -> str:
    label = evidence_label(index)
    head = f"[{label}] source={result.source.name} ({result.source.kind}) sub_question={result.question!r}"
    if result.status == ANSWERED:
        parts = [head, f"answer: {result.text[:2500]}"]
        if result.analytical:
            rows = (result.analytical.get("rows") or [])[:_MAX_ROWS_IN_PROMPT]
            parts.append(f"rows_total: {result.analytical.get('rows_count')}")
            if rows:
                parts.append("rows: " + json.dumps(rows, default=str)[:3000])
        for i, cit in enumerate(result.citations[:6]):
            parts.append(f"citation {label}.{i + 1}: {cit.get('citation')} — {str(cit.get('quote') or '')[:300]}")
        return "\n".join(parts)
    if result.status == CLARIFICATION:
        return f"{head}\nstatus: needs clarification from the user: {result.text}"
    if result.status == PENDING:
        return f"{head}\nstatus: still processing: {result.text}"
    if result.status == ABSTAINED:
        return f"{head}\nstatus: this source does not contain the answer"
    return f"{head}\nstatus: failed ({(result.error or '')[:200]})"


def build_prompt(
    question: str,
    results: list[BranchResult],
    *,
    user: User,
    memory_hits: list[dict[str, Any]],
) -> str:
    evidence = "\n\n".join(_evidence_block(i, r) for i, r in enumerate(results))
    memory = "\n".join(f"- {h['question'][:160]} → {h['answer'][:160]}" for h in memory_hits[:3])
    user_ctx = _user_context(user)
    return (
        "You are Proactive, a business analyst assistant. Write the final answer to the user's "
        "question using ONLY the evidence below.\n"
        "Rules:\n"
        "- Lead with the direct answer in 1-2 sentences, then supporting detail.\n"
        "- Cite every fact with its evidence label, e.g. [S1] or [S2.1] for a document citation.\n"
        "- When database numbers and document statements relate (e.g. actuals vs a policy/target), "
        "connect them explicitly.\n"
        "- If a part of the question is not covered by any evidence, say plainly that it is not "
        "available in the attached knowledge. Never invent numbers or facts.\n"
        "- If a source still needs a clarification or is still processing, mention it in one line.\n"
        "- Don't reproduce full tables; the UI shows them. Use short markdown.\n"
        + (f"\nUSER: {user_ctx}\n" if user_ctx else "")
        + (f"\nKNOWN PREFERENCES / EARLIER CLARIFICATIONS:\n{memory}\n" if memory else "")
        + f"\nQUESTION: {question}\n\nEVIDENCE:\n{evidence}\n"
    )


def fallback_text(results: list[BranchResult]) -> str:
    parts = []
    for i, r in enumerate(results):
        if r.status == ANSWERED and r.text:
            parts.append(f"**{r.source.name}** [{evidence_label(i)}]\n\n{r.text}")
    return "\n\n".join(parts)


async def compose_stream(
    question: str,
    results: list[BranchResult],
    *,
    user: User,
    memory_hits: list[dict[str, Any]],
) -> AsyncIterator[str]:
    from proactive_engine.llm_pool import get_engine_lite_llm

    prompt = build_prompt(question, results, user=user, memory_hits=memory_hits)
    produced = False
    try:
        async for chunk in get_engine_lite_llm(streaming=True).astream(prompt):
            text = getattr(chunk, "content", "") or ""
            if isinstance(text, list):
                text = "".join(str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in text)
            if text:
                produced = True
                yield text
    except Exception as exc:  # noqa: BLE001
        log_stage("compose_fallback", error=f"{type(exc).__name__}: {exc}")
    if not produced:
        yield fallback_text(results) or "I couldn't combine the answers from the attached sources."


def not_available_text(results: list[BranchResult], question: Optional[str] = None) -> str:
    checked = ", ".join(dict.fromkeys(r.source.name for r in results)) or "the attached sources"
    failures = [r for r in results if r.status == FAILED]
    text = f"I checked {checked}, but this information isn't available in any of the attached knowledge."
    if failures and len(failures) == len(results):
        text = f"I couldn't get an answer from {checked} right now. Please try again in a moment."
        return text
    # "Show me the diagram" is answered by saying the document has no picture,
    # not by saying the information isn't in the knowledge. The reader asked for
    # a picture; the honest answer is about pictures.
    if question:
        try:
            from document_intelligence.figure_serving import asks_for_a_figure

            if asks_for_a_figure(question):
                # Only claim there are no pictures when we actually know that.
                # The branch carries the figures it found; if it found any,
                # saying "there are none" is a false statement about the
                # document, and the picture is already on its way to the
                # reader in the figure block.
                figures = [
                    f
                    for r in results
                    for f in ((r.meta or {}).get("figures") or [])
                    if isinstance(f, dict)
                ]
                if figures:
                    return (
                        f"I checked {checked} for diagrams, figures and images, and found "
                        f"{len(figures)} of them — I am showing the ones that match below. "
                        "Ask me a question about any of them and I will answer from the "
                        "passages around them."
                    )
                return (
                    f"I checked {checked} for diagrams, figures and images, and there are none "
                    "in it — it is made up of text and tables only. Ask me a question about "
                    "its contents and I will answer from the passages."
                )
        except Exception:  # noqa: BLE001 - the wording must never break the answer
            pass
    return text
