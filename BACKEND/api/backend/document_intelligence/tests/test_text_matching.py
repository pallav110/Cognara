"""Tests for stemming, tokenization and the coverage match.

The defect these guard against: a question the document plainly answers
was reported as "no evidence" because the question's spelling was not the
document's spelling. "What is biasness" against a book that says "bias"
scored zero on every passage, and the answer was thrown away.
"""
from __future__ import annotations

import pytest

from document_intelligence.answerability import (
    distinctive_query_terms,
    evidence_term_coverage,
)
from document_intelligence.text_matching import (
    stem,
    stem_tokens,
    stem_variants,
    tokenize,
)


# ── The stemmer ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "word,expected",
    [
        ("biasness", "bias"),
        ("biases", "bias"),
        ("bias", "bias"),
        ("biasing", "bias"),
        ("networks", "network"),
        ("network", "network"),
        ("regularization", "regular"),
        ("regularizing", "regular"),
        ("matrices", "matrix"),
        ("matrix", "matrix"),
        ("generalization", "gener"),
        ("optimization", "optim"),
        ("learning", "learn"),
        ("learned", "learn"),
        ("running", "run"),
        ("convolution", "convolut"),
        ("convolutional", "convolut"),
        ("parameters", "paramet"),
        ("probabilities", "probabl"),
        ("probability", "probabl"),
    ],
)
def test_stem_maps_forms_onto_a_shared_root(word, expected):
    assert stem(word) == expected


def test_stem_keeps_short_words_that_look_like_plurals():
    """Porter's rules strip a terminal `s` blindly.

    "bias" -> "bia" and "gas" -> "ga" are not stems; they are destroyed
    words, and they are the exact words this module exists to rescue.
    """
    assert stem("bias") == "bias"
    assert stem("gas") == "gas"
    assert stem("plus") == "plus"


def test_stem_keeps_the_terminal_e_of_short_words():
    """Step 5a strips a terminal -e, which turns "bias" into "bia"."""
    assert stem("bias") == "bias"
    assert stem("code") == "code"
    assert stem("value") == "value"


def test_stem_leaves_numbers_and_short_tokens_alone():
    assert stem("42") == "42"
    assert stem("lr") == "lr"
    assert stem("cnn") == "cnn"


def test_stem_is_idempotent():
    """Stemming a stem must not change it again, or the index and the
    query would disagree about what a token is."""
    for word in ("biasness", "networks", "regularization", "convolutional"):
        once = stem(word)
        assert stem(once) == once


def test_tokenize_keeps_only_alphanumerics():
    assert tokenize("Q23 - What is biasness?") == ["q23", "what", "is", "biasness"]


def test_stem_variants_keeps_the_token_and_its_stem():
    """Both forms are kept, so a word that IS already a stem still
    matches exactly, and a word that needs stemming also matches."""
    assert stem_variants(["biasness"]) == ["biasness", "bias"]
    assert stem_variants(["bias"]) == ["bias"]


def test_stem_variants_deduplicates():
    assert stem_variants(["biasness", "biasness"]) == ["biasness", "bias"]


def test_stem_tokens_stems_every_token():
    assert stem_tokens("What is biasness and the biases?") == [
        "what",
        "is",
        "bias",
        "and",
        "the",
        "bias",
    ]


# ── Coverage ───────────────────────────────────────────────────────────────
def _hit(text: str) -> dict:
    return {"chunk": None, "text_preview": text}


def test_coverage_counts_a_stemmed_match():
    """The question says "biasness", the passage says "bias".

    Before the fix this was 0/1 and the answer was thrown away on a
    question the document answers on p.133.
    """
    coverage = evidence_term_coverage(
        "What is biasness",
        [_hit("The bias of an estimator is its expected deviation.")],
    )
    assert coverage["terms_found"] == 1
    assert coverage["terms_total"] == 1
    assert coverage["coverage_ratio"] == 1.0


def test_coverage_still_counts_an_exact_match():
    coverage = evidence_term_coverage(
        "What is bias",
        [_hit("The bias of an estimator is its expected deviation.")],
    )
    assert coverage["terms_found"] == 1


def test_coverage_does_not_count_an_absent_term():
    coverage = evidence_term_coverage(
        "What is biasness",
        [_hit("Pooling reduces the spatial dimensions of a feature map.")],
    )
    assert coverage["terms_found"] == 0
    assert coverage["coverage_ratio"] == 0.0


def test_distinctive_terms_skip_stopwords():
    assert distinctive_query_terms("What is the bias of an estimator") == [
        "bias",
        "estimator",
    ]


# ── The memo on stem() ─────────────────────────────────────────────────────
def test_stem_is_memoized_and_identical_to_the_uncached_path():
    """`stem` must return exactly what the uncached implementation returns.

    The memo exists because stemming every token of every chunk dominated
    index construction (17s of a 20s load). A memo that changed an answer
    would be a silent retrieval regression, so every token of a realistic
    vocabulary is checked against `_stem_uncached`.
    """
    from document_intelligence.text_matching import _STEM_CACHE, _stem_uncached

    _STEM_CACHE.clear()
    words = [w for w in tokenize(
        "Biases biasness matrices indices analyses analyzing analysing "
        "encoder encoders encoding encoded encodes ran running runs "
        "pooling pooled pools softmax convolution convolutional "
        "the and of 2026 v2 a b 3.14"
    )]
    for word in words:
        assert stem(word) == _stem_uncached(word), word

    # Second call is a cache hit and must agree with the first.
    for word in words:
        assert stem(word) == _stem_uncached(word), word

    # The cache actually filled.
    assert len(_STEM_CACHE) >= len(set(words))


def test_stem_cache_does_not_change_retrieval_keys():
    """The keys the index and the query reduce to are unchanged by the memo."""
    sentence = "Dropout randomly zeroes activations during training."
    tokens = tokenize(sentence)
    cold = [stem(t) for t in tokens]
    warm = [stem(t) for t in tokens]
    assert cold == warm
    assert "dropout" in cold
