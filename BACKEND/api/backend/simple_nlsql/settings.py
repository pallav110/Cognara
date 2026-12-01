"""Environment configuration for the simple_nlsql experiment package."""

from __future__ import annotations

import os
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SNAPSHOT_DIR = BACKEND_ROOT / "data" / "simple_nlsql" / "snapshots"

SIMPLE_NLSQL_ENABLED = os.getenv("SIMPLE_NLSQL_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

SIMPLE_NLSQL_SNAPSHOT_DIR = Path(
    os.getenv("SIMPLE_NLSQL_SNAPSHOT_DIR", str(DEFAULT_SNAPSHOT_DIR))
).expanduser()

_allowlist_raw = os.getenv("SIMPLE_NLSQL_CONNECTION_ALLOWLIST", "").strip()
SIMPLE_NLSQL_CONNECTION_ALLOWLIST: frozenset[str] = frozenset(
    part.strip() for part in _allowlist_raw.split(",") if part.strip()
)

_tenant_allowlist_raw = os.getenv("SIMPLE_NLSQL_TENANT_ALLOWLIST", "").strip()
SIMPLE_NLSQL_TENANT_ALLOWLIST: frozenset[str] = frozenset(
    part.strip() for part in _tenant_allowlist_raw.split(",") if part.strip()
)

SIMPLE_NLSQL_METAKB_DEFAULT_ON = os.getenv(
    "SIMPLE_NLSQL_METAKB_DEFAULT_ON", "false"
).strip().lower() in {"1", "true", "yes", "on"}

# MySQL/PostgreSQL: catalog → planner → SQL (parity with Mongo branch on /new-nl-sql/stream).
SQL_CATALOG_DIRECT_ENABLED = os.getenv(
    "SQL_CATALOG_DIRECT_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}

# After governed NL-SQL graph failure, try MetaKB catalog-direct before schema explorer.
NLSQL_CATALOG_GRAPH_FALLBACK_ENABLED = os.getenv(
    "NLSQL_CATALOG_GRAPH_FALLBACK_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}

# Dashboard widget SQL: prefer MetaKB catalog-direct before nlsql graph.
DASHBOARD_CATALOG_DIRECT_ENABLED = os.getenv(
    "DASHBOARD_CATALOG_DIRECT_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}

# Report SQL modification: prefer MetaKB catalog-direct before nlsql graph.
REPORT_CATALOG_DIRECT_ENABLED = os.getenv(
    "REPORT_CATALOG_DIRECT_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}

SIMPLE_NLSQL_JOIN_POLICY = os.getenv("SIMPLE_NLSQL_JOIN_POLICY", "strict").strip() or "strict"

SIMPLE_NLSQL_LIVE_FALLBACK = os.getenv(
    "SIMPLE_NLSQL_LIVE_FALLBACK", "false"
).strip().lower() in {"1", "true", "yes", "on"}

SIMPLE_NLSQL_METAKB_BOOTSTRAP_SEARCH_COUNT = int(
    os.getenv("SIMPLE_NLSQL_METAKB_BOOTSTRAP_SEARCH_COUNT", "8")
)
SIMPLE_NLSQL_METAKB_BOOTSTRAP_READ_COUNT = int(
    os.getenv("SIMPLE_NLSQL_METAKB_BOOTSTRAP_READ_COUNT", "4")
)

SIMPLE_NLSQL_STREAM_REASONING = os.getenv(
    "SIMPLE_NLSQL_STREAM_REASONING", "false"
).strip().lower() in {"1", "true", "yes", "on"}

GRAPH_RECURSION_LIMIT = int(os.getenv("SIMPLE_NLSQL_GRAPH_RECURSION_LIMIT", "50"))

SIMPLE_NLSQL_AGENT_LOG = os.getenv("SIMPLE_NLSQL_AGENT_LOG", "false").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}

DEFAULT_AGENT_LOG_PATH = BACKEND_ROOT / "simple-nlsql-agent_logs.txt"
SIMPLE_NLSQL_AGENT_LOG_PATH = Path(
    os.getenv("SIMPLE_NLSQL_AGENT_LOG_PATH", str(DEFAULT_AGENT_LOG_PATH))
).expanduser()

SIMPLE_NLSQL_FLOW_LOG = os.getenv("SIMPLE_NLSQL_FLOW_LOG", "false").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}

MAVENERP_FIXTURE_PATH = (
    BACKEND_ROOT / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
)
