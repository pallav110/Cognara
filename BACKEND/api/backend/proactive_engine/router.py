"""Decide which knowledge sources answer a turn.

Order (cheapest first, each step logged):
  0. deterministic fast paths — no sources, greeting, pending clarification,
     single usable source, explicit source mention
  1. decision provider (Jev / Laya / ...) — one calibrated call scoring every
     source plus ``needs_decomposition`` and ``ambiguous``
  2. LLM tie-break for borderline scores or when the provider is unavailable
  3. term-overlap heuristic if every model call failed
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from proactive_engine.config import get_engine_settings
from proactive_engine.decision import (
    DecisionProviderError,
    DecisionQuestion,
    get_decision_provider,
    get_fallback_provider,
)
from proactive_engine.memory import question_terms
from proactive_engine.sources import (
    INDEXING,
    KIND_DOCUMENT,
    KIND_GROUP,
    READY,
    KnowledgeSource,
)
from proactive_engine.tracing import log_stage, timed_stage

ROUTE_DIRECT = "direct"
ROUTE_SINGLE = "single"
ROUTE_MULTI = "multi"
ROUTE_CLARIFY = "clarify"

_GREETING = re.compile(
    r"^\s*(hi+|hello+|hey+|yo|good (morning|afternoon|evening)|thanks?( you)?|thank you|"
    r"ok(ay)?|cool|great|bye|goodbye|cheers)[\s!.,?]*$",
    re.IGNORECASE,
)


@dataclass
class RoutePlan:
    route: str
    targets: list[KnowledgeSource] = field(default_factory=list)
    decompose: bool = False
    driver: str = "fast_path"
    reason: str = ""
    direct_reply: Optional[str] = None
    clarification: Optional[str] = None
    clarification_options: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)
    resume_source: Optional[KnowledgeSource] = None

    def debug(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "driver": self.driver,
            "reason": self.reason,
            "targets": [t.key for t in self.targets],
            "decompose": self.decompose,
            "scores": {k: round(v, 3) for k, v in self.scores.items()},
        }


def _usable(sources: list[KnowledgeSource]) -> list[KnowledgeSource]:
    return [s for s in sources if s.readiness in (READY, INDEXING)]


def _source_question_id(source: KnowledgeSource) -> str:
    return "use__" + re.sub(r"[^a-z0-9_]", "_", source.key.lower())


def _describe(source: KnowledgeSource) -> str:
    if source.kind == KIND_DOCUMENT:
        docs = source.profile.get("documents") or []
        parts = []
        for d in docs[:8]:
            bits = [str(d.get("filename") or "document")]
            if d.get("summary"):
                bits.append(str(d["summary"])[:220])
            if d.get("topics"):
                bits.append("topics: " + ", ".join(map(str, d["topics"][:8])))
            parts.append(" — ".join(bits))
        return f"Uploaded documents '{source.name}': " + ("; ".join(parts) or "no details yet")
    if source.kind == KIND_GROUP:
        members = source.profile.get("members") or []
        names = ", ".join(f"{m.get('name')} ({m.get('engine')})" for m in members[:8])
        return f"Group of databases '{source.name}' queried together: {names}"
    tables = source.profile.get("tables") or []
    return (
        f"{source.engine} database '{source.name}'"
        + (f" with tables: {', '.join(map(str, tables[:40]))}" if tables else "")
    )


_DOC_CUES = re.compile(r"\b(paper|pdf|docx|xlsx|document|documents|file|report|policy|contract)\b")


def _normalize_name(value: str) -> str:
    text = re.sub(r"\.(pdf|docx|xlsx)$", "", (value or "").strip().lower())
    return re.sub(r"[_\-]+", " ", text).strip()


def _mentioned(question: str, sources: list[KnowledgeSource]) -> list[KnowledgeSource]:
    """Sources the user explicitly named in the question.

    Only *explicit* references count: a source name, or a document's
    filename. Auto-extracted `topics` and the LLM-written `summary` are
    topical hints, not names -- matching them here would hijack routing for
    any question that happens to contain a common topic word ("are refunds
    above the limit" is a question about refunds, not a request to open the
    document whose topic list happens to include "refunds"). Topical hints
    feed the decision provider and the heuristic scorer instead, where they
    inform the choice without overriding it.
    """
    q = _normalize_name(question)
    hits: list[KnowledgeSource] = []
    for s in sources:
        names = [s.name]
        if s.kind == KIND_DOCUMENT:
            names += [str(d.get("filename") or "") for d in s.profile.get("documents") or []]
        for name in names:
            stem = _normalize_name(name)
            if len(stem) < 4:
                continue
            tokens = [t for t in stem.split() if len(t) >= 4]
            if stem in q or (len(tokens) >= 2 and all(t in q for t in tokens)):
                hits.append(s)
                break
    # One document in the bind + "the paper/file/pdf" is that document, even when
    # the user does not repeat the exact filename (and another source is named).
    docs = [s for s in sources if s.kind == KIND_DOCUMENT]
    if len(docs) == 1 and docs[0] not in hits and _DOC_CUES.search(question or ""):
        hits.append(docs[0])
    return hits


def _heuristic_scores(question: str, sources: list[KnowledgeSource]) -> dict[str, float]:
    terms = question_terms(question)
    doc_words = {"document", "documents", "pdf", "file", "report", "policy", "contract", "paper", "says", "section", "page"}
    data_words = {"total", "count", "sum", "average", "revenue", "sales", "orders", "trend", "top", "number", "monthly"}
    topical = _topical_hits(question, sources)
    scores: dict[str, float] = {}
    for s in sources:
        vocab = question_terms(_describe(s))
        overlap = len(terms & vocab) / max(1, len(terms))
        bias = 0.0
        if s.kind == KIND_DOCUMENT and terms & doc_words:
            bias = 0.25
        elif s.kind != KIND_DOCUMENT and terms & data_words:
            bias = 0.25
        if s.key in topical:
            # A topical match raises the score so the source stays in the
            # running, but it is weaker than an explicit name mention.
            bias += 0.1
        scores[s.key] = min(1.0, 0.2 + overlap + bias)
    return scores


def _topical_hits(question: str, sources: list[KnowledgeSource]) -> set[str]:
    """Sources whose topics/summary overlap the question.

    A *hint*, not a decision. A topic match says "this document is about
    that", which makes a source worth consulting -- it does not mean the
    user asked for that source and only that source. Used to bias the
    heuristic scorer so a topical match still raises a source's score
    without short-circuiting the router to a single branch.
    """
    terms = question_terms(question)
    if not terms:
        return set()
    hits: set[str] = set()
    for s in sources:
        topical: list[str] = []
        if s.kind == KIND_DOCUMENT:
            for d in s.profile.get("documents") or []:
                topical += [str(t) for t in (d.get("topics") or [])]
                summary = str(d.get("summary") or "")
                if summary:
                    topical += summary.split()
        if not topical:
            continue
        topical_terms = question_terms(" ".join(topical))
        if terms & topical_terms:
            hits.add(s.key)
    return hits


def _clarify_text(sources: list[KnowledgeSource]) -> tuple[str, list[str]]:
    names = [s.name for s in sources]
    return (
        "I can look this up in more than one place. Which should I use — "
        + ", ".join(names[:-1])
        + (" or " if len(names) > 1 else "")
        + names[-1]
        + "? (Or say 'all' and I'll check everything.)",
        names + ["all"],
    )


def _greeting_reply(sources: list[KnowledgeSource]) -> str:
    if not sources:
        return (
            "Hi! Attach a database or upload a document and ask me anything about it — "
            "I'll find the answer and show where it came from."
        )
    names = ", ".join(s.name for s in sources[:4])
    return f"Hi! I'm ready to answer questions from {names}. What would you like to know?"


async def plan_route(
    *,
    question: str,
    sources: list[KnowledgeSource],
    history: list[dict[str, Any]],
    memory_hits: list[dict[str, Any]],
    clarifications_used: int,
    forced_source_keys: Optional[list[str]] = None,
) -> RoutePlan:
    settings = get_engine_settings()
    usable = _usable(sources)

    if forced_source_keys:
        forced = [s for s in usable if s.key in set(forced_source_keys)]
        if forced:
            return RoutePlan(
                route=ROUTE_SINGLE if len(forced) == 1 else ROUTE_MULTI,
                targets=forced,
                decompose=len(forced) > 1,
                reason="user_selected_sources",
            )

    if _GREETING.match(question or ""):
        return RoutePlan(route=ROUTE_DIRECT, direct_reply=_greeting_reply(usable), reason="greeting")

    if not usable:
        reply = (
            "This chat is not bound to a connection or group. Open it from a data source or a group."
            if not sources
            else "None of the attached sources are available right now — they may still be processing or were removed."
        )
        return RoutePlan(route=ROUTE_DIRECT, direct_reply=reply, reason="no_usable_sources")

    if len(usable) == 1:
        return RoutePlan(route=ROUTE_SINGLE, targets=usable, reason="single_source")

    mentioned = _mentioned(question, usable)
    if mentioned:
        return RoutePlan(
            route=ROUTE_SINGLE if len(mentioned) == 1 else ROUTE_MULTI,
            targets=mentioned,
            decompose=len(mentioned) > 1,
            reason="source_mentioned",
        )

    questions = [
        DecisionQuestion(
            id=_source_question_id(s),
            instructions=(
                f"Is this knowledge source needed to answer the user's question? Source: {_describe(s)}"
            ),
            true_when="the source likely contains data, facts or text required for the answer",
            false_when="the source is unrelated to the question",
        )
        for s in usable
    ]
    questions.append(
        DecisionQuestion(
            id="needs_decomposition",
            instructions=(
                "Does the question contain several distinct parts that must be answered separately "
                "(for example a metric from a database AND a rule from a document) before combining?"
            ),
        )
    )
    questions.append(
        DecisionQuestion(
            id="ambiguous",
            instructions=(
                "Is the question so vague that no reasonable interpretation can be answered without "
                "asking the user first? Follow-ups that the history resolves are NOT ambiguous."
            ),
        )
    )
    state = {
        "question": question,
        "recent_history": [
            {"role": m.get("role"), "content": str(m.get("content") or "")[:300]} for m in history[-4:]
        ],
        "remembered_clarifications": [
            {"question": h["question"][:200], "answer": h["answer"][:200]} for h in memory_hits[:2]
        ],
        "sources": [s.summary_for_router() for s in usable],
    }

    probs: dict[str, float] = {}
    driver = "heuristic"
    provider = get_decision_provider(settings.decision)
    if provider.available():
        try:
            with timed_stage("decision_call", provider=provider.name, questions=len(questions)) as extra:
                outcome = await provider.evaluate(state, questions)
                extra["results"] = {k: round(v, 3) for k, v in outcome.probabilities.items()}
            probs = dict(outcome.probabilities)
            driver = f"decision:{provider.name}"
        except DecisionProviderError as exc:
            log_stage("decision_unavailable", provider=provider.name, error=str(exc))

    source_ids = [_source_question_id(s) for s in usable]
    threshold = settings.decision.threshold
    margin = settings.decision.borderline_margin
    borderline = [qid for qid in source_ids if qid in probs and abs(probs[qid] - threshold) < margin]
    missing = [qid for qid in source_ids if qid not in probs]
    fallback = get_fallback_provider(settings.decision)
    if fallback is not None and (borderline or missing or not probs):
        try:
            with timed_stage("decision_fallback", provider=fallback.name, borderline=len(borderline)) as extra:
                fb = await fallback.evaluate(state, questions)
                extra["results"] = {k: round(v, 3) for k, v in fb.probabilities.items()}
            for qid, p in fb.probabilities.items():
                probs[qid] = (probs[qid] + p) / 2 if qid in probs and qid not in missing else p
            driver = driver + "+llm" if driver.startswith("decision") else "llm"
        except DecisionProviderError as exc:
            log_stage("decision_fallback_unavailable", error=str(exc))

    if not any(qid in probs for qid in source_ids):
        heur = _heuristic_scores(question, usable)
        probs.update({_source_question_id(s): heur[s.key] for s in usable})
        driver = "heuristic"

    scores = {s.key: float(probs.get(_source_question_id(s), 0.0)) for s in usable}
    selected = [s for s in usable if scores[s.key] >= threshold]
    ambiguous = float(probs.get("ambiguous", 0.0))
    decompose = float(probs.get("needs_decomposition", 0.0)) >= threshold

    if not selected:
        best = max(usable, key=lambda s: scores[s.key])
        if (
            ambiguous >= 0.8
            and not memory_hits
            and clarifications_used < settings.max_clarifications_per_turn
        ):
            text, options = _clarify_text(usable)
            return RoutePlan(
                route=ROUTE_CLARIFY,
                clarification=text,
                clarification_options=options,
                driver=driver,
                scores=scores,
                reason="ambiguous_no_source_selected",
            )
        # Prefer trying over asking: the strongest candidate, or everything when nothing stands out.
        selected = [best] if scores[best.key] >= 0.25 else list(usable)
        reason = "best_effort_top_source" if len(selected) == 1 else "best_effort_all_sources"
    else:
        reason = "decision_selected"

    selected = selected[: settings.max_parallel_branches]
    return RoutePlan(
        route=ROUTE_SINGLE if len(selected) == 1 else ROUTE_MULTI,
        targets=selected,
        decompose=decompose and len(selected) > 1,
        driver=driver,
        scores=scores,
        reason=reason,
    )


def resolve_clarification_choice(answer: str, sources: list[KnowledgeSource]) -> Optional[list[str]]:
    """Map a reply to an engine source clarification back to source keys."""
    text = (answer or "").strip().lower()
    if not text:
        return None
    if text in {"all", "both", "everything", "all of them"}:
        return [s.key for s in _usable(sources)]
    picked = [s.key for s in _usable(sources) if s.name and s.name.lower() in text]
    return picked or None
