"""Shared rules for silent defaults vs user-facing clarifications.

When a query omits a time window or top-N count, the pipeline applies defaults
instead of interrupting the user.
"""
from __future__ import annotations

import re

DEFAULT_RANKING_LIMIT = 10

_EXPLICIT_TIME_SCOPE = (
    "ever",
    "all time",
    "all-time",
    "overall",
    "lifetime",
    "historically",
    "always",
    "to date",
    "ytd",
    "this year",
    "this month",
    "this week",
    "today",
    "yesterday",
    "last year",
    "last month",
    "last week",
    "last 7",
    "last 30",
    "past year",
    "past month",
    "since ",
)

_EXPLICIT_TOP_N_RE = re.compile(
    r"\b(?:top|first|bottom|last)\s+\d+\b",
    re.IGNORECASE,
)

_RANKING_QUERY_RE = re.compile(
    r"\b(?:top|highest|lowest|most|least|best|worst|largest|smallest)\b",
    re.IGNORECASE,
)

_TIME_WINDOW_QUESTION_RE = re.compile(
    r"time\s*period|time\s*range|time\s*frame|timeframe|date\s*range|"
    r"which\s+period|what\s+period|what\s+time|when\s+should|"
    r"this\s+year|this\s+month|this\s+week|all\s+time",
    re.IGNORECASE,
)

_TOP_N_QUESTION_RE = re.compile(
    r"how\s+many\s+(?:top|customers|results|rows|items|records|would)|"
    r"top\s+how\s+many|how\s+many\s+.+\s+(?:see|show|want|like\s+to\s+see)|"
    r"how\s+many\s+would\s+you\s+like",
    re.IGNORECASE,
)

_TECHNICAL_MEASURE_QUESTION_RE = re.compile(
    r"\b(?:which (?:business )?measure should represent (?:revenue|sales)|"
    r"does not contain an explicitly named (?:revenue|sales)|"
    r"which (?:replacement|column|measure|field) should be used as (?:a )?revenue proxy)\b",
    re.IGNORECASE,
)


def query_has_time_scope(query: str) -> bool:
    """True when the user already fixed the window (ever / this year / today / …)."""
    text = (query or "").lower()
    for hint in _EXPLICIT_TIME_SCOPE:
        if " " in hint or hint.endswith(" "):
            if hint in text:
                return True
        elif re.search(rf"\b{re.escape(hint)}\b", text):
            return True
    return False


def query_defaults_to_overall(query: str) -> bool:
    """Ranking questions without temporal comparison use the all-time default."""
    return bool(_RANKING_QUERY_RE.search(query or ""))


def is_ranking_query(query: str) -> bool:
    return query_defaults_to_overall(query)


def query_has_explicit_top_n(query: str) -> bool:
    return bool(_EXPLICIT_TOP_N_RE.search(query or ""))


def is_time_window_clarification(question: str) -> bool:
    return bool(_TIME_WINDOW_QUESTION_RE.search(question or ""))


def is_top_n_count_clarification(question: str) -> bool:
    return bool(_TOP_N_QUESTION_RE.search(question or ""))


def is_technical_measure_clarification(question: str) -> bool:
    return bool(_TECHNICAL_MEASURE_QUESTION_RE.search(question or ""))


_SIMPLE_AGGREGATE_RE = re.compile(
    r"\b(?:how many|total number of|count of|number of|give me total|what is the total|what's the total)\b",
    re.IGNORECASE,
)

_SIMPLE_ENTITY_RE = re.compile(
    r"\b(?:jobs?|proposals?|orders?|customers?|users?|records?|invoices?|products?|projects?)\b",
    re.IGNORECASE,
)


def is_simple_aggregate_count_query(query: str) -> bool:
    """Clear count/total questions should not stop for a generic clarification."""
    text = (query or "").strip()
    if not text:
        return False
    if not _SIMPLE_AGGREGATE_RE.search(text):
        return False
    return bool(_SIMPLE_ENTITY_RE.search(text))


def should_suppress_defaultable_clarification(question: str, query: str) -> bool:
    """True when silent defaults apply and the user should not be interrupted."""
    q_text = (question or "").strip()
    if not q_text:
        return False

    suppress_time = (
        is_time_window_clarification(q_text)
        and not query_has_time_scope(query)
    )
    suppress_top_n = (
        is_top_n_count_clarification(q_text)
        and is_ranking_query(query)
        and not query_has_explicit_top_n(query)
    )
    suppress_measure = is_technical_measure_clarification(q_text)
    return suppress_time or suppress_top_n or suppress_measure
