"""Typo-tolerant retrieval for document questions.

A reader types "show me the diagras" and the document says "diagram". BM25
is an exact-token matcher, so "diagras" scores zero against every chunk and
the answer path abstains -- the document plainly contains the thing the
reader asked for, and the system says it does not.

The fix belongs in retrieval, not in a special case for "diagram". A query
term that is not in the document's vocabulary is looked up against that
vocabulary and, when exactly one word is close enough, the query is widened
to include it. Two properties make this safe:

1. **The document is the dictionary.** A correction can only ever be a word
   the document itself uses, so "diagras" becomes "diagram" and not
   "diagrams" or "diagrass" -- the answer stays inside the document.
2. **Ambiguity is not corrected.** If two words are equally close, the term
   is left alone. A wrong correction is worse than a miss: it sends the
   reader to a passage about something else while claiming it is an answer.

The expansion is additive -- the original token stays in the query. A term
that really does appear in the document is never replaced, so a document
about "bias" and "biases" is unaffected.

The comparison is on **stems**, because the index is built on stems: the
query word and the document word it was meant to be have to be reduced the
same way before they can be compared, or "architecture" and "architectur"
look like different words.

There is no edit-distance library in the runtime image, so the comparison
is a bounded Levenshtein implemented here: documents are small enough that
the cost is irrelevant next to the LLM calls this sits between.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional, Sequence

# A query token shorter than this is too short to correct safely. "teh"
# is two edits from "the", but at three characters a single wrong
# correction ruins the query, and short words are usually already right.
MIN_CORRECTABLE_LEN = 4

# The largest edit distance that still counts as a typo of a word of this
# length. One edit is the overwhelming majority of real typos; two is
# allowed only on longer words, where the odds of a coincidental match are
# lower.
MAX_EDITS_SHORT = 1
MAX_EDITS_LONG = 2
LONG_WORD_THRESHOLD = 7

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _bounded_levenshtein(a: str, b: str, *, limit: int) -> int:
    """Levenshtein distance, abandoned as soon as it exceeds `limit`.

    Returns `limit + 1` when the distance is known to be at least that.
    Two rows are enough: only the previous row is ever read.

    The early exit is sound because the minimum of each row is
    non-decreasing: every cell is derived from a cell of the row above
    plus at most one, so once a whole row is past the limit, so is the
    final distance.
    """
    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1

    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        row_min = i
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            value = min(
                previous[j] + 1,        # deletion
                current[j - 1] + 1,     # insertion
                previous[j - 1] + cost,  # substitution
            )
            current.append(value)
            if value < row_min:
                row_min = value
        if row_min > limit:
            return limit + 1
        previous = current
    return previous[-1]


def _max_edits(word: str) -> int:
    return MAX_EDITS_LONG if len(word) >= LONG_WORD_THRESHOLD else MAX_EDITS_SHORT


def _as_vocabulary(vocabulary: Any) -> dict[str, str]:
    """The vocabulary as a stem -> surface-form map.

    A plain list is accepted and treated as the surface forms themselves.
    The stem is what the index matches on, so the comparison happens on
    stems and the surface form is what comes back -- a correction the
    reader could recognise, and a word the document actually uses.
    """
    if isinstance(vocabulary, Mapping):
        return {str(k): str(v) for k, v in vocabulary.items()}
    out: dict[str, str] = {}
    for word in vocabulary or []:
        text = str(word or "").strip().lower()
        if not text:
            continue
        out.setdefault(_stem(text), text)
    return out


def _stem(word: str) -> str:
    from document_intelligence.text_matching import stem

    return stem(word)


def correct_token(token: str, vocabulary: Any) -> Optional[str]:
    """The document word this token was meant to be, or None.

    None means "no correction" -- either the token is already in the
    document, or nothing in the document is close enough, or the close
    word is ambiguous. An ambiguous correction is never returned: a reader
    who asked about "portal" is not helped by being shown a passage about
    "portal" spelled three different ways.
    """
    from document_intelligence.text_matching import tokenize

    word = (token or "").strip().lower()
    if len(word) < MIN_CORRECTABLE_LEN:
        return None
    if not tokenize(word):
        return None

    candidates = _as_vocabulary(vocabulary)
    if not candidates:
        return None

    stem = _stem(word)
    if stem in candidates:
        return None

    limit = _max_edits(word)
    # Every word at the winning distance is kept, not just the first one
    # found: "formet" is one edit from both "format" and "forms", and
    # picking the first one to come out of the dictionary would be a
    # coin toss dressed up as a correction.
    winners: list[tuple[str, str]] = []
    best_distance = limit + 1
    for candidate_stem, surface in candidates.items():
        # Cheap length filter before the edit-distance call.
        if abs(len(candidate_stem) - len(stem)) > limit:
            continue
        distance = _bounded_levenshtein(stem, candidate_stem, limit=limit)
        if distance < best_distance:
            best_distance = distance
            winners = [(candidate_stem, surface)]
        elif distance == best_distance:
            winners.append((candidate_stem, surface))
    if not winners or best_distance > limit:
        return None
    if len(winners) > 1:
        # Two words are equally close. Guessing between them is worse than
        # admitting the query is as typed.
        return None
    return winners[0][1]


def corrected_terms(
    query: str,
    vocabulary: Any,
    *,
    max_corrections: int = 4,
) -> list[str]:
    """The document words the query was probably meant to contain.

    Only the *distinctive* words are considered. Correcting a common word
    changes the shape of the question without changing what it is about,
    and a mistyped "the" is not what made the retrieval fail.
    """
    from document_intelligence.answerability import distinctive_query_terms

    out: list[str] = []
    seen: set[str] = set()
    for token in distinctive_query_terms(query or ""):
        if token in seen:
            continue
        seen.add(token)
        corrected = correct_token(token, vocabulary)
        if corrected and corrected not in seen:
            seen.add(corrected)
            out.append(corrected)
        if len(out) >= max_corrections:
            break
    return out


def expand_query_with_corrections(
    query: str,
    vocabulary: Any,
    *,
    max_corrections: int = 4,
) -> str:
    """The query with any confident corrections appended.

    The original query is kept intact and the corrections are added as
    extra terms, so a wrong correction costs a little noise in the ranking
    rather than losing the passage the original query found.
    """
    corrections = corrected_terms(query, vocabulary, max_corrections=max_corrections)
    if not corrections:
        return query
    return f"{query} {' '.join(corrections)}"


def document_vocabulary(chunks: Iterable[Any]) -> dict[str, str]:
    """Every word in the document, as a stem -> surface-form map.

    The document is the dictionary a typo is looked up in, so a correction
    can only ever be a word the document itself contains. The stem is the
    key because that is what the index matches on; the surface form is the
    value because that is what a reader would recognise.

    The heading of a chunk counts as part of the document's vocabulary: a
    document whose section is called "Architecture Diagram" uses that word
    whether or not the prose repeats it.
    """
    from document_intelligence.text_matching import tokenize

    words: dict[str, str] = {}
    for chunk in chunks:
        if isinstance(chunk, Mapping):
            text = str(chunk.get("text") or "")
            heading = str(chunk.get("heading_text") or "")
        else:
            text = str(getattr(chunk, "text", "") or "")
            heading = str(getattr(chunk, "heading_text", "") or "")
        for source in (heading, text):
            if not source:
                continue
            for token in tokenize(source):
                if len(token) < MIN_CORRECTABLE_LEN:
                    continue
                words.setdefault(_stem(token), token)
    return words
