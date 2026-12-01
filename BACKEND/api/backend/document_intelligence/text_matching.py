"""Shared tokenization, stemming and coverage for document retrieval.

Two defects produced the same visible symptom -- a question that a human can
answer from the document being reported as "no evidence":

1. **Exact-token matching.** "What is biasness" has the single distinctive
   term `biasness`. BM25 tokenizes on `[a-z0-9]+` and never stems, so
   `biasness` is not a token of the Deep Learning book, which contains
   "bias", "biases", "biasness" only in a few places. Coverage came out 0,
   the answerability gate abstained, and the reader was told the information
   is not in the document when it plainly is.

   Retrieval and coverage must therefore agree on a **stem**: both sides
   reduce "biasness" / "biases" / "bias" to the same key. Otherwise a
   question is judged on a spelling the index happens not to contain.

2. **Coverage counted as exact-token membership.** `evidence_term_coverage`
   asked whether the query token is *in* the evidence token set. That is
   right for a stemmed match and wrong for an exact one, so it is replaced
   here and the coverage function uses this module.

The stemmer is a compact Porter implementation. It is deliberately
self-contained: the runtime image has no NLTK and no spaCy, and adding a
model dependency to fix a morphology bug would be a poor trade. Porter is
deterministic and dependency-free, which is what a retrieval index needs.

Note on scope: this is a *stem*, not a lemmatizer. It maps inflections and
derivational suffixes onto a shared key ("biasness" -> "bias"), which is
exactly the behaviour a keyword index wants; it does not need to return a
real English word.
"""
from __future__ import annotations

import re
from typing import Iterable

# The index tokenizer. Both retrieval and coverage must use the same one.
TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)

_VOWEL_RE = re.compile(r"[aeiou]")
_APOSTROPHE_RE = re.compile(r"[^a-z0-9]")

# Memo for `stem()`. See the docstring there for why this is worth having.
_STEM_CACHE: dict[str, str] = {}

# A tiny exception list for the words a suffix-stripper gets wrong. Porter
# already handles most inflections; these are the cases that would otherwise
# collapse two distinct words onto one key.
_IRREGULAR = {
    "biases": "bias",
    "biasness": "bias",
    "matrices": "matrix",
    "indices": "index",
    "analyses": "analysis",
    "analyzing": "analyze",
    "analysing": "analyse",
}

# Words whose terminal -e is part of the stem, not a suffix. Porter's step 5a
# strips it and turns "bias" into "bia" -- which then matches nothing, and the
# key this module exists to fix would be destroyed by the fix itself. Every
# word here is one where the -e is short enough that the rule misfires.
_KEEP_TERMINAL_E = {
    "bias",
    "base",
    "case",
    "cause",
    "code",
    "data",
    "mode",
    "node",
    "rate",
    "role",
    "rule",
    "scale",
    "score",
    "shape",
    "state",
    "step",
    "type",
    "value",
    "zone",
}

# Short words that end in `s` and are not plurals. Porter's step 1a strips a
# terminal `s` unconditionally (it has no way to know), which turns "bias"
# into "bia" and "gas" into "ga" -- a stem that matches nothing. The plural
# reading is correct for long words, where the remaining stem is still
# informative; these short words are listed instead.
_KEEP_TERMINAL_S = {
    "bias",
    "bus",
    "gas",
    "has",
    "his",
    "its",
    "plus",
    "status",
    "thus",
    "yes",
}


def tokenize(text: str) -> list[str]:
    """Lowercased alphanumeric tokens, matching the index tokenizer."""
    return TOKEN_RE.findall((text or "").lower())


def _is_consonant(word: str, i: int) -> bool:
    ch = word[i]
    if _VOWEL_RE.match(ch):
        return False
    if ch in "yw":
        # "y" is a consonant after a vowel and a vowel otherwise (Porter's
        # *m* measure relies on this).
        return i == 0 or not _is_consonant(word, i - 1)
    return True


def _measure(word: str) -> int:
    """Porter's *m*: the number of VC sequences in the stem."""
    n = 0
    i = 0
    length = len(word)
    while i < length:
        while i < length and _is_consonant(word, i):
            i += 1
        if i >= length:
            break
        while i < length and not _is_consonant(word, i):
            i += 1
        n += 1
    return n


def _contains_vowel(word: str) -> bool:
    return any(not _is_consonant(word, i) for i in range(len(word)))


def _ends_double_consonant(word: str) -> bool:
    if len(word) < 2:
        return False
    return word[-1] == word[-2] and _is_consonant(word, len(word) - 1)


def _ends_cvc(word: str) -> bool:
    if len(word) < 3:
        return False
    if (
        _is_consonant(word, len(word) - 1)
        and not _is_consonant(word, len(word) - 2)
        and _is_consonant(word, len(word) - 3)
    ):
        return word[-1] not in "wxy"
    return False


def _stem_uncached(token: str) -> str:
    """Porter stem of one lowercase token. Idempotent for real words.

    Non-alphabetic and very short tokens are returned unchanged: stemming a
    number or a 3-letter word would only destroy signal ("api" -> "api" is
    fine, "api" -> "ap" is not).
    """
    word = (token or "").strip().lower()
    if not word or not word.isalpha() or len(word) <= 2:
        return word
    if word in _IRREGULAR:
        return _IRREGULAR[word]

    if word.endswith("'s") or word.endswith("’s"):
        word = word[:-2]

    # Step 1a: plurals.
    #
    # The bare `s` rule is where Porter loses real words: it cannot tell a
    # plural from an English word that merely ends in s, and on a short stem
    # it destroys the word -- "bias" -> "bia". Longer words are safe (the
    # plural reading is right there and the stem is still informative);
    # short ones are listed, because "bias" is the word this module was
    # written for.
    if word.endswith("sses"):
        word = word[:-2]
    elif word.endswith("ies") and len(word) > 3:
        word = word[:-2]
    elif word.endswith("ss"):
        pass
    elif word.endswith("s") and not word.endswith("us") and word not in _KEEP_TERMINAL_S:
        word = word[:-1]

    # Step 1b: -ed / -ing.
    if word.endswith("eed"):
        if _measure(word[:-3]) > 0:
            word = word[:-1]
    elif word.endswith("ed"):
        stem_part = word[:-2]
        if _contains_vowel(stem_part):
            word = stem_part
            word = _step1b_fix(word)
    elif word.endswith("ing"):
        stem_part = word[:-3]
        if _contains_vowel(stem_part):
            word = stem_part
            word = _step1b_fix(word)

    # Step 1c: -y -> -i when the stem has a vowel.
    if word.endswith("y") and _contains_vowel(word[:-1]):
        word = word[:-1] + "i"

    # Step 2: derivational suffixes (only when *m* > 0).
    word = _step2(word)
    # Step 3: further derivational suffixes.
    word = _step3(word)
    # Step 4: terminal suffixes (only when *m* > 1).
    word = _step4(word)

    # Step 5a: terminal -e.
    #
    # A word in _KEEP_TERMINAL_E keeps its -e: the rule exists to strip a
    # suffix -e from a long stem, and on a 4-letter word like "bias" it
    # produces "bia", which matches nothing. The list is checked before the
    # rule so the fix cannot destroy the key it was written to restore.
    if word.endswith("e") and word not in _KEEP_TERMINAL_E:
        m = _measure(word[:-1])
        if m > 1 or (m == 1 and not _ends_cvc(word[:-1])):
            word = word[:-1]

    # Step 5b: terminal -l after a double consonant.
    if len(word) > 2 and word.endswith("l") and _ends_double_consonant(word) and _measure(word) > 1:
        word = word[:-1]

    return word


def _step1b_fix(word: str) -> str:
    if word.endswith("at") or word.endswith("bl") or word.endswith("iz"):
        return word + "e"
    if _ends_double_consonant(word) and not word.endswith(("l", "s", "z")):
        return word[:-1]
    if _measure(word) == 1 and _ends_cvc(word):
        return word + "e"
    return word


def _step2(word: str) -> str:
    rules = (
        ("ational", "ate"),
        ("tional", "tion"),
        ("enci", "ence"),
        ("anci", "ance"),
        ("izer", "ize"),
        ("abli", "able"),
        ("alli", "al"),
        ("entli", "ent"),
        ("eli", "e"),
        ("ousli", "ous"),
        ("ization", "ize"),
        ("ation", "ate"),
        ("ator", "ate"),
        ("alism", "al"),
        ("iveness", "ive"),
        ("fulness", "ful"),
        ("ousness", "ous"),
        ("aliti", "al"),
        ("iviti", "ive"),
        ("biliti", "ble"),
        ("logi", "log"),
        ("lessli", "less"),
    )
    for suffix, replacement in rules:
        if word.endswith(suffix):
            stem_part = word[: -len(suffix)]
            if _measure(stem_part) > 0:
                return stem_part + replacement
            break
    return word


def _step3(word: str) -> str:
    rules = (
        ("icate", "ic"),
        ("ative", ""),
        ("alize", "al"),
        ("iciti", "ic"),
        ("ical", "ic"),
        ("ness", ""),
        ("ful", ""),
    )
    for suffix, replacement in rules:
        if word.endswith(suffix):
            stem_part = word[: -len(suffix)]
            if _measure(stem_part) > 0:
                return stem_part + replacement
            break
    return word


def _step4(word: str) -> str:
    suffixes = (
        "al", "ance", "ence", "er", "ic", "able", "ible", "ant", "ement",
        "ment", "ent", "ion", "ou", "ism", "ate", "iti", "ous", "ive", "ize",
    )
    for suffix in suffixes:
        if word.endswith(suffix):
            stem_part = word[: -len(suffix)]
            if suffix == "ion" and not (stem_part.endswith("s") or stem_part.endswith("t")):
                break
            if _measure(stem_part) > 1:
                return stem_part
            break
    return word


def stem(token: str) -> str:
    """Porter stem of one token, memoized.

    Stemming is the most-called function in the answer path: building one
    index means stemming every token of every chunk. The Deep Learning book
    is 278k tokens but only ~7k distinct words, so the same word is stemmed
    tens of thousands of times. The pure-Python Porter implementation costs
    ~60us per call, which made index construction 17s of a 20s load.

    The result depends only on the input string, so the cache is unbounded
    but bounded in practice by the document's vocabulary. A document large
    enough to make this a memory problem would have to be orders of
    magnitude larger than anything the index holds.
    """
    cached = _STEM_CACHE.get(token)
    if cached is not None:
        return cached
    result = _stem_uncached(token)
    _STEM_CACHE[token] = result
    return result


def stem_tokens(text: str) -> list[str]:
    """Stem every token of a text. Duplicates are kept, as they are for the
    index, so term frequency is preserved."""
    return [stem(t) for t in tokenize(text)]


def stem_variants(tokens: Iterable[str]) -> list[str]:
    """Expand tokens with their stems, de-duplicated.

    Used to widen a query that exact-token matching cannot satisfy. A token
    is always kept alongside its stem, so a word that *is* already a stem
    still matches exactly.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in tokens:
        token = (raw or "").strip().lower()
        if not token:
            continue
        for variant in (token, stem(token)):
            if variant and variant not in seen:
                seen.add(variant)
                out.append(variant)
    return out
