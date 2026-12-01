"""Path constants for temp-experiment scripts (repo-relative, no hardcoded home dirs)."""

from __future__ import annotations

import os
from pathlib import Path

EXPERIMENT_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = EXPERIMENT_ROOT.parent
BACKEND_ROOT = REPO_ROOT / "backend"
DDL_DIR = BACKEND_ROOT / "knowledge_base/inputs/ddl"
ENV_FILE = BACKEND_ROOT / ".env"

JOIN_EXTRACTION_ROOT = EXPERIMENT_ROOT / "join-extraction"
JOIN_LIB = JOIN_EXTRACTION_ROOT / "lib"
JOIN_DATA = JOIN_EXTRACTION_ROOT / "data"
JOIN_FIXTURES = JOIN_EXTRACTION_ROOT / "fixtures"
JOIN_SCRIPTS = JOIN_EXTRACTION_ROOT / "scripts"

JEV_LUNA_ROOT = EXPERIMENT_ROOT / "jev-luna-nl2sql"
JEV_LUNA_SCRIPTS = JEV_LUNA_ROOT / "scripts"
JEV_LUNA_RESULTS = JEV_LUNA_ROOT / "results"
JEV_LUNA_DOCS = JEV_LUNA_ROOT / "docs"

# Optional: set GOLDEN_DATASET_CSV env var to your local golden eval sheet.
GOLDEN_DATASET_CSV = Path(
    os.environ.get(
        "GOLDEN_DATASET_CSV",
        str(JEV_LUNA_RESULTS / "grounding_eval_golden_dataset.csv.placeholder"),
    )
)

DEFAULT_DDL = DDL_DIR / "mavenerp.txt"
DEFAULT_JOINS_FIXTURE = JOIN_DATA / "mavenerp_joins.txt"
DEFAULT_JOINS_COMPILER = JOIN_DATA / "mavenerp_joins_schema_only.txt"
DEFAULT_SCHEMA_ONLY_OUTPUT = DEFAULT_JOINS_COMPILER
DEFAULT_AGENT_OUTPUT = JOIN_DATA / "mavenerp_joins_agent_proto.txt"
DEFAULT_SEMANTIC_OUTPUT = JOIN_DATA / "mavenerp_joins_semantic.txt"
