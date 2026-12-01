"""Intent routing and session-aware query rewrite for document Q&A."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional

from document_intelligence.observability import _preview_text, log_decision

Intent = Literal["document", "greeting", "platform", "unclear"]
QueryType = Literal["overview", "specific_fact", "compare_docs", "followup"]
DecisionQueryUnderstandingMode = Literal["off", "shadow", "live"]
LlmFn = Callable[[str], str]

_GREETING_RE = re.compile(
    r"^\s*(hi|hello|hey|thanks|thank you|good morning|good afternoon|good evening)\b",
    re.I,
)

# A word that means the message is asking about the documents, not just saying
# hello. "Hello what is this doc" is a *document* question that happens to open
# with a greeting -- answering it with "try asking what a paper covers" sends
# the reader away from the question they just asked.
_QUESTION_WORD_RE = re.compile(
    r"\b(?:what|what's|whats|who|whom|whose|which|when|where|why|how|"
    r"explain|describe|summarise|summarize|summary|tell|show|list|give|"
    r"find|cover|about|difference|compare|means?|is|are|was|were|does|do|"
    r"can|could|would|should|give|outline|overview|detail|goes|contains?|"
    r"happens?|purpose|goal|main|primary|topic|theme|subject|content)\b",
    re.I,
)

# Words that name the document itself. When the reader points at a document,
# the message is about that document -- "this doc", "the paper", "it".
_DOC_REFERENCE_RE = re.compile(
    r"\b(?:doc|docs|document|documents|paper|papers|file|files|pdf|"
    r"report|reports|book|chapter|section|material|it|this|that|these|those)\b",
    re.I,
)
_FOLLOWUP_RE = re.compile(
    r"\b(both|them|these|those|the two|difference|compare|versus|vs\.?|between)\b",
    re.I,
)
_CROSS_DOC_COMPARE_RE = re.compile(
    r"(?:"
    r"\b(?:diff|difference)\b.*\b(?:both|them|these|those|two)\b|"
    r"\b(?:both|them)\b.*\b(?:diff|difference)\b|"
    r"\bdiff\s+btw\b|"
    r"\bdifference between them\b|"
    r"\bcompare\s+(?:them|both|these|those)\b|"
    r"\bcompare\b.*\b(?:bert|transformer|attention|both|documents?|papers?)\b|"
    r"\b(?:bert|transformer).+\bvs\.?\b|"
    r"\b(?:versus|vs\.?)\b.*\b(?:bert|transformer|training|architectures?|objectives?)\b"
    r")",
    re.I,
)
_IN_PAPER_COMPARISON_RE = re.compile(
    r"\b(?:comparison|compare)\s+(?:ELMo|GPT|OpenAI|masked|MLM|BLEU|SQuAD|SWAG)\b",
    re.I,
)
_PRONOUN_RE = re.compile(
    r"\b(it|its|they|them|this|that|those|these|both)\b",
    re.I,
)
_OVERVIEW_RE = re.compile(
    r"(?:"
    # "what is this doc about" -- "about"/"cover" spelled the way people type
    # them, including the missing "u" in "about".
    r"\bwhat(?:'s|s| is)(?:\s+this)?\b.*\b(?:abou?t|cover)\b|"
    r"\bwhat(?:'s|s| is)\s+this\b.*\b(?:paper|document|doc|file|report|book|guide|manual)\b|"
    r"\btell me about\b.*\b(?:paper|document|doc|file|report|book|guide|manual)\b|"
    r"\b(?:summarize|summary|overview)\b.*\b(?:paper|document|doc|file|report|book)\b|"
    r"\bwhat(?:'s|s| is)\b(?:\s+the)?\s+(?:main|primary|key)\s+(?:topic|subject|theme|concept|idea|focus)\b|"
    r"\bwhat\s+(?:topic|subject|theme|concept|idea)s?\b.*\b(?:cover|include|contain|discuss|address)\b|"
    r"\bhow\s+many\s+(?:topic|section|chapter|part|subject|concept|idea)s?\b|"
    r"\b(?:prepare|study|learn)\b.*\b(?:exam|test|quiz|assessment)\b|"
    r"\bwhat\s+do\s+i\s+need\s+to\s+(?:know|learn|study|prepare|understand)\b|"
    r"\bwhat\s+is\s+\w+.*\?\s*(?:what|how|why|explain|describe|define|tell)\b"
    r")",
    re.I,
)

_REWRITE_PROMPT = """Rewrite the user question into a standalone document search query.

Rules:
- Resolve pronouns (both, them, these) using conversation history and document list.
- Keep the user's intent; do not invent facts.
- Output ONE line only — the rewritten question. If already clear, repeat it unchanged.

Documents on this connection:
{documents}

Recent conversation:
{history}

User question: {query}

Rewritten question:"""


@dataclass
class QueryUnderstandingDecision:
    intent: Intent = "document"
    query_type: QueryType = "specific_fact"
    target_docs: list[str] = field(default_factory=list)
    needs_rewrite: bool = False
    confidence: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class QueryUnderstandingResult:
    intent: Intent = "document"
    display_query: str = ""
    retrieval_query: str = ""
    fallback_retrieval_query: str = ""
    greeting_reply: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


QUERY_UNDERSTANDING_DECISION_QUESTIONS: dict[str, dict[str, Any]] = {
    "intent": {
        "type": "choice",
        "instructions": (
            "Classify the user message intent. Use conversation history when present. "
            "Short follow-ups like 'what about it?' with history are document questions."
        ),
        "criteria": {
            "document": "Question about uploaded files, including vague follow-ups with history",
            "greeting": "Hi/thanks only with no document question",
            "platform": "App help, settings, or how to use the product",
            "unclear": "Gibberish like ??? only, with no usable history",
        },
    },
    "query_type": {
        "type": "choice",
        "instructions": (
            "Classify document query type using query, history, and document list. "
            "Cross-document compare = user wants differences between uploaded papers. "
            "In-paper comparison (ELMo vs GPT inside BERT paper) = specific_fact."
        ),
        "criteria": {
            "overview": "What is this paper/document about, summarize, or overview",
            "specific_fact": "Concrete detail or in-paper topic (MLM, BLEU, ELMo vs GPT comparison in text)",
            "compare_docs": "Explicitly compare the uploaded documents/papers to each other",
            "followup": "Vague continuation (what about it, tell me more) without cross-doc compare",
        },
    },
    "needs_rewrite": {
        "type": "boolean",
        "instructions": (
            "True when retrieval should expand/rewrite: overview, cross-doc compare, "
            "follow-up pronouns, or vague both/them phrasing. "
            "False for clear standalone keyword queries."
        ),
    },
}


def classify_intent(query: str) -> Intent:
    text = (query or "").strip()
    if not text:
        return "unclear"
    # A greeting *only* is a greeting. A greeting that asks something is a
    # document question -- "hello what is this doc" wants the document
    # summarised, not a menu of what it could ask about.
    if _GREETING_RE.match(text) and len(text.split()) <= 6:
        # Strip the greeting and look at what is left. If anything is left
        # that is a question or names the documents, this is not small talk.
        remainder = _GREETING_RE.sub("", text).strip(" ,.!?;:'\"-")
        if remainder:
            if _QUESTION_WORD_RE.search(remainder) or _DOC_REFERENCE_RE.search(remainder):
                return "document"
        return "greeting"
    if re.search(r"\b(how do i|where is|settings|help me use)\b", text, re.I):
        return "platform"
    return "document"


def greeting_response(query: str) -> str:
    q = (query or "").strip().lower()
    if q.startswith("thank"):
        return "You're welcome. Ask me anything about the documents on this connection."
    return (
        "Hello! I can answer questions about the documents on this connection. "
        "Try asking what a paper covers, how two documents differ, or for a specific detail."
    )


def looks_like_greeting_only(query: str) -> bool:
    """True when the message is small talk, with no question attached.

    Used by callers that have to decide between a one-line reply and running
    the whole retrieval pipeline. It is the *only* place that decision lives
    for the regex path, so `classify_intent` and this function cannot drift.
    """
    return classify_intent(query) == "greeting"


def _format_history(messages: list[dict[str, Any]], *, limit: int = 5) -> str:
    lines: list[str] = []
    for msg in messages[-limit:]:
        role = str(msg.get("role") or "user")
        content = str(msg.get("content") or "").strip()
        if content:
            lines.append(f"{role}: {content[:400]}")
    return "\n".join(lines) if lines else "(none)"


def _format_documents(documents: list[str]) -> str:
    names = [str(d).strip() for d in documents if str(d).strip()]
    return "\n".join(f"- {n}" for n in names) if names else "(none)"


def looks_like_overview_query(query: str) -> bool:
    return bool(_OVERVIEW_RE.search(query or ""))


# A reader who wants to UNDERSTAND the material, rather than look up one
# fact. The answer for these is a guide's, not an index's: the reader wants
# to come away understanding something, so the answer has to explain it.
#
# The trigger is the READER'S INTENT, not their reason for asking. An exam
# is one reason to want to understand a document; a new job, a design review
# and plain curiosity are others. The answer is the same shape in every
# case, so the detection covers all of them -- keying the behaviour on
# "exam" alone would make the assistant worse at everything else.
_STUDY_RE = re.compile(
    r"(?:"
    r"\b(?:i\s+have|there's|there\s+is|got|coming|upcoming|near)\b[^.?]{0,40}"
    r"\b(?:exam|test|quiz|assessment|midterm|final|interview)\b|"
    r"\b(?:prepare|preparing|revise|revising|review|reviewing|study|studying|"
    r"learn|learning|practice|practising|practicing|understand|understanding|"
    r"grasp|grasping|master|mastering)\b[^.?]{0,40}"
    r"\b(?:for|to|by|before|on|about|over)\b[^.?]{0,30}"
    r"\b(?:exam|test|quiz|assessment|midterm|final|interview|it|this|that|"
    r"the|these|those|my|our|material|content|document|paper|book|topic|"
    r"topics|concept|concepts|chapter|chapters|section|sections|"
    r"friday|monday|tuesday|wednesday|thursday|saturday|sunday|"
    r"tomorrow|week|month|term|semester)\b|"
    r"\bwhat\s+(?:should|do|does)\s+i\s+(?:know|need|learn|study|read|revise|"
    r"focus\s+on|understand|start\s+with|begin\s+with)\b|"
    r"\bwhat\s+do\s+i\s+need\s+to\s+(?:know|learn|study|read|revise|understand)\b|"
    r"\bhelp\s+me\s+(?:learn|study|prepare|revise|understand|get\s+started)\b|"
    r"\bteach\s+me\b|"
    r"\bexplain\s+(?:the\s+)?(?:whole\s+|entire\s+|main\s+|key\s+|basic\s+|"
    r"fundamental\s+|core\s+|general\s+|overall\s+)?"
    r"(?:topics?|concepts?|material|content|document|paper|book|idea|ideas|"
    r"theme|themes|structure|outline)\b|"
    r"\bwalk\s+me\s+through\b|"
    r"\bi\s+need\s+to\s+(?:learn|understand|study|grasp)\b|"
    r"\bi\s+(?:want|need)\s+to\s+understand\b|"
    r"\b(?:give|get)\s+me\s+(?:an?\s+)?(?:overview|understanding|summary|"
    r"grounding|primer|introduction|big\s+picture)\b|"
    r"\bwhat\s+can\s+you\s+tell\s+me\b|"
    r"\btell\s+me\s+(?:more|about\s+this|about\s+the\s+document|about\s+the\s+paper)\b|"
    r"\bwhat\s+does\s+(?:this|the)\s+(?:doc|document|paper|book|file|guide|manual)\b"
    r"[^.?]{0,20}\b(?:cover|contain|include|discuss|address|explain|mean)\b|"
    r"\b(?:i\s*'m|i\s+am|we\s*'re|we\s+are)\s+(?:new|onboarding|joining|starting)\b|"
    r"\bby\s+heart\b"
    r")",
    re.I,
)


def looks_like_study_request(query: str) -> bool:
    """True when the reader wants to UNDERSTAND the material.

    This is a different answer shape from a fact lookup. "What is a
    convolution" wants a definition; "what can you tell me about this" or
    "I have an exam, what should I learn" wants the material explained so
    it can be learned -- a list of section titles is not an answer to that.

    The reader's motivation (exam, job, curiosity) does not matter: they
    all want understanding, and the answer is the same shape for each.
    """
    return bool(_STUDY_RE.search(query or ""))


def expand_overview_query(query: str) -> str:
    """Bias retrieval toward abstract/introduction for 'what is this paper about'."""
    text = (query or "").strip()
    if not text or not looks_like_overview_query(text):
        return text
    return (
        f"{text} abstract introduction main contribution overview "
        "what does this paper propose"
    )


def expand_vague_query_heuristic(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Rule-based expansion for follow-ups like 'both' / 'difference'."""
    text = (query or "").strip()
    if not text or not _FOLLOWUP_RE.search(text):
        return text

    doc_names = [str(d).strip() for d in documents if str(d).strip()]
    history_text = " ".join(
        str(m.get("content") or "") for m in (session_messages or [])[-6:]
    ).lower()

    subjects: list[str] = []
    for name in doc_names:
        stem = name.rsplit(".", 1)[0].replace("_", " ")
        if stem and (stem.lower() in history_text or len(doc_names) <= 3):
            subjects.append(stem)

    if "bert" in history_text or any("bert" in n.lower() for n in doc_names):
        if "bert" not in " ".join(subjects).lower():
            subjects.append("BERT paper")
    if "attention" in history_text or "transformer" in history_text:
        if not any("attention" in s.lower() or "transformer" in s.lower() for s in subjects):
            subjects.append("Transformer paper")

    if looks_like_cross_doc_compare(text):
        if len(subjects) >= 2:
            return (
                f"Compare {' and '.join(subjects[:2])}: key differences in architecture, "
                "training objectives, and purpose."
            )
        if doc_names:
            return (
                f"Compare the documents {', '.join(doc_names[:3])}: "
                "key differences in architecture, training, and purpose."
            )

    if _FOLLOWUP_RE.search(text) and subjects:
        return f"Explain {' and '.join(subjects[:2])} based on the documents."

    return text


def rewrite_query_for_retrieval(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
    llm_fn: Optional[LlmFn] = None,
) -> tuple[str, dict[str, Any]]:
    """Return (retrieval_query, meta)."""
    text = (query or "").strip()
    overview = expand_overview_query(text)
    heuristic = expand_vague_query_heuristic(
        text,
        documents=documents,
        session_messages=session_messages,
    )
    working = text
    if overview != text:
        working = overview
    if heuristic != text:
        working = heuristic
    meta: dict[str, Any] = {
        "overview_rewrite": overview if overview != text else None,
        "heuristic_rewrite": heuristic if heuristic != text else None,
    }

    selector = llm_fn
    if selector is None:
        try:
            from document_intelligence.llm_evidence_select import default_select_llm_fn

            selector = default_select_llm_fn()
        except Exception:
            selector = None

    if selector is not None and (
        working != text or _FOLLOWUP_RE.search(text) or looks_like_overview_query(text)
    ):
        prompt = _REWRITE_PROMPT.format(
            documents=_format_documents(documents),
            history=_format_history(session_messages or []),
            query=text,
        )
        try:
            raw = selector(prompt).strip().splitlines()[0].strip()
            if raw:
                meta["llm_rewrite"] = raw
                return raw, meta
        except Exception as exc:  # noqa: BLE001
            meta["llm_rewrite_error"] = str(exc)[:200]

    if working != text:
        return working, meta
    return text, meta


def understand_query(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
    llm_fn: Optional[LlmFn] = None,
    evaluate_fn: Any = None,
    decision_mode_override: Optional[DecisionQueryUnderstandingMode] = None,
) -> QueryUnderstandingResult:
    intent = classify_intent(query)
    display = (query or "").strip()
    query_preview = _preview_text(display)
    if intent == "greeting":
        log_decision(
            "query_understanding",
            path="regex_greeting",
            driver="regex",
            intent=intent,
            query=query_preview,
        )
        return QueryUnderstandingResult(
            intent=intent,
            display_query=display,
            greeting_reply=greeting_response(display),
        )
    if intent != "document":
        log_decision(
            "query_understanding",
            path="regex_intent",
            driver="regex",
            intent=intent,
            query=query_preview,
        )
        return QueryUnderstandingResult(intent=intent, display_query=display)

    qu_mode = decision_mode_override or decision_query_understanding_mode()
    decision: Optional[QueryUnderstandingDecision] = None
    decision_diag: dict[str, Any] = {}
    called_decision = qu_mode != "off" and needs_decision_query_understanding(
        display,
        documents=documents,
    )
    if called_decision:
        decision, decision_diag = decision_query_understanding(
            display,
            documents=documents,
            session_messages=session_messages,
            evaluate_fn=evaluate_fn,
        )
    elif qu_mode == "off":
        log_decision(
            "query_understanding",
            path="legacy_rewrite",
            driver="legacy",
            configured_mode="off",
            query=query_preview,
            doc_count=len(documents),
        )
    else:
        log_decision(
            "query_understanding",
            path="legacy_rewrite",
            driver="legacy",
            configured_mode=qu_mode,
            skipped_decision=True,
            query=query_preview,
            doc_count=len(documents),
        )

    decision_meta = (
        _decision_meta_payload(
            decision,
            decision_diag,
            mode=qu_mode,
            legacy_intent=intent,
        )
        if called_decision
        else None
    )

    use_live_decision = decision is not None and qu_mode == "live"
    if called_decision and decision is None:
        log_decision(
            "query_understanding",
            path="legacy_rewrite",
            driver="legacy",
            configured_mode=qu_mode,
            fallback="decision_model_failed",
            query=query_preview,
            error=decision_diag.get("error") or decision_diag.get("reason"),
        )
    if use_live_decision:
        log_decision(
            "query_understanding",
            path="decision_live",
            driver="decision_model",
            configured_mode=qu_mode,
            query=query_preview,
            intent=decision.intent,
            query_type=decision.query_type,
            needs_rewrite=decision.needs_rewrite,
            target_docs=",".join(decision.target_docs or []),
            confidence=round(decision.confidence, 4),
            latency_ms=decision_diag.get("latency_ms"),
        )
        if decision.intent == "greeting":
            return QueryUnderstandingResult(
                intent="greeting",
                display_query=display,
                greeting_reply=greeting_response(display),
                meta={"query_understanding_decision": decision_meta},
            )
        if decision.intent != "document":
            return QueryUnderstandingResult(
                intent=decision.intent,
                display_query=display,
                meta={"query_understanding_decision": decision_meta},
            )
        retrieval, fallback, rewrite_meta = _legacy_retrieval_for_query_type(
            display,
            query_type=decision.query_type,
            documents=documents,
            session_messages=session_messages,
            llm_fn=llm_fn,
            needs_rewrite=decision.needs_rewrite,
        )
        meta = dict(rewrite_meta)
        meta["query_understanding_decision"] = decision_meta
        # Observational only until Phase 3 — must not filter retrieval jobs/chunks.
        if decision.target_docs:
            meta["target_docs"] = list(decision.target_docs)
        return QueryUnderstandingResult(
            intent="document",
            display_query=display,
            retrieval_query=retrieval,
            fallback_retrieval_query=fallback if fallback != retrieval else "",
            meta=meta,
        )

    if called_decision and decision is not None and qu_mode == "shadow":
        log_decision(
            "query_understanding",
            path="legacy_rewrite",
            driver="legacy",
            configured_mode="shadow",
            query=query_preview,
            shadow_intent=decision.intent,
            shadow_query_type=decision.query_type,
            shadow_needs_rewrite=decision.needs_rewrite,
            shadow_target_docs=",".join(decision.target_docs or []),
            latency_ms=decision_diag.get("latency_ms"),
        )

    retrieval, rewrite_meta = rewrite_query_for_retrieval(
        display,
        documents=documents,
        session_messages=session_messages,
        llm_fn=llm_fn,
    )
    fallback = expand_vague_query_heuristic(
        display,
        documents=documents,
        session_messages=session_messages,
    )
    overview = expand_overview_query(display)
    if overview != display and overview != retrieval:
        fallback = overview

    meta = dict(rewrite_meta)
    if decision_meta is not None:
        meta["query_understanding_decision"] = decision_meta

    return QueryUnderstandingResult(
        intent=intent,
        display_query=display,
        retrieval_query=retrieval,
        fallback_retrieval_query=fallback if fallback != retrieval else "",
        meta=meta,
    )


def looks_like_cross_doc_compare(query: str) -> bool:
    text = (query or "").strip()
    if not text or _IN_PAPER_COMPARISON_RE.search(text):
        return False
    return bool(_CROSS_DOC_COMPARE_RE.search(text))


def looks_like_vague_followup(query: str) -> bool:
    text = (query or "").strip()
    if not text:
        return False
    if looks_like_cross_doc_compare(text):
        return True
    if re.search(r"\b(explain both|both of them|what about it|tell me more)\b", text, re.I):
        return True
    if _PRONOUN_RE.search(text) and len(text.split()) <= 12:
        return True
    return bool(_FOLLOWUP_RE.search(text))


def looks_like_ambiguous_short_query(query: str) -> bool:
    """Short document queries with pronouns — borderline for decision model."""
    text = (query or "").strip()
    if not text:
        return False
    words = text.split()
    if len(words) > 12:
        return False
    return bool(_PRONOUN_RE.search(text))


def infer_legacy_query_type(query: str) -> QueryType:
    text = (query or "").strip()
    if looks_like_overview_query(text):
        return "overview"
    if looks_like_cross_doc_compare(text):
        return "compare_docs"
    if looks_like_vague_followup(text):
        return "followup"
    return "specific_fact"


def infer_legacy_needs_rewrite(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
) -> bool:
    text = (query or "").strip()
    if looks_like_overview_query(text):
        return True
    if looks_like_vague_followup(text):
        return True
    if looks_like_ambiguous_short_query(text):
        return True
    return False


def infer_legacy_target_docs(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
) -> list[str]:
    """Heuristic doc targeting for shadow gold comparison — not used for retrieval."""
    names = [str(d).strip() for d in documents if str(d).strip()]
    if len(names) <= 1:
        return names
    text = (query or "").lower()
    history_text = " ".join(
        str(m.get("content") or "") for m in (session_messages or [])[-8:]
    ).lower()
    combined = f"{text} {history_text}"

    if looks_like_cross_doc_compare(text):
        return names

    if re.search(r"\b(ELMo|GPT|MLM|NSP|SQuAD|SWAG|GLUE|WordPiece)\b", text, re.I):
        for name in names:
            if "bert" in name.lower():
                return [name]

    targets: list[str] = []
    for name in names:
        stem = name.rsplit(".", 1)[0].replace("_", " ").lower()
        if stem and stem in combined:
            targets.append(name)
            continue
        if "bert" in stem and re.search(r"\bbert\b", combined):
            targets.append(name)
        elif (
            ("attention" in stem or "transformer" in stem)
            and re.search(r"\b(attention|transformer)\b", combined)
        ):
            targets.append(name)

    return targets


def decision_query_understanding_mode() -> DecisionQueryUnderstandingMode:
    raw = os.environ.get(
        "DOC_INTEL_DECISION_QUERY_UNDERSTANDING",
        os.environ.get("DOC_INTEL_JEV_QUERY_UNDERSTANDING", "0"),
    ).strip().lower()
    if raw in ("1", "true", "on", "live"):
        return "live"
    if raw == "shadow":
        return "shadow"
    return "off"


def jev_query_understanding_mode() -> DecisionQueryUnderstandingMode:
    return decision_query_understanding_mode()


def needs_decision_query_understanding(
    query: str,
    *,
    documents: list[str],
) -> bool:
    """Borderline cases only — regex greeting fast path never reaches here."""
    if classify_intent(query) != "document":
        return False
    if looks_like_vague_followup(query):
        return True
    if len([d for d in documents if str(d).strip()]) > 1:
        return True
    if looks_like_ambiguous_short_query(query):
        return True
    return False


def _target_doc_question_criteria(documents: list[str]) -> dict[str, str]:
    names = [str(d).strip() for d in documents if str(d).strip()]
    criteria: dict[str, str] = {
        "none": "No specific document or unclear which document",
    }
    if len(names) >= 2:
        criteria["both"] = "Both or all uploaded documents, or a comparison"
    for name in names:
        stem = name.rsplit(".", 1)[0].replace("_", " ")
        criteria[name] = f"Question refers specifically to {stem}"
    return criteria


def _build_query_understanding_questions(documents: list[str]) -> dict[str, dict[str, Any]]:
    questions = dict(QUERY_UNDERSTANDING_DECISION_QUESTIONS)
    criteria = _target_doc_question_criteria(documents)
    if len(criteria) > 1:
        questions["target_docs"] = {
            "type": "choice",
            "instructions": (
                "Which document(s) does the question refer to? "
                "Use both when comparing or when the user means all uploaded files."
            ),
            "criteria": criteria,
        }
    return questions


def _parse_target_docs(choice: str, documents: list[str]) -> list[str]:
    text = (choice or "").strip().lower()
    names = [str(d).strip() for d in documents if str(d).strip()]
    if not text or text in ("none", "n/a", "unknown"):
        return []
    if text in ("both", "all", "all_docs"):
        return names
    for name in names:
        if text == name.lower() or text == name.rsplit(".", 1)[0].lower():
            return [name]
    return []


def _normalize_intent(value: str) -> Intent:
    text = (value or "").strip().lower()
    if text in ("document", "greeting", "platform", "unclear"):
        return text  # type: ignore[return-value]
    return "document"


def _refine_query_understanding_decision(
    decision: QueryUnderstandingDecision,
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
) -> QueryUnderstandingDecision:
    """Deterministic corrections for known borderline patterns."""
    text = (query or "").strip()
    names = [str(d).strip() for d in documents if str(d).strip()]

    if decision.intent == "unclear" and session_messages and classify_intent(text) == "document":
        decision.intent = "document"

    if looks_like_overview_query(text):
        decision.query_type = "overview"
        decision.needs_rewrite = True
        decision.target_docs = infer_legacy_target_docs(
            text,
            documents=documents,
            session_messages=session_messages,
        )
        return decision

    if _IN_PAPER_COMPARISON_RE.search(text) or (
        re.search(r"\bcomparison\b", text, re.I) and not looks_like_cross_doc_compare(text)
    ):
        decision.query_type = "specific_fact"
        decision.needs_rewrite = False
        decision.target_docs = infer_legacy_target_docs(
            text,
            documents=documents,
            session_messages=session_messages,
        )
        return decision

    if looks_like_cross_doc_compare(text):
        decision.query_type = "compare_docs"
        decision.needs_rewrite = True
        if len(names) > 1:
            decision.target_docs = names
        return decision

    if looks_like_vague_followup(text) and not looks_like_cross_doc_compare(text):
        decision.query_type = "followup"
        decision.needs_rewrite = True
        if not decision.target_docs:
            decision.target_docs = infer_legacy_target_docs(
                text,
                documents=documents,
                session_messages=session_messages,
            )
        return decision

    if decision.query_type == "specific_fact" and not looks_like_vague_followup(text):
        decision.needs_rewrite = False

    return decision


def _normalize_query_type(value: str) -> QueryType:
    text = (value or "").strip().lower()
    mapping = {
        "overview": "overview",
        "specific_fact": "specific_fact",
        "specific": "specific_fact",
        "fact": "specific_fact",
        "compare_docs": "compare_docs",
        "compare": "compare_docs",
        "comparison": "compare_docs",
        "followup": "followup",
        "follow_up": "followup",
    }
    return mapping.get(text, "specific_fact")


def decision_query_understanding(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
    evaluate_fn: Any = None,
) -> tuple[Optional[QueryUnderstandingDecision], dict[str, Any]]:
    """Return (decision, diagnostics). Decision is None on failure."""
    from document_intelligence.decision_model import DecisionModelError, decision_evaluate

    text = (query or "").strip()
    questions = _build_query_understanding_questions(documents)
    state = {
        "query": text,
        "documents": _format_documents(documents),
        "history": _format_history(session_messages or []),
    }
    t0 = time.perf_counter()
    try:
        results = decision_evaluate(state, questions, evaluate_fn=evaluate_fn)
    except DecisionModelError as exc:
        diag = {
            "mode": "decision_model",
            "reason": "decision_model_error",
            "error": str(exc)[:300],
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
        log_decision(
            "query_understanding_model_error",
            query=_preview_text(text),
            error=str(exc)[:300],
            latency_ms=diag["latency_ms"],
        )
        return None, diag

    intent_raw = str(results["intent"].value) if "intent" in results else "document"
    query_type_raw = (
        str(results["query_type"].value) if "query_type" in results else "specific_fact"
    )
    needs_rewrite_raw = results.get("needs_rewrite")
    needs_rewrite = False
    if needs_rewrite_raw is not None:
        val = needs_rewrite_raw.value
        needs_rewrite = bool(val) if isinstance(val, bool) else float(val) >= 0.5

    target_docs: list[str] = []
    if "target_docs" in results:
        target_docs = _parse_target_docs(str(results["target_docs"].value), documents)

    confidences = [
        r.confidence for r in results.values() if getattr(r, "confidence", 0) > 0
    ]
    confidence = sum(confidences) / len(confidences) if confidences else 0.0

    decision = QueryUnderstandingDecision(
        intent=_normalize_intent(intent_raw),
        query_type=_normalize_query_type(query_type_raw),
        target_docs=target_docs,
        needs_rewrite=needs_rewrite,
        confidence=confidence,
        raw={k: {"value": r.value, "confidence": r.confidence} for k, r in results.items()},
    )
    decision = _refine_query_understanding_decision(
        decision,
        text,
        documents=documents,
        session_messages=session_messages,
    )
    diag: dict[str, Any] = {
        "mode": "decision_model",
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        "intent": decision.intent,
        "query_type": decision.query_type,
        "target_docs": decision.target_docs,
        "needs_rewrite": decision.needs_rewrite,
        "confidence": decision.confidence,
    }
    log_decision(
        "query_understanding_model_ok",
        query=_preview_text(text),
        intent=decision.intent,
        query_type=decision.query_type,
        needs_rewrite=decision.needs_rewrite,
        target_docs=",".join(decision.target_docs or []),
        confidence=round(decision.confidence, 4),
        latency_ms=diag["latency_ms"],
    )
    return decision, diag


def jev_query_understanding(
    query: str,
    *,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
    evaluate_fn: Any = None,
) -> tuple[Optional[QueryUnderstandingDecision], dict[str, Any]]:
    return decision_query_understanding(
        query,
        documents=documents,
        session_messages=session_messages,
        evaluate_fn=evaluate_fn,
    )


def _legacy_retrieval_for_query_type(
    query: str,
    *,
    query_type: QueryType,
    documents: list[str],
    session_messages: Optional[list[dict[str, Any]]] = None,
    llm_fn: Optional[LlmFn] = None,
    needs_rewrite: bool = True,
) -> tuple[str, str, dict[str, Any]]:
    """Return (retrieval_query, fallback_retrieval_query, meta)."""
    text = (query or "").strip()
    meta: dict[str, Any] = {"query_type": query_type}

    if query_type == "overview":
        overview = expand_overview_query(text)
        meta["overview_rewrite"] = overview if overview != text else None
        retrieval = overview
        fallback = overview if overview != text else ""
        if needs_rewrite and llm_fn is not None and overview == text:
            retrieval, rewrite_meta = rewrite_query_for_retrieval(
                text,
                documents=documents,
                session_messages=session_messages,
                llm_fn=llm_fn,
            )
            meta.update(rewrite_meta)
        return retrieval, fallback, meta

    if query_type in ("compare_docs", "followup"):
        heuristic = expand_vague_query_heuristic(
            text,
            documents=documents,
            session_messages=session_messages,
        )
        meta["heuristic_rewrite"] = heuristic if heuristic != text else None
        if needs_rewrite:
            retrieval, rewrite_meta = rewrite_query_for_retrieval(
                text,
                documents=documents,
                session_messages=session_messages,
                llm_fn=llm_fn,
            )
            meta.update(rewrite_meta)
            if retrieval == text and heuristic != text:
                retrieval = heuristic
        else:
            retrieval = heuristic if heuristic != text else text
        fallback = heuristic if heuristic != retrieval else ""
        return retrieval, fallback, meta

    retrieval, rewrite_meta = rewrite_query_for_retrieval(
        text,
        documents=documents,
        session_messages=session_messages,
        llm_fn=llm_fn if needs_rewrite else None,
    )
    meta.update(rewrite_meta)
    fallback = expand_vague_query_heuristic(
        text,
        documents=documents,
        session_messages=session_messages,
    )
    overview = expand_overview_query(text)
    if overview != text and overview != retrieval:
        fallback = overview
    return (
        retrieval,
        fallback if fallback != retrieval else "",
        meta,
    )


def _decision_meta_payload(
    decision: Optional[QueryUnderstandingDecision],
    diag: dict[str, Any],
    *,
    mode: DecisionQueryUnderstandingMode,
    legacy_intent: Intent,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "mode": mode,
        "legacy_intent": legacy_intent,
        **{k: v for k, v in diag.items() if k != "mode"},
    }
    if decision is not None:
        payload["decision"] = {
            "intent": decision.intent,
            "query_type": decision.query_type,
            "target_docs": decision.target_docs,
            "needs_rewrite": decision.needs_rewrite,
            "confidence": decision.confidence,
        }
    return payload
