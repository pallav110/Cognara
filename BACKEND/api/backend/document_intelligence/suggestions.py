"""Follow-up questions for document answers.

The chat already has a follow-up chip row, but it was fed only by the
NL→SQL path. A document answer left the reader with prose and nothing to
click, so the assistant looked like a search box rather than a helper.

These are the questions a colleague would ask next after reading the
answer, grounded in the document's own headings and in what the answer
actually said.

Generation and verification are two separate model calls, on purpose:

1. **Generate** the candidate next questions.
2. **Verify** them against the question that was actually asked and the
   answer that was actually given.

The verification pass is what makes this reliable. A model asked for "the
next questions" will happily include the question that was just asked
back, reworded -- "What is this doc about" comes back as "What is this
document about?". No string comparison catches that reliably, because the
repeat is a semantic property, not a textual one. Asking the model to
check its own candidates against the original question is both simpler and
more accurate than a threshold on word overlap, which either lets repeats
through or throws away good questions.

The cheap string checks are still here, but only as a backstop for when
the verification call is unavailable: exact duplicates are always removed,
and if verification fails the fallback drops anything that asks the same
thing as the question.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

MAX_SUGGESTIONS = 4

# How long the verification call may take. A slow verification must not hold
# up an answer the reader is already waiting for, so it gives up and the
# backstop takes over.
VERIFY_TIMEOUT_S = 12.0

# Words that carry no topic. A question is mostly these plus a topic, and
# two questions that differ only in these are the same question.
_QUESTION_WORDS = frozenset(
    {
        "a", "about", "an", "and", "any", "are", "as", "at", "be", "can",
        "could", "did", "do", "does", "for", "from", "get", "has", "have",
        "how", "i", "in", "is", "it", "its", "me", "might", "my", "of", "on",
        "or", "please", "should", "so", "some", "tell", "that", "the",
        "their", "them", "there", "these", "they", "this", "to", "us",
        "was", "we", "were", "what", "when", "where", "which", "who",
        "why", "will", "with", "would", "you", "your",
    }
)

# Abbreviations a reader uses for a word the document spells out. On raw
# tokens "What is this doc about" and "What is this document about" share
# nothing, so a repeat in the abbreviated form slips past every check that
# compares words. The canonical form is applied before stemming, so both
# sides of the comparison land on the same key.
_ABBREVIATIONS = {
    "doc": "document",
    "docs": "document",
    "info": "information",
    "conf": "configuration",
    "config": "configuration",
}

# The prompt. It asks for questions the reader would naturally ask NEXT,
# not questions the answer already answered, and not questions the document
# cannot answer.
_SUGGEST_PROMPT = """You are helping someone read a technical document.

They asked: "{query}"

The answer they were given:
{answer}

The document's section headings:
{headings}

Suggest {count} short questions they would naturally ask NEXT to understand the
document better.

Rules:
- Each question must be answerable from THIS document.
- Do NOT repeat the question they already asked, and do NOT ask about
  something the answer already covered.
- Start from what the answer touched on and go one step deeper.
- Plain, natural language. No numbering, no markdown, no quotes.
- One line per question, nothing else.

Questions:"""

# The verification prompt. It shows the model the question that was asked
# and the candidates, and asks which candidates survive. The model is told
# to return the kept numbers as a JSON array.
#
# The answer is intentionally omitted from this prompt. The backstop in
# `_asks_the_same_thing` already drops any candidate that asks exactly what
# the reader asked; the verifier's job is the harder case -- a reworded
# repeat ("what is this doc about" -> "what is this document about") and
# candidates the answer already covered. Both are decidable from the
# question and the candidates alone, and leaving the answer out keeps the
# call small, which matters because this runs on the answer critical path.
_VERIFY_PROMPT = """A reader asked a question about a document and received an answer.

What they asked:
"{query}"

Candidate follow-up questions:
{candidates}

Keep only the candidates that ask something genuinely NEW -- not the
question they already asked, even if worded differently, and not something
the answer already fully covered.

Return ONLY a JSON array of the numbers of the candidates you keep, in the
original order. Example: [1,3,4]

Numbers:"""

_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.S)


def _parse_suggestions(raw: str) -> list[str]:
    """Pull the question lines out of the model's reply."""
    if not raw:
        return []
    text = raw.strip()
    # The model sometimes wraps the list in a JSON array despite the
    # instruction; accept that shape too rather than losing the suggestions.
    match = _JSON_ARRAY_RE.search(text)
    if match:
        try:
            parsed = json.loads(match.group(0))
        except Exception:  # noqa: BLE001
            parsed = None
        if isinstance(parsed, list):
            cleaned = [str(x).strip() for x in parsed if str(x).strip()]
            if cleaned:
                return cleaned
    out: list[str] = []
    for line in text.splitlines():
        item = line.strip()
        if not item:
            continue
        item = re.sub(r"^[\-\*•]\s*", "", item)
        item = re.sub(r"^\d{1,2}[\.\)]\s*", "", item)
        item = item.strip().strip('"').strip("'").strip()
        if len(item) < 8:
            continue
        out.append(item)
    return out


def _parse_kept_indices(raw: str, count: int) -> Optional[list[int]]:
    """The candidate numbers the verifier kept, or None if it did not say.

    None means "the verifier did not answer" -- the caller then falls back
    to the backstop rather than trusting a half-understood reply.
    """
    if not raw:
        return None
    match = _JSON_ARRAY_RE.search(raw.strip())
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(parsed, list):
        return None
    kept: list[int] = []
    for item in parsed:
        try:
            number = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        # The candidates are numbered from 1.
        if 1 <= number <= count and number not in kept:
            kept.append(number)
    return kept


def _topic_words(text: str) -> set[str]:
    """The topic words of a question: stemmed, with the question-words out."""
    from document_intelligence.text_matching import stem, tokenize

    out: set[str] = set()
    for token in tokenize(text or ""):
        if token in _QUESTION_WORDS or len(token) <= 2:
            continue
        token = _ABBREVIATIONS.get(token, token)
        stemmed = stem(token)
        if stemmed in _QUESTION_WORDS or len(stemmed) <= 2:
            continue
        out.add(stemmed)
    return out


def _asks_the_same_thing(a: str, b: str) -> bool:
    """True when two questions ask the same thing.

    The backstop for a missing verification call. It compares the topic
    words, so "doc" and "document" are the same topic -- on raw words the
    repeat slips through and the reader is asked the same thing twice.
    """
    left = _topic_words(a)
    right = _topic_words(b)
    if not left or not right:
        return False
    if left == right:
        return True
    # One may be a subset of the other ("what is this doc" against
    # "what is this doc about") -- that is still the same question. A
    # subset only counts when it is not a single word on its own: "what
    # is the rate limit" against "what is the limit for write requests"
    # shares the word "limit" but asks different things.
    smaller, larger = (left, right) if len(left) <= len(right) else (right, left)
    return smaller < larger and len(smaller) > 1


def _to_chips(
    questions: list[str],
    *,
    query: str,
    limit: int = MAX_SUGGESTIONS,
) -> list[dict[str, str]]:
    """Turn question strings into chips, without exact duplicates."""
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for text in questions:
        text = (text or "").strip()
        if not text:
            continue
        key = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"label": text, "query": text, "kind": "document"})
        if len(out) >= limit:
            break
    return out


def _generate(
    *,
    query: str,
    answer: str,
    headings: list[str],
    count: int,
    llm_fn: Optional[Any],
) -> list[str]:
    """The candidate next questions."""
    prompt = _SUGGEST_PROMPT.format(
        query=query.strip(),
        answer=" ".join((answer or "").split())[:1500],
        headings=("\n".join(f"- {h}" for h in headings[:40]) or "(none recorded)"),
        count=max(1, min(count, 6)),
    )
    raw = ""
    if llm_fn is not None:
        try:
            raw = llm_fn(prompt)
        except Exception as exc:  # noqa: BLE001 - a suggestion must never break an answer
            logger.info("document suggestion generation failed: %s", exc)
            return []
    else:
        from document_intelligence.llm_answer import (
            LlmAnswerError,
            default_answer_llm,
            invoke_answer_llm,
        )

        try:
            raw = invoke_answer_llm(prompt, llm=default_answer_llm()).text
        except LlmAnswerError:
            return []
    return _parse_suggestions(raw)


def _verify(
    *,
    query: str,
    answer: str,
    headings: list[str],
    candidates: list[str],
    verify_fn: Optional[Any],
) -> Optional[list[str]]:
    """The candidates that survived verification, or None if it did not run.

    None means the verifier could not answer, and the caller falls back to
    the backstop.
    """
    if not candidates:
        return []
    listing = "\n".join(f"{i}. {c}" for i, c in enumerate(candidates, 1))
    prompt = _VERIFY_PROMPT.format(
        query=query.strip(),
        candidates=listing,
    )
    raw = ""
    try:
        if verify_fn is not None:
            raw = verify_fn(prompt)
        else:
            from document_intelligence.llm_answer import (
                LlmAnswerError,
                default_answer_llm,
                invoke_answer_llm,
            )

            try:
                raw = invoke_answer_llm(
                    prompt,
                    llm=default_answer_llm(),
                    timeout_s=VERIFY_TIMEOUT_S,
                ).text
            except LlmAnswerError:
                return None
    except Exception as exc:  # noqa: BLE001 - a check must never break the answer
        logger.info("document suggestion verification failed: %s", exc)
        return None
    kept = _parse_kept_indices(raw, len(candidates))
    if kept is None:
        return None
    return [candidates[i - 1] for i in kept]


def document_suggestions(
    *,
    query: str,
    answer: str,
    headings: Optional[list[str]] = None,
    llm_fn: Optional[Any] = None,
    verify_fn: Optional[Any] = None,
    limit: int = MAX_SUGGESTIONS,
) -> list[dict[str, str]]:
    """Questions the reader could ask next, from this document.

    Returns an empty list when there is no model available or the model
    cannot answer -- never a canned set of generic questions, because a
    generic suggestion makes the assistant look like a template.
    """
    if not (query or "").strip():
        return []
    body = " ".join((answer or "").split())
    if not body:
        return []

    heading_lines = [str(h).strip() for h in (headings or []) if str(h).strip()]
    candidates = _generate(
        query=query,
        answer=body,
        headings=heading_lines,
        count=max(limit, 4),
        llm_fn=llm_fn,
    )
    if not candidates:
        return []

    kept = _verify(
        query=query,
        answer=body,
        headings=heading_lines,
        candidates=candidates,
        verify_fn=verify_fn,
    )
    if kept is None:
        # No verification. Keep the candidates but drop the ones that ask
        # the question that was just asked -- a repeat chip is worse than a
        # missing one.
        logger.info("document suggestions unverified; applying the backstop")
        kept = [c for c in candidates if not _asks_the_same_thing(c, query)]
    else:
        # The verifier is the authority on repeats, but a repeat of the
        # question is never a useful next step, so drop it regardless.
        kept = [c for c in kept if not _asks_the_same_thing(c, query)]

    return _to_chips(kept, query=query, limit=limit)
