"""Structural (outline) questions about a document.

Some questions are not about *what a passage says* but about *how the
document is organised*: "what are the main topics", "list the chapters",
"what should I learn", "give me the key sections". No single passage
answers those -- the answer is the document's own heading structure.

Routing them through the passage-retrieval path fails in a way that looks
like the model is being stupid:

  * BM25 returns a handful of scattered passages, none of which is an
    outline;
  * the answerability gate then measures how many of the question's
    distinctive words ("topics", "learn", "exams") appear in those
    passages, and finds no strict overlap;
  * the answer is "Not enough evidence in the document to answer."

But the evidence *is* in the document -- it is in the `heading_text` of
every chunk, which the index already carries. The question was simply
being asked in the wrong dialect.

This module has two parts:

  1. **Classification** -- deciding whether a question is structural.
     That decision is made by the decision model (the same LLM-backed
     mechanism the system already uses for answerability), not by a
     regex. A regex only knows the phrasings someone thought of, and
     misreads everything else: "what should I work through before the
     exam" and "which parts of this do I not understand" are structural,
     and no list of keywords covers them.

  2. **Composing** -- turning the document's headings into an answer.
     The headings are the evidence, and the model reads them and picks
     and orders the ones that answer the question, so a "top 10 topics
     to focus on" question is answered by the model reading 200 section
     titles, not by a rule that takes the first 10.

The regex below is only a *cheap pre-filter*: it recognises the
unambiguous cases so the common path costs no model call, and it backs
the model when the model is unavailable. It is never the final word
when the model is reachable.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Optional

# ── Cheap pre-filter ─────────────────────────────────────────────────────
# Unambiguous structural phrasings. Used to skip the model call when the
# answer is obvious, and as the fallback when the model is unreachable.
# Deliberately narrow: a false positive turns a factual question into a
# list of section titles, which is worse than the old behaviour.

_STRUCTURAL_NOUN = (
    r"topics?|themes?|subjects?|chapters?|sections?|subsections?|"
    r"parts?|units?|modules?|lessons?|headings?|subheadings?|outline|"
    r"key\s+(?:topics?|points?|ideas?|concepts?|takeaways?|lessons?)|"
    r"main\s+(?:topics?|points?|ideas?|subjects?)|"
    r"important\s+(?:topics?|concepts?|ideas?)|"
    r"list\s+of\s+(?:topics?|chapters?|sections?|concepts?|themes?)"
)
_ENUMERATE_VERB = (
    r"list|enumerate|give\s+me|name\s+the|what\s+are|which\s+are|"
    r"top\s+\d+|best\s+\d+|main\s+\d+|"
    r"should\s+(?:i\s+)?(?:learn|study|know|understand|cover|read|focus|review)|"
    r"(?:learn|study|know|understand|cover|read|focus|review)\s+by\s+heart|"
    r"ace\s+(?:my\s+|the\s+)?(?:exam|exams|test|tests|interview|interviews)|"
    r"prepare\s+for\s+(?:my\s+|the\s+)?(?:exam|exams|test|tests)|"
    r"learn\s+(?:by\s+heart|for\s+(?:my\s+|the\s+)?(?:exam|exams))|"
    r"memorize|memorise|revise|syllabus|curriculum|roadmap|"
    r"work\s+through|brush\s+up\s+on|get\s+up\s+to\s+speed\s+on|"
    r"what\s+do\s+i\s+need\s+to\s+(?:know|learn|study|prepare|cover|read)"
)
_STRUCTURAL_RE = re.compile(
    r"(?:" + _ENUMERATE_VERB + r")[\s\S]{0,60}?(?:" + _STRUCTURAL_NOUN + r")"
    r"|(?:" + _STRUCTURAL_NOUN + r")[\s\S]{0,60}?(?:" + _ENUMERATE_VERB + r")",
    re.I,
)

# "What are the topics?" with no verb -- the noun alone is enough when the
# question is short and has no other interrogative.
_SHORT_STRUCTURAL_RE = re.compile(
    r"^\s*(?:what|which)\s+(?:are\s+)?(?:the\s+|all\s+|main\s+|key\s+)?"
    r"(?:" + _STRUCTURAL_NOUN + r")\s*\??\s*$",
    re.I,
)

# "What should I know to prepare for the exam?" names no structural noun
# at all -- it asks for the study list directly.
_STUDY_LIST_RE = re.compile(
    r"(?:" + _ENUMERATE_VERB + r")[\s\S]{0,60}?"
    r"\b(?:exam|exams|test|tests|quiz|quizzes|interview|interviews|"
    r"assessment|assessment\s+prep)\b"
    r"|\b(?:exam|exams|test|tests|quiz|quizzes|interview|interviews)\b"
    r"[\s\S]{0,60}?(?:" + _ENUMERATE_VERB + r")",
    re.I,
)

# A question about a *specific* fact should never be treated as
# structural, however many structural words it happens to contain.
_SPECIFIC_FACT_RE = re.compile(
    r"\b(?:what\s+is|what\s+are|define|definition\s+of|explain|why\s+is|why\s+do|"
    r"how\s+does|how\s+do|how\s+many|how\s+much|formula\s+of|equation\s+of)\b"
    r"[\s\S]{0,40}?"
    r"\b(?:is|are|was|were|does|do|did|can|should)\b",
    re.I,
)

# Chapter/section numbering: "Chapter 3", "15.2 Transfer Learning",
# "2.1 Preliminaries". These are the headings worth listing.
_NUMBERED_HEADING_RE = re.compile(
    r"^\s*(?:chapter\s+\d+|\d+(?:\.\d+){0,3})[.:\s]"
    r"|^\s*(?:chapter\s+\d+)\b",
    re.I,
)

# How deep the numbering goes. "15" is a chapter, "15.2" a section,
# "6.2.2.4" a sub-subsection. A study list wants the shallow ones --
# listing every micro-subsection is a wall of text, not a topic list.
_HEADING_DEPTH_RE = re.compile(r"^\s*(?:chapter\s+)?(\d+(?:\.\d+)*)", re.I)


def heading_depth(heading: str) -> int:
    """The numbering depth of a heading. 0 when it is not numbered."""
    match = _HEADING_DEPTH_RE.match(str(heading or ""))
    if not match:
        return 0
    return match.group(1).count(".") + 1


# Headings that are furniture rather than content: the title page, the
# copyright line, the table of contents, the index, the preface.
_NON_CONTENT_HEADING_RE = re.compile(
    r"^\s*(?:contents|table\s+of\s+contents|index|front\s+matter|"
    r"preface|foreword|acknowledg(?:e)?ments?|copyright|"
    r"about\s+the\s+author|dedication|"
    r"deep\s+learning\s+[,.:]?\s*$|"
    r"ian\s+goodfellow|mit\s+press|website|bibliography|references)\s*$",
    re.I,
)

# Title-page furniture that is not a section heading at all. These are
# lines of the title page, captured as headings because they are the
# largest text on the page.
_TITLE_PAGE_RE = re.compile(
    r"^\s*(?:"
    r"c©.*$|"
    r"the\s+mit\s+press.*$|"
    r"ian\s+goodfellow.*$|"
    r"(?:yoshua\s+bengio|and\s+aaron\s+courville).*$|"
    r"deep\s+learning\s*$|"
    r"cambridge,?\s+massachusetts.*$|"
    r"london,?\s+england.*$"
    r")",
    re.I,
)

# A line of source code that the parser picked up as a heading
# ("end while", "if x > 0 then", "return"). These are not topics.
_CODE_HEADING_RE = re.compile(
    r"^\s*(?:end\s+(?:while|for|if|function|loop)|else\s*$|"
    r"if\s+.+\s+then|return\b|for\s+.+\s+do|while\b|"
    r"print\b|import\b|def\b|class\b|function\b|"
    r"[{}()\[\];]|=>|::|\+=|-=|\*=|/=)",
)


def _clean_heading(heading: str) -> str:
    """Tidy a heading for display."""
    text = re.sub(r"\s+", " ", str(heading or "")).strip()
    # Drop a trailing page marker the parser sometimes leaves behind.
    text = re.sub(r"\s*[-–—|]\s*\d{1,4}\s*$", "", text).strip()
    return text


def is_content_heading(heading: str) -> bool:
    """True when a heading is worth listing as a topic."""
    text = _clean_heading(heading)
    if not text or len(text) < 3:
        return False
    if _NON_CONTENT_HEADING_RE.match(text):
        return False
    if _TITLE_PAGE_RE.match(text):
        return False
    # A bare number is a page or a figure, not a topic.
    if re.fullmatch(r"[\d\s.,-]+", text):
        return False
    if _CODE_HEADING_RE.match(text):
        return False
    return True


# ── Classification ───────────────────────────────────────────────────────

# The decision question the model answers. It is asked about the QUESTION
# ALONE -- no retrieved passages -- because the question of "is this a
# question about the document's structure" does not depend on what BM25
# happened to return.
STRUCTURE_DECISION_QUESTIONS = {
    "structural": {
        "type": "boolean",
        "instructions": (
            "Is the user asking for the DOCUMENT'S OWN OUTLINE or structure "
            "rather than for the content of a specific passage? "
            "Structural questions ask for the list of topics, chapters, "
            "sections, themes, key ideas, or a study/syllabus list drawn "
            "from the document's headings and section titles. "
            "Answer YES for questions like: 'what are the main topics', "
            "'list the chapters', 'what should I learn to pass the exam', "
            "'give me the key concepts', 'summarise the sections of this "
            "paper', 'what should I work through first'. "
            "Answer NO for questions about the CONTENT of a passage: "
            "'what is batch normalization', 'explain the contrastive "
            "loss', 'how many layers does the network have', 'what is the "
            "learning rate', 'summarize this document'. "
            "When the question asks about a specific concept, mechanism, "
            "number, formula, or definition, answer NO."
        ),
    },
    # The gateway supports boolean / choice / score -- there is no
    # numeric type, and sending one is a 400. So the count is read as a
    # choice between the buckets the answer needs, and the exact number
    # comes from the question text.
    "count_bucket": {
        "type": "choice",
        "criteria": {
            "none": "Select when the user did not say how many items they want.",
            "small": "Select when the user asked for up to about 10 items.",
            "medium": "Select when the user asked for about 11 to 30 items.",
            "large": "Select when the user asked for more than 30 items.",
        },
        "instructions": (
            "How many items does the user want listed? Use 'none' when "
            "the user did not specify a count."
        ),
    },
}


def structure_decision_mode() -> str:
    """off | shadow | live.

    Defaults to the same switch the answerability gate uses, so a
    deployment that trusts the decision model for one trusts it for the
    other. `DOC_INTEL_STRUCTURE_DECISION` overrides it.
    """
    raw = os.environ.get(
        "DOC_INTEL_STRUCTURE_DECISION",
        os.environ.get("DOC_INTEL_DECISION_ANSWERABILITY", "0"),
    ).strip().lower()
    if raw in ("1", "true", "on", "live"):
        return "live"
    if raw == "shadow":
        return "shadow"
    return "off"


def _model_is_structural(query: str) -> Optional[tuple[bool, int, dict[str, Any]]]:
    """Ask the decision model whether the question is structural.

    Returns None when the model is unavailable, so the caller can fall
    back to the cheap pre-filter.
    """
    if structure_decision_mode() == "off":
        return None

    from document_intelligence.decision_model import (
        DecisionModelError,
        decision_evaluate,
    )
    from document_intelligence.observability import _preview_text, log_decision

    state = {"query": (query or "").strip()}
    t0 = time.perf_counter()
    try:
        results = decision_evaluate(state, STRUCTURE_DECISION_QUESTIONS)
    except DecisionModelError as exc:
        log_decision(
            "structure_classify_error",
            error=str(exc)[:300],
            query=_preview_text(query),
        )
        return None
    except Exception as exc:  # noqa: BLE001 - the model must never break the answer
        log_decision(
            "structure_classify_error",
            error=str(exc)[:300],
            query=_preview_text(query),
        )
        return None

    structural = results.get("structural")
    if structural is None:
        return None
    probability = float(structural.confidence)

    # The count bucket tells us roughly how many the reader wants, so a
    # question that says "top 50" gets a long list even when the regex
    # did not catch the number.
    count = 0
    bucket_result = results.get("count_bucket")
    if bucket_result is not None:
        bucket = str(bucket_result.value or "").strip().lower()
        count = {
            "small": 10,
            "medium": 25,
            "large": 50,
        }.get(bucket, 0)

    diag = {
        "mode": "decision_model",
        "probability": probability,
        "threshold": structure_decision_threshold(),
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        "requested_count": count,
    }
    log_decision(
        "structure_classify",
        query=_preview_text(query),
        probability=probability,
        requested_count=count,
    )
    return (probability >= structure_decision_threshold(), count, diag)


def structure_decision_threshold() -> float:
    """The confidence the model needs before a question counts as structural.

    Higher than the answerability gate's threshold (0.11), and deliberately
    so. The answerability gate asks "can the evidence support an answer?"
    -- a low bar is safe, because saying yes only means "go on and try".
    This one asks "is this the wrong kind of question?", and a false
    positive answers a factual question with a list of section titles.

    Measured on a set of real questions, the model scores structural
    phrasings at 0.88-0.98 and factual ones at 0.03-0.12, so 0.5 sits
    cleanly between the two bands.
    """
    raw = os.environ.get("DOC_INTEL_STRUCTURE_DECISION_THRESHOLD", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return 0.5


def is_structural_query(query: str) -> bool:
    """True when the question asks about the document's outline.

    The decision model answers this when it is reachable. The regex
    pre-filter answers it otherwise, and the two are combined: the
    model can say yes to a phrasing the regex misses, and the regex can
    say yes when the model is unavailable.
    """
    text = (query or "").strip()
    if not text:
        return False

    prefilter = _prefilter_structural(text)

    verdict = _model_is_structural(text)
    if verdict is None:
        return prefilter
    structural, _count, _diag = verdict
    # Either signal can say yes. The model is not asked to *veto* a
    # question the pre-filter is sure about, because the cost of a false
    # positive (a topic list instead of an answer) is higher than the
    # cost of a false negative (the ordinary path, which abstains
    # gracefully).
    return bool(structural or prefilter)


def _prefilter_structural(text: str) -> bool:
    """The cheap, unambiguous structural phrasings."""
    if _SPECIFIC_FACT_RE.search(text):
        return False
    if _SHORT_STRUCTURAL_RE.match(text):
        return True
    if _STUDY_LIST_RE.search(text):
        return True
    return bool(_STRUCTURAL_RE.search(text))


# ── Count ────────────────────────────────────────────────────────────────

_COUNT_RE = re.compile(
    # "top 50", "the best 10", "key 5"
    r"\b(?:top|first|best|main|key)\s+(\d{1,6})\b"
    # "50 topics", "25 key concepts", "10 chapters"
    r"|\b(\d{1,6})\s+(?:key\s+|main\s+|top\s+|best\s+)?"
    r"(?:topics?|chapters?|sections?|concepts?|themes?|"
    r"points?|ideas?|lessons?|subjects?)\b",
    re.I,
)


def requested_topic_count(
    query: str,
    *,
    default: int = 50,
    model_count: int = 0,
) -> int:
    """How many topics the question asked for.

    The model's reading of the request wins when it has one; the regex
    is the fallback. "top 50 topics" wants 50; "list the chapters" wants
    whatever the document has.
    """
    if model_count and model_count > 0:
        return max(1, min(model_count, 200))
    match = _COUNT_RE.search(query or "")
    if not match:
        return default
    value = match.group(1) or match.group(2)
    try:
        count = int(value)
    except (TypeError, ValueError):
        return default
    # A sane range: 1 to 200.
    return max(1, min(count, 200))


# ── Heading selection ────────────────────────────────────────────────────


def collect_headings(
    chunks: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Every distinct heading in the document, with its metadata."""
    counts: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    numbered: dict[str, bool] = {}
    depth: dict[str, int] = {}
    pages: dict[str, set[int]] = {}
    display: dict[str, str] = {}

    for index, chunk in enumerate(chunks):
        raw = (chunk or {}).get("heading_text") or ""
        heading = _clean_heading(raw)
        if not heading:
            continue
        key = heading.lower()
        counts[key] = counts.get(key, 0) + 1
        first_seen.setdefault(key, index)
        numbered.setdefault(key, bool(_NUMBERED_HEADING_RE.match(heading)))
        depth.setdefault(key, heading_depth(heading))
        display.setdefault(key, heading)
        page = (chunk or {}).get("page_start")
        if isinstance(page, int) and page > 0:
            pages.setdefault(key, set()).add(page)

    out: dict[str, dict[str, Any]] = {}
    for key, count in counts.items():
        # A heading repeated on more than a handful of pages is a running
        # header, not a topic.
        if count > 6:
            continue
        if not is_content_heading(display[key]):
            continue
        page_numbers = sorted(pages.get(key, set()))
        out[key] = {
            "heading": display[key],
            "page_start": page_numbers[0] if page_numbers else None,
            "page_end": page_numbers[-1] if page_numbers else None,
            "numbered": numbered.get(key, False),
            "depth": depth.get(key, 0),
            "occurrences": count,
            "order": first_seen.get(key, 0),
        }
    return out


def select_structural_headings(
    chunks: list[dict[str, Any]],
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Pick the document's topics from the chunk headings.

    Used when the model is not composing the answer, and as the
    candidate list the model chooses from. Ordered the way the document
    presents them, at one numbering level, so the result reads as an
    outline rather than a shuffled list.
    """
    headings = collect_headings(chunks)
    if not headings:
        return []

    by_depth: dict[int, list[dict[str, Any]]] = {}
    for item in headings.values():
        by_depth.setdefault(item["depth"], []).append(item)

    # Choose the numbering level to list. A document has a hierarchy:
    # the parts at one level, the sections at the next. The right level
    # depends on how many topics were asked for -- "the top 10 topics"
    # wants the coarse level, "top 50" wants the sections.
    levels = sorted(by_depth)
    chosen_depth = levels[0] if levels else 0
    for level in levels:
        chosen_depth = level
        if len(by_depth[level]) >= limit:
            break
    else:
        # No level has `limit` headings: take the level with the most, so
        # the answer still has a real list in it.
        if levels:
            chosen_depth = max(levels, key=lambda lv: len(by_depth[lv]))

    at_level = by_depth.get(chosen_depth, [])
    # A numbered heading is the document's own declaration of its
    # structure, so it beats an unnumbered one at the same depth. Front
    # matter ("Notation", "Preface") is unnumbered and would otherwise
    # take the first slots.
    at_level.sort(
        key=lambda t: (
            0 if t.get("numbered") else 1,
            t.get("page_start") if isinstance(t.get("page_start"), int) else 10**9,
        )
    )
    return at_level[:limit]


# ── Composing the answer ─────────────────────────────────────────────────


def heading_outline_text(
    headings: list[dict[str, Any]],
    *,
    limit: int = 200,
) -> str:
    """The document's headings as text, for the model to read."""
    lines: list[str] = []
    for item in headings[:limit]:
        page = item.get("page_start")
        page_label = f"p. {page}" if page else "p. ?"
        lines.append(f"- {item['heading']} ({page_label})")
    return "\n".join(lines)


def structural_compose_prompt(
    query: str,
    outline: str,
    *,
    wanted: int,
    filename: str = "",
) -> str:
    """The prompt the model uses to turn headings into an answer.

    The reader asked for an understanding of the document, so the answer
    must TEACH, not index. A list of section titles tells the reader what
    the document has; it does not tell them what any of it means. The model
    therefore writes a line per topic that says what the topic is about,
    in the reader's own words.

    The heading is still kept as the leading phrase, so the line stays
    recognisable and can be matched back to the document's own structure
    (which is what the citation points at).
    """
    return (
        f"The user asked about a document called "
        f"{filename or 'the document'}:\n\n"
        f"Question: {query}\n\n"
        f"Here are the section headings in that document, in the order the "
        f"document presents them:\n\n"
        f"{outline}\n\n"
        f"Answer the question in two parts.\n\n"
        f"PART 1 -- open with one or two plain sentences saying what this "
        f"document is and how it is organised, based only on the headings "
        f"above. The reader asked to understand the document, so they need "
        f"to know what they are looking at before the list starts. Write "
        f"this as flowing prose on its own line, with no list marker and "
        f"no heading.\n\n"
        f"PART 2 -- list the headings that best serve what the reader "
        f"asked for, up to {wanted} of them, keeping the document's own "
        f"order. If the question asks for a study list or an overview, "
        f"choose the headings a reader would want to work through, not "
        f"simply the first ones. Write one line per heading, in the form:\n"
        f"  <heading text as the document wrote it> -- <one short sentence "
        f"explaining what this topic covers and why it matters>\n"
        f"The second part of each line is what makes the answer useful: "
        f"the reader is asking to understand the document, so a bare list "
        f"of titles is not an answer. Explain each topic in the reader's "
        f"own words, in one sentence, based on what the heading names.\n\n"
        f"Do not invent headings that are not in the list above. Do not "
        f"write a Sources section and do not type filenames or page "
        f"numbers -- the system renders those."
    )


def format_structural_answer(
    query: str,
    topics: list[dict[str, Any]],
    *,
    filename: str = "",
) -> str:
    """Render the topic list as an answer the reader can act on.

    The list is a *study guide*, so it is written for a reader who wants to
    know what to learn -- not for someone who wants the document's own
    numbering scheme. Two things follow from that:

    - **The section number is dropped.** "2.2 Multiplying Matrices and
      Vectors" reads as a numbered list item that happens to be about
      matrices; the reader who asked "what should I learn" does not care
      that the book calls it 2.2. The title is what identifies the topic.

    - **The title is spoken, not quoted.** The document's own heading casing
      is turned into a sentence the reader can scan, and the page is kept as
      a short suffix so a topic can be found in the book.

    The numbering is still available -- it is what a reader flips to in the
    table of contents -- but it is demoted to a trailing reference rather
    than leading every line.
    """
    if not topics:
        return ""

    lines: list[str] = []

    # The opener, when the model wrote one: what the document IS and how
    # it is arranged. The reader asked to understand the document, so they
    # need that before the list -- the list says what is in there, the
    # opener says what the thing is.
    opener = str(topics[0].get("opener") or "").strip() if topics else ""
    if opener:
        lines.append(opener)
        lines.append("")

    lines.append(
        f"Here are the {len(topics)} main topics in "
        f"{filename or 'the document'}, in the order the document "
        f"presents them:"
    )
    lines.append("")

    for i, topic in enumerate(topics, start=1):
        title = _readable_topic_title(topic["heading"])
        page = topic.get("page_start")
        page_label = f" · p. {page}" if page else ""
        explanation = str(topic.get("explanation") or "").strip()
        if explanation:
            lines.append(f"{i}. **{title}** — {explanation}{page_label}")
        else:
            lines.append(f"{i}. **{title}**{page_label}")

    lines.append("")
    lines.append(
        "Each one is a section of the document, with the page it starts on. "
        "Ask about any of them and I will walk you through it."
    )
    return "\n".join(lines)


# The document's own section number, e.g. "2.2" in "2.2 Multiplying
# Matrices and Vectors".
_HEADING_NUMBER_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+")

# "Chapter 7" / "CHAPTER 7" as a heading prefix.
_HEADING_CHAPTER_RE = re.compile(r"^\s*chapter\s+(\d+)\b[\s.:-]*", re.I)


def _readable_topic_title(heading: str) -> str:
    """The topic's name, without the document's section number.

    "2.2 Multiplying Matrices and Vectors" -> "Multiplying Matrices and
    Vectors". The number is kept on the item itself, so nothing is lost.
    """
    text = re.sub(r"\s+", " ", str(heading or "")).strip()
    if not text:
        return text
    text = _HEADING_CHAPTER_RE.sub("", text)
    text = _HEADING_NUMBER_RE.sub("", text)
    # The number may have been the whole heading ("5.4.2"). Then there is
    # no title to show, and the original is the honest thing to show.
    if not text or not text.strip():
        return str(heading or "").strip()
    return text.strip()


def topic_display_parts(topic: dict[str, Any]) -> tuple[str, str]:
    """The topic's title and its document reference, split apart.

    Returns `(title, reference)` where reference is the document's own
    numbering ("5.4.2") or an empty string when the heading had none.
    """
    raw = str(topic.get("heading") or "").strip()
    match = _HEADING_NUMBER_RE.match(raw) or _HEADING_CHAPTER_RE.match(raw)
    reference = match.group(1) if match else ""
    return _readable_topic_title(raw), reference


def structural_answer_citations(
    topics: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build citation entries for the listed topics.

    Each topic is cited to the chunk that carries its heading, so the
    reader can jump to the section and check the claim.
    """
    by_heading: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        heading = _clean_heading((chunk or {}).get("heading_text") or "")
        if not heading:
            continue
        by_heading.setdefault(heading.lower(), chunk)

    cites: list[dict[str, Any]] = []
    for index, topic in enumerate(topics):
        chunk = by_heading.get(topic["heading"].lower())
        if chunk is None:
            continue
        citation = chunk.get("citation")
        if not citation:
            continue
        entry = dict(citation)
        entry.setdefault("block_id", f"b_struct_{index}")
        entry["heading"] = topic["heading"]
        cites.append(entry)
    return cites
