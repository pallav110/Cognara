"""Stage 1 — cheap pre-relatedness from company/user/connection metadata."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set
from urllib.parse import urlparse

from models import Connection

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "db",
        "database",
        "prod",
        "dev",
        "test",
        "staging",
        "main",
        "data",
        "app",
        "sql",
        "mongo",
        "mysql",
        "postgres",
        "postgresql",
        "mongodb",
    }
)

# Floor: reject when score below this and no useful connection-name overlap
PRE_SCORE_FLOOR = 25.0
PRE_SCORE_PASS = 40.0


def tokenize(text: Optional[str]) -> Set[str]:
    if not text:
        return set()
    tokens = {t for t in _TOKEN_RE.findall(str(text).lower()) if len(t) > 1 and t not in _STOP}
    return tokens


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 0.0
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return (100.0 * inter / union) if union else 0.0


def _website_domain(website: Optional[str]) -> Optional[str]:
    if not website:
        return None
    raw = str(website).strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = urlparse(raw).hostname or ""
    except Exception:
        return None
    host = host.lower().removeprefix("www.")
    return host or None


@dataclass
class PreRelatednessResult:
    passed: bool
    score: float
    vetoes: List[str] = field(default_factory=list)
    signals: Dict[str, Any] = field(default_factory=dict)
    message: Optional[str] = None


@dataclass
class CompanyContext:
    company_code: str
    company_name: Optional[str] = None
    industry_name: Optional[str] = None
    website: Optional[str] = None
    organization_description: Optional[str] = None
    owner_department_ids: Sequence[int] = ()


def score_pre_relatedness(
    connections: Sequence[Connection],
    *,
    company_ctx: Optional[CompanyContext] = None,
) -> PreRelatednessResult:
    """Score whether connections look like they belong together before schema checks."""
    if len(connections) < 2:
        # The check does not apply to a one-member group. Report it as
        # skipped rather than as a perfect score, which read as "this group
        # passed the relatedness check with perfect confidence".
        return PreRelatednessResult(
            passed=True,
            score=None,
            signals={"reason": "single_member", "applicable": False},
            message="Single member — pre-relatedness skipped",
        )

    vetoes: List[str] = []
    signals: Dict[str, Any] = {}

    company_codes = {
        str(getattr(c, "company_code", "") or "").strip() for c in connections
    }
    company_codes.discard("")
    if len(company_codes) > 1:
        return PreRelatednessResult(
            passed=False,
            score=0.0,
            vetoes=["different_company_code"],
            signals={"company_codes": sorted(company_codes)},
            message="Connections belong to different companies and cannot share a group.",
        )
    if not company_codes and company_ctx and company_ctx.company_code:
        # connections missing company_code — soft warn only
        signals["missing_company_code"] = True

    owner_ids = {int(c.user_id) for c in connections if getattr(c, "user_id", None) is not None}
    same_owner = len(owner_ids) == 1
    signals["same_owner"] = same_owner
    signals["owner_ids"] = sorted(owner_ids)

    visibilities = {str(getattr(c, "visibility", "personal") or "personal") for c in connections}
    signals["visibilities"] = sorted(visibilities)
    visibility_consistent = len(visibilities) == 1

    # Pairwise connection naming / endpoint token overlap
    name_scores: List[float] = []
    endpoint_scores: List[float] = []
    shared_hosts = 0
    pair_count = 0
    for i, a in enumerate(connections):
        for b in connections[i + 1 :]:
            pair_count += 1
            a_name = tokenize(getattr(a, "connection_name", None)) | tokenize(
                getattr(a, "database", None)
            ) | tokenize(getattr(a, "schema_name", None))
            b_name = tokenize(getattr(b, "connection_name", None)) | tokenize(
                getattr(b, "database", None)
            ) | tokenize(getattr(b, "schema_name", None))
            name_scores.append(_jaccard(a_name, b_name))

            a_host = str(getattr(a, "host", "") or "").strip().lower()
            b_host = str(getattr(b, "host", "") or "").strip().lower()
            if a_host and b_host and a_host == b_host:
                shared_hosts += 1

            a_ep = tokenize(a_host) | tokenize(getattr(a, "database", None))
            b_ep = tokenize(b_host) | tokenize(getattr(b, "database", None))
            endpoint_scores.append(_jaccard(a_ep, b_ep))

    avg_name = sum(name_scores) / len(name_scores) if name_scores else 0.0
    avg_endpoint = sum(endpoint_scores) / len(endpoint_scores) if endpoint_scores else 0.0
    signals["avg_name_token_overlap"] = round(avg_name, 2)
    signals["avg_endpoint_token_overlap"] = round(avg_endpoint, 2)
    signals["shared_host_pairs"] = shared_hosts
    signals["pair_count"] = pair_count

    # Soft company-context boost: do connection tokens overlap company keywords?
    company_tokens: Set[str] = set()
    if company_ctx:
        company_tokens |= tokenize(company_ctx.company_name)
        company_tokens |= tokenize(company_ctx.industry_name)
        company_tokens |= tokenize(company_ctx.organization_description)
        domain = _website_domain(company_ctx.website)
        if domain:
            company_tokens |= tokenize(domain.split(".")[0])
        signals["company_token_count"] = len(company_tokens)

    company_overlap_scores: List[float] = []
    for c in connections:
        c_tokens = (
            tokenize(getattr(c, "connection_name", None))
            | tokenize(getattr(c, "database", None))
            | tokenize(getattr(c, "schema_name", None))
        )
        company_overlap_scores.append(_jaccard(c_tokens, company_tokens) if company_tokens else 0.0)
    avg_company_overlap = (
        sum(company_overlap_scores) / len(company_overlap_scores) if company_overlap_scores else 0.0
    )
    signals["avg_company_keyword_overlap"] = round(avg_company_overlap, 2)

    score = 0.0
    # Base: same tenant
    if len(company_codes) <= 1:
        score += 30.0
    if same_owner:
        score += 20.0
    if visibility_consistent:
        score += 5.0
    # Naming / endpoint
    score += min(25.0, avg_name * 0.35)
    score += min(10.0, avg_endpoint * 0.15)
    if shared_hosts > 0:
        score += 5.0  # soft only
    score += min(10.0, avg_company_overlap * 0.15)

    score = round(min(100.0, score), 2)
    signals["pre_score"] = score

    # Hard fail: no company alignment and no name overlap
    if len(company_codes) > 1:
        vetoes.append("different_company_code")

    if score < PRE_SCORE_FLOOR and avg_name < 5.0:
        vetoes.append("weak_pre_signals")
        return PreRelatednessResult(
            passed=False,
            score=score,
            vetoes=vetoes,
            signals=signals,
            message=(
                "These sources don't appear related from connection and company metadata. "
                "Create a separate group, or manually map a join key if you're sure."
            ),
        )

    passed = score >= PRE_SCORE_PASS or avg_name >= 15.0 or same_owner
    if not passed:
        vetoes.append("pre_score_below_pass")
        return PreRelatednessResult(
            passed=False,
            score=score,
            vetoes=vetoes,
            signals=signals,
            message=(
                "Pre-relatedness check failed — connection naming and ownership signals "
                "are too weak to treat these as one app."
            ),
        )

    return PreRelatednessResult(
        passed=True,
        score=score,
        vetoes=vetoes,
        signals=signals,
        message="Pre-relatedness passed",
    )
