"""batch_validator — feedback_regenerate graph variant inside nlsql.

Per-candidate deterministic adherence checks reusing the shared candidate
classifier. We deliberately skip the LLM-based plan-adherence verdict here
because the downstream sql_ranker already runs a full LLM judge rubric;
running both would double the cost.

Sets validator_ok and validator_findings on each candidate.
"""
import logging
from typing import Any, Dict, List

from nlsql.state import NLSQLState
from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.post_graph.validator import _resolve_dialect
from nlsql.validation.batch_validator_helpers import (
    apply_validation_result,
    classify_candidate_from_state,
)

_log = logging.getLogger("nlsql.feedback_sql.batch_validator")


async def batch_validator_node(state: NLSQLState) -> dict:
    candidates: List[Dict[str, Any]] = list(state.get("candidates") or [])
    if not candidates:
        return {"candidates": []}

    await stream_reasoning(
        "batch_validator",
        "batch_validator",
        f"Running deterministic plan-adherence checks on {len(candidates)} candidate(s).",
    )

    enriched: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        sql = (cand.get("sql") or "").strip()
        result = classify_candidate_from_state(sql, state, dialect_resolver=_resolve_dialect)
        apply_validation_result(cand, result)
        _log.info(
            "[batch_validator] cand=%d validator_ok=%s hard=%d advisory=%d",
            idx,
            cand.get("validator_ok"),
            len(result.hard_findings),
            len(result.advisory_findings),
        )
        enriched.append(cand)

    return {"candidates": enriched}
