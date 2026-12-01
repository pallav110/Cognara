"""Likelihood gap/mass table selection for grounding (stdlib only).

Complexity caps (10/20/30) are CEILINGS only — never fill targets.
Feedback/clarification hard priors always win; semantic/RRF soft adds must
clear gap/mass/relevance gates.

# ponytail: dual SQL cards (run both paths, show outputs) when product UI ready;
# dual_candidates today drives pick-interrupt → hints → re-ground.
"""
from __future__ import annotations

import math

_LIKELIHOOD_TEMP: float = 0.02
_MASS_TARGET: float = 0.90
_AMBIGUITY_MARGIN: float = 0.08
_MIN_LIKELIHOOD: float = 0.03
# Soft table must be at least this fraction of the current best soft P(t).
_SOFT_RELATIVE_FLOOR: float = 0.35
_HARD_PRIOR_BOOST: float = 8.0
_RRF_K: int = 60

# Upper bounds by intent complexity — NOT soft-fill targets.
_COMPLEXITY_CEILING: dict[str, int] = {"simple": 10, "medium": 20, "complex": 30}


def complexity_ceiling(complexity: str | None) -> int:
    """Max tables allowed for this complexity. Never force-fill up to this."""
    key = (complexity or "simple").strip().lower()
    return _COMPLEXITY_CEILING.get(key, 10)


def softmax_likelihoods(boosted: dict[str, float], temp: float = _LIKELIHOOD_TEMP) -> dict[str, float]:
    """Numerically stable softmax over boosted RRF scores → relative likelihoods."""
    if not boosted:
        return {}
    mx = max(boosted.values())
    t = temp if temp > 1e-9 else 1e-9
    exps = {k: math.exp((v - mx) / t) for k, v in boosted.items()}
    z = sum(exps.values()) or 1.0
    return {k: exps[k] / z for k in boosted}


def select_tables_by_likelihood(
    rrf_scores: dict[str, float],
    hard_priors: list[str],
    hard_semantic: list[str],
    *,
    complexity: str | None = "simple",
    mass_target: float = _MASS_TARGET,
    ambiguity_margin: float = _AMBIGUITY_MARGIN,
    min_likelihood: float = _MIN_LIKELIHOOD,
    soft_relative_floor: float = _SOFT_RELATIVE_FLOOR,
    safety_max: int | None = None,
    hard_boost: float = _HARD_PRIOR_BOOST,
) -> tuple[list[str], dict | None, dict[str, float]]:
    """Gap/mass table selection from RRF scores.

    hard_priors / hard_semantic always kept (feedback, clarification, corroboration).
    Soft semantic/RRF candidates are added only when relevant — never padded to ceiling.

    Returns (selected, dual_candidates_or_None, likelihoods).
    dual_candidates = {option_a, option_b, shared_tables, scores} when exactly two
    soft contenders are within ambiguity_margin.
    """
    ceiling = safety_max if safety_max is not None else complexity_ceiling(complexity)
    hard_set = list(dict.fromkeys([*hard_priors, *hard_semantic]))
    boosted: dict[str, float] = {t: float(s) for t, s in rrf_scores.items()}
    for t in hard_set:
        base = boosted.get(t, 1.0 / (_RRF_K + 1))
        boosted[t] = base * hard_boost

    likelihoods = softmax_likelihoods(boosted)
    # Ceiling limits SOFT adds only. Feedback/clarification hard priors and
    # corroborated hard_semantic are never truncated to fit 10/20/30.
    selected: list[str] = []
    for t in hard_set:
        if t not in selected:
            selected.append(t)

    selected_set = set(selected)
    soft = sorted(
        (t for t in likelihoods if t not in selected_set),
        key=lambda t: -likelihoods[t],
    )
    top_soft_p = likelihoods.get(soft[0], 0.0) if soft else 0.0

    def _mass(tables: list[str]) -> float:
        return sum(likelihoods.get(t, 0.0) for t in tables)

    while soft and len(selected) < ceiling:
        cum = _mass(selected)
        a = soft[0]
        pa = likelihoods.get(a, 0.0)
        if pa < min_likelihood and cum >= mass_target:
            break
        # Strong core already chosen — don't soft-fill weak tail.
        if cum >= 0.70 and pa < 0.20:
            break
        # Relative relevance: soft must stay close to the best soft candidate.
        if top_soft_p > 0 and pa < soft_relative_floor * top_soft_p and selected:
            break
        if pa < min_likelihood and not selected:
            selected.append(a)
            soft = soft[1:]
            continue

        if len(soft) >= 2:
            b = soft[1]
            pb = likelihoods.get(b, 0.0)
            gap = pa - pb
            # Dual only for a real same-role dispute — not two weak noise tables
            # after a strong hard prior already covers most mass.
            meaningful = cum < 0.35 or (pa >= 0.20 and pb >= 0.15)
            if (
                meaningful
                and gap < ambiguity_margin
                and pa >= min_likelihood
                and pb >= min_likelihood
                and cum < mass_target
            ):
                return selected, {
                    "option_a": a,
                    "option_b": b,
                    "shared_tables": list(selected),
                    "scores": {a: round(pa, 6), b: round(pb, 6)},
                }, likelihoods

        gap_next = pa - (likelihoods.get(soft[1], 0.0) if len(soft) > 1 else 0.0)
        if cum >= mass_target and gap_next < ambiguity_margin:
            break
        selected.append(a)
        soft = soft[1:]

    # Soft path respects ceiling; hard set may already be larger (intentional).
    if len(selected) <= ceiling:
        return selected, None, likelihoods
    # Only trim soft overflow — never drop hard_set members.
    hard_keep = [t for t in selected if t in set(hard_set)]
    soft_keep = [t for t in selected if t not in set(hard_set)]
    room = max(0, ceiling - len(hard_keep))
    return hard_keep + soft_keep[:room], None, likelihoods
