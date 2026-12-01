"""Repo-root paths for NL-SQL evaluation artifacts (not under api/)."""

from __future__ import annotations

import os
from pathlib import Path

# api/backend/evaluations -> repo root is three parents up
_EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = _EVAL_DIR.parent.parent.parent

# Matches AGENTS.md: evaluation_evidence/ at repository root
NLSQL_EVAL_RESULTS_DIR = REPO_ROOT / "evaluation_evidence" / "nlsql_runs"


def resolve_results_dir(override: Path | str | None = None) -> Path:
    """Resolve output directory (absolute). Relative paths use the process cwd (run from api/)."""
    if override is not None and str(override).strip():
        path = Path(override)
        return path if path.is_absolute() else path.resolve()

    env = os.environ.get("NLSQL_EVAL_RESULTS_DIR", "").strip()
    if env:
        path = Path(env)
        return path if path.is_absolute() else path.resolve()

    return NLSQL_EVAL_RESULTS_DIR
