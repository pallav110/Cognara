"""
Application Settings and Configuration

All environment variables and constants are centralized here.
"""
import os
import re
from datetime import time
from dotenv import load_dotenv
from enum import Enum as PyEnum
from typing import Literal
from urllib.parse import quote, urlparse

ShadowMode = Literal["off", "shadow", "on"]

# Load environment variables
load_dotenv()


# =============================================================================
# Database Configuration (MySQL - Primary)
# =============================================================================
DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_NAME = os.getenv("DB_NAME")
DB_PASSWORD = os.getenv("DB_PASSWORD") or os.getenv("DB_PASS")
DB_PORT = int(os.getenv("DB_PORT", "3306"))

if not all([DB_HOST, DB_USER, DB_NAME, DB_PASSWORD]):
    raise ValueError(
        "Missing required database configuration. "
        "Please set DB_HOST, DB_USER, DB_NAME, and DB_PASSWORD in your .env file."
    )


# =============================================================================
# Analytics PostgreSQL Configuration (Destination)
# =============================================================================
PG_HOST = os.getenv("PG_HOST", "localhost")
PG_PORT = int(os.getenv("PG_PORT", "5432"))
PG_USER = os.getenv("PG_USER", "postgres")
PG_PASSWORD = os.getenv("PG_PASSWORD")
PG_DATABASE = os.getenv("PG_DATABASE", "analytics")


# =============================================================================
# Redis Configuration
# =============================================================================
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")


# =============================================================================
# JWT / Security Configuration
# =============================================================================
SECRET_KEY = os.getenv("SECRET_KEY") or os.getenv("ENCRYPTION_KEY")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 480
REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "14"))

if not SECRET_KEY:
    raise ValueError(
        "Missing SECRET_KEY (or ENCRYPTION_KEY) in environment variables. "
        "Please set SECRET_KEY in your .env file for JWT signing."
    )
if not ENCRYPTION_KEY:
    raise ValueError(
        "Missing ENCRYPTION_KEY in environment variables. "
        "Please set ENCRYPTION_KEY in your .env file for Fernet encryption."
    )


# =============================================================================
# Shopify Configuration
# =============================================================================
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:30036")
SHOPIFY_ALLOWED_TABLE_PREFIXES = ("dim_", "fct_")


def _normalize_workspace_environment(raw_value: str | None) -> str:
    normalized = (raw_value or "").strip().lower()
    if normalized in {"staging", "stage", "beta"}:
        return "staging"
    if normalized in {"production", "prod", "live"}:
        return "production"
    return "development"


def _detect_workspace_environment() -> str:
    explicit = (
        os.getenv("WORKSPACE_ENVIRONMENT")
        or os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
    )
    if explicit:
        return _normalize_workspace_environment(explicit)

    frontend_host = (urlparse(FRONTEND_URL).hostname or "").strip().lower()
    if frontend_host.endswith(".beta.spxbi.ai") or frontend_host == "beta.spxbi.ai":
        return "staging"
    if frontend_host.endswith(".spxbi.ai") or frontend_host == "spxbi.ai":
        return "production"
    return "development"


WORKSPACE_ENVIRONMENT = _detect_workspace_environment()
WORKSPACE_BASE_DOMAIN = os.getenv("WORKSPACE_BASE_DOMAIN", "spxbi.ai").strip().lower()
WORKSPACE_STAGING_SEGMENT = os.getenv("WORKSPACE_STAGING_SEGMENT", "beta").strip().lower()
WORKSPACE_RESERVED_SUBDOMAINS = tuple(
    value.strip().lower()
    for value in os.getenv("WORKSPACE_RESERVED_SUBDOMAINS", "demo").split(",")
    if value.strip()
)
WORKSPACE_LOGIN_PATH = os.getenv("WORKSPACE_LOGIN_PATH", "/login").strip() or "/login"
PLATFORM_WORKSPACE_DISPLAY_NAME = os.getenv("PLATFORM_WORKSPACE_DISPLAY_NAME", "ProactiveAI").strip() or "ProactiveAI"
PLATFORM_WORKSPACE_LOGO_URL = os.getenv("PLATFORM_WORKSPACE_LOGO_URL", "").strip() or None
PLATFORM_WORKSPACE_AVATAR_URL = os.getenv("PLATFORM_WORKSPACE_AVATAR_URL", "").strip() or None


def _build_workspace_cors_origin_regex() -> str:
    base_domain = re.escape(WORKSPACE_BASE_DOMAIN.strip().lower())
    staging_segment = re.escape(WORKSPACE_STAGING_SEGMENT.strip().lower())
    return rf"^https://(?:[a-z0-9-]+\.)?(?:{staging_segment}\.)?{base_domain}$"


WORKSPACE_CORS_ORIGIN_REGEX = _build_workspace_cors_origin_regex()

SUBDOMAIN_AUTH_ENFORCEMENT_ENABLED = os.getenv(
    "SUBDOMAIN_AUTH_ENFORCEMENT_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
SUBDOMAIN_AUTH_BYPASS_HOSTS = tuple(
    host.strip().lower()
    for host in os.getenv("SUBDOMAIN_AUTH_BYPASS_HOSTS", "localhost,127.0.0.1").split(",")
    if host.strip()
)
SUBDOMAIN_AUTH_BYPASS_SUFFIXES = tuple(
    suffix.strip().lower()
    for suffix in os.getenv("SUBDOMAIN_AUTH_BYPASS_SUFFIXES", ".devsparxit.com,.local").split(",")
    if suffix.strip()
)

# =============================================================================
# Qdrant Configuration
# =============================================================================
# Set QDRANT_URL and QDRANT_API_KEY for the hosted Qdrant instance.
QDRANT_URL = os.getenv("QDRANT_URL", "http://10.0.2.172:6333")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY") or None
QDRANT_MODE = os.getenv("QDRANT_MODE", "remote")
QDRANT_PATH = os.getenv("QDRANT_PATH", "qdrant_store")

# =============================================================================
# Embedding / Vector Configuration
# =============================================================================
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
DENSE_VECTOR_SIZE = int(os.getenv("DENSE_VECTOR_SIZE", "768"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "100"))


# =============================================================================
# DBT Configuration
# =============================================================================
DBT_SOURCE_DB = PG_USER


# =============================================================================
# Tres Proxy / Metadata Background Configuration
# =============================================================================
TRES_PROXY_SCHEMA_CACHE_SYNC_SECONDS = int(os.getenv("TRES_PROXY_SCHEMA_CACHE_SYNC_SECONDS", "30"))
TRES_PROXY_SCHEMA_CACHE_SYNC_MAX_INSTANCES = int(
    os.getenv("TRES_PROXY_SCHEMA_CACHE_SYNC_MAX_INSTANCES", "1")
)
CONNECTION_METADATA_CACHE_SYNC_SECONDS = int(
    os.getenv("CONNECTION_METADATA_CACHE_SYNC_SECONDS", "0")
)
CONNECTION_METADATA_CACHE_SYNC_MAX_INSTANCES = int(
    os.getenv(
        "CONNECTION_METADATA_CACHE_SYNC_MAX_INSTANCES",
        os.getenv("TRES_PROXY_SCHEMA_CACHE_SYNC_MAX_INSTANCES", "1"),
    )
)
CONNECTION_SCHEMA_REFRESH_SECONDS = int(
    os.getenv("CONNECTION_SCHEMA_REFRESH_SECONDS", "0")
)
CONNECTION_SCHEMA_REFRESH_MAX_INSTANCES = int(
    os.getenv("CONNECTION_SCHEMA_REFRESH_MAX_INSTANCES", "1")
)
AI_DEBUG_STDOUT = os.getenv("AI_DEBUG_STDOUT", "true").lower() in (
    "1",
    "true",
    "yes",
)
UNIVERSAL_CLARIFICATION_ENABLED = os.getenv(
    "UNIVERSAL_CLARIFICATION_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
NLSQL_FOLLOWUP_SHORTCUT_ENABLED = os.getenv(
    "NLSQL_FOLLOWUP_SHORTCUT_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
KB_HITL_LLM_RECOMMENDATIONS_ENABLED = os.getenv(
    "KB_HITL_LLM_RECOMMENDATIONS_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS = float(os.getenv(
    "KB_HITL_LLM_RECOMMENDATION_TIMEOUT_SECONDS",
    "25",
))
KB_HITL_LLM_ANSWER_NORMALIZE_ENABLED = os.getenv(
    "KB_HITL_LLM_ANSWER_NORMALIZE_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
KB_HITL_LLM_ANSWER_NORMALIZE_TIMEOUT_SECONDS = float(os.getenv(
    "KB_HITL_LLM_ANSWER_NORMALIZE_TIMEOUT_SECONDS",
    "25",
))
ENABLE_LEGACY_UNGOVERNED_KB_PIPELINE = os.getenv(
    "ENABLE_LEGACY_UNGOVERNED_KB_PIPELINE",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
ENABLE_VALUE_GROUNDING = os.getenv(
    "ENABLE_VALUE_GROUNDING",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
# Likelihood gap/mass table selection instead of soft-fill complexity caps (10/20/30).
# Set false to roll back to legacy caps.
ENABLE_LIKELIHOOD_GROUNDING = os.getenv(
    "ENABLE_LIKELIHOOD_GROUNDING",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
ENABLE_DUAL_PATH_GROUNDING = os.getenv(
    "ENABLE_DUAL_PATH_GROUNDING",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS = float(os.getenv(
    "NL_SQL_SCHEMA_INTROSPECTION_TIMEOUT_SECONDS",
    "5",
))
AI_MAX_ONBOARDING_CONTEXT_CHARS = int(os.getenv("AI_MAX_ONBOARDING_CONTEXT_CHARS", "1800"))
AI_MAX_VECTOR_CONTEXT_CHARS = int(os.getenv("AI_MAX_VECTOR_CONTEXT_CHARS", "12000"))
# Final Review GET: optional server-side wait before 202 (0 = return 202 immediately; client polls).
KB_FINAL_REVIEW_GET_WAIT_SECONDS = float(os.getenv("KB_FINAL_REVIEW_GET_WAIT_SECONDS", "0"))
KB_FINAL_REVIEW_GET_POLL_INTERVAL_SECONDS = float(
    os.getenv("KB_FINAL_REVIEW_GET_POLL_INTERVAL_SECONDS", "0.75")
)
KB_HITL_ANSWER_ASYNC_ENABLED = os.getenv(
    "KB_HITL_ANSWER_ASYNC_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
KB_FINAL_REVIEW_SUBMIT_ASYNC_ENABLED = os.getenv(
    "KB_FINAL_REVIEW_SUBMIT_ASYNC_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
# §13 Final review queue: ``all`` (legacy) | ``material`` (omit low-impact column rows).
KB_FINAL_REVIEW_SURFACE_MODE = os.getenv("KB_FINAL_REVIEW_SURFACE_MODE", "all").strip().lower()
# Human final-review snapshot: ``all`` | ``material`` | ``essential`` (default — high-impact only).
# Relationships are always included when they pass structural gates (not filtered by essential).
KB_FINAL_REVIEW_HUMAN_QUEUE_MODE = os.getenv("KB_FINAL_REVIEW_HUMAN_QUEUE_MODE", "essential").strip().lower()
# UI batch size for GET /review (0 = return full snapshot unless auto-batch applies).
KB_FINAL_REVIEW_BATCH_SIZE = int(os.getenv("KB_FINAL_REVIEW_BATCH_SIZE", "0"))
KB_FINAL_REVIEW_BATCH_POLICY = os.getenv("KB_FINAL_REVIEW_BATCH_POLICY", "impact_first").strip().lower()
# When KB_FINAL_REVIEW_BATCH_SIZE is 0, auto-paginate large snapshots on GET /review.
KB_FINAL_REVIEW_AUTO_BATCH_THRESHOLD = int(os.getenv("KB_FINAL_REVIEW_AUTO_BATCH_THRESHOLD", "500"))
KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE = int(os.getenv("KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE", "150"))
# ``single_phase`` (default): build + inline display rewrite before snapshot ready.
# ``two_phase``: persist deterministic snapshot ready, then background display rewrite.
KB_FINAL_REVIEW_SNAPSHOT_MODE = os.getenv("KB_FINAL_REVIEW_SNAPSHOT_MODE", "single_phase").strip().lower()
KB_FINAL_REVIEW_DISPLAY_REWRITE_ENABLED = os.getenv(
    "KB_FINAL_REVIEW_DISPLAY_REWRITE_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
KB_FINAL_REVIEW_BUILD_STALE_SECONDS = float(
    os.getenv("KB_FINAL_REVIEW_BUILD_STALE_SECONDS", "1200")
)
KB_FINAL_REVIEW_ASYNC_SUBMIT_REDIS_THRESHOLD = int(
    os.getenv("KB_FINAL_REVIEW_ASYNC_SUBMIT_REDIS_THRESHOLD", "500")
)
KB_FINAL_REVIEW_SUBMIT_REDIS_TTL_SECONDS = int(
    os.getenv("KB_FINAL_REVIEW_SUBMIT_REDIS_TTL_SECONDS", "86400")
)
# When false, GET /review skips live record_key set comparison (faster; submit still validates).
KB_FINAL_REVIEW_GET_LIVE_STALE_CHECK = os.getenv(
    "KB_FINAL_REVIEW_GET_LIVE_STALE_CHECK",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
# When false (default), submit trusts snapshot_built_at + persisted snapshot items and skips
# live build_review_items() key-set comparison (large-run submit speedup).
KB_FINAL_REVIEW_SUBMIT_LIVE_KEY_CHECK = os.getenv(
    "KB_FINAL_REVIEW_SUBMIT_LIVE_KEY_CHECK",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
# Skip expensive contract_audit logging on large final-review submits (worker time).
KB_FINAL_REVIEW_SUBMIT_SKIP_CONTRACT_AUDIT = os.getenv(
    "KB_FINAL_REVIEW_SUBMIT_SKIP_CONTRACT_AUDIT",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
KB_FINAL_REVIEW_SUBMIT_CONTRACT_AUDIT_MAX_ROWS = int(
    os.getenv("KB_FINAL_REVIEW_SUBMIT_CONTRACT_AUDIT_MAX_ROWS", "800")
)
# Optional KB snippet injection into Mongo planner (fail-open; never gates MetaKB/chat).
MONGO_KB_CONTEXT_ENABLED = os.getenv(
    "MONGO_KB_CONTEXT_ENABLED", "true"
).strip().lower() in ("1", "true", "yes", "on")
MONGO_KB_CONTEXT_MAX_CHARS = int(os.getenv("MONGO_KB_CONTEXT_MAX_CHARS", "4000"))
AI_MAX_COMPANY_CONTEXT_CHARS = int(os.getenv("AI_MAX_COMPANY_CONTEXT_CHARS", "15000"))
AI_VECTOR_CONTEXT_TOP_K = int(os.getenv("AI_VECTOR_CONTEXT_TOP_K", "10"))
AI_MAX_TABLE_LIST_PREVIEW = int(os.getenv("AI_MAX_TABLE_LIST_PREVIEW", "80"))
AI_MAX_TABLE_SEARCH_RESULTS = int(os.getenv("AI_MAX_TABLE_SEARCH_RESULTS", "24"))
AI_MAX_SCHEMA_TABLES_PER_CALL = int(os.getenv("AI_MAX_SCHEMA_TABLES_PER_CALL", "8"))
FILE_PARSER_VERSION = os.getenv("FILE_PARSER_VERSION", "2026.04.03.v2").strip()
FILE_QUERY_TIMEOUT_SECONDS = int(os.getenv("FILE_QUERY_TIMEOUT_SECONDS", "15"))
FILE_QUERY_MEMORY_LIMIT_MB = int(os.getenv("FILE_QUERY_MEMORY_LIMIT_MB", "256"))
FILE_QUERY_MAX_ROWS = int(os.getenv("FILE_QUERY_MAX_ROWS", "1000"))
FILE_PARSE_MAX_ATTEMPTS = int(os.getenv("FILE_PARSE_MAX_ATTEMPTS", "2"))
FILE_PARSE_REFRESH_STALE_MINUTES = int(os.getenv("FILE_PARSE_REFRESH_STALE_MINUTES", "60"))

# Customer Postgres/MySQL statement timeout (our pooled sessions only).
# One base for both dialects; complexity tiers = base * multiplier.
CUSTOMER_QUERY_TIMEOUT_SECONDS = int(
    os.getenv("CUSTOMER_QUERY_TIMEOUT_SECONDS", "6")
)
CUSTOMER_QUERY_TIMEOUT_MEDIUM_MULTIPLIER = float(
    os.getenv("CUSTOMER_QUERY_TIMEOUT_MEDIUM_MULTIPLIER", "2")
)
CUSTOMER_QUERY_TIMEOUT_COMPLEX_MULTIPLIER = float(
    os.getenv("CUSTOMER_QUERY_TIMEOUT_COMPLEX_MULTIPLIER", "5")
)

# Spice.ai federation runtime (connection-group SQL execution).
# Off by default — multi-hop keyed fetch remains the fallback path.
SPICE_ENABLED = os.getenv("SPICE_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
SPICE_URL = os.getenv("SPICE_URL", "http://127.0.0.1:8090").rstrip("/")
SPICE_SQL_PATH = os.getenv("SPICE_SQL_PATH", "/v1/sql")
SPICE_TIMEOUT_SECONDS = float(os.getenv("SPICE_TIMEOUT_SECONDS", "60"))
# Optional directory to write generated spicepod.yaml for the Spice container.
SPICE_SPICEPOD_DIR = os.getenv("SPICE_SPICEPOD_DIR", "").strip()
# Rewrite connection hosts when emitting spicepod. Spice runs in Docker, so
# localhost/127.0.0.1 on a connection means the host, not the Spice container.
# Format: src:dst,src:dst
SPICE_CONNECTOR_HOST_MAP = os.getenv(
    "SPICE_CONNECTOR_HOST_MAP",
    "127.0.0.1:host.docker.internal,localhost:host.docker.internal",
).strip()


# =============================================================================
# Background Job Queue Configuration
# =============================================================================
JOB_EXECUTION_BACKEND = os.getenv("JOB_EXECUTION_BACKEND", "inline").strip().lower()
JOB_QUEUE_REDIS_DB = int(os.getenv("JOB_QUEUE_REDIS_DB", "1"))
JOB_QUEUE_BROKER = os.getenv("JOB_QUEUE_BROKER", "rabbitmq").strip().lower()
RABBITMQ_HOST = os.getenv("RABBITMQ_HOST", "rabbitmq")
RABBITMQ_PORT = int(os.getenv("RABBITMQ_PORT", "5672"))
RABBITMQ_USER = os.getenv("RABBITMQ_USER", "spxbiai")
RABBITMQ_PASSWORD = os.getenv("RABBITMQ_PASSWORD", "spxbiai_password")
RABBITMQ_VHOST = os.getenv("RABBITMQ_VHOST", "/")
CELERY_WORKER_CONCURRENCY = int(os.getenv("CELERY_WORKER_CONCURRENCY", "4"))
CELERY_TASK_TIME_LIMIT_SECONDS = int(os.getenv("CELERY_TASK_TIME_LIMIT_SECONDS", "3600"))
CELERY_TASK_SOFT_TIME_LIMIT_SECONDS = int(
    os.getenv("CELERY_TASK_SOFT_TIME_LIMIT_SECONDS", "3300")
)
KB_RUN_RECOVERY_INTERVAL_SECONDS = max(
    30,
    int(os.getenv("KB_RUN_RECOVERY_INTERVAL_SECONDS", "60")),
)
KB_RUN_QUEUE_REDISPATCH_SECONDS = max(
    60,
    int(os.getenv("KB_RUN_QUEUE_REDISPATCH_SECONDS", "180")),
)
KB_RUN_MAX_RECOVERY_AGE_SECONDS = max(
    3600,
    int(os.getenv("KB_RUN_MAX_RECOVERY_AGE_SECONDS", "86400")),
)
KB_RUN_MAX_RETRY_ATTEMPTS = max(
    1,
    int(os.getenv("KB_RUN_MAX_RETRY_ATTEMPTS", "3")),
)
KB_RUN_SEGMENT_A_LEASE_SECONDS = max(
    120,
    int(os.getenv("KB_RUN_SEGMENT_A_LEASE_SECONDS", "180")),
)
KB_RUN_SEGMENT_B1_LEASE_SECONDS = max(
    120,
    int(os.getenv("KB_RUN_SEGMENT_B1_LEASE_SECONDS", "180")),
)
KB_RUN_SEGMENT_B2_LEASE_SECONDS = max(
    120,
    int(os.getenv("KB_RUN_SEGMENT_B2_LEASE_SECONDS", "180")),
)
KB_RUN_PUBLISH_LEASE_SECONDS = max(
    120,
    int(os.getenv("KB_RUN_PUBLISH_LEASE_SECONDS", "180")),
)
KB_RUN_HEARTBEAT_SECONDS = max(10, int(os.getenv("KB_RUN_HEARTBEAT_SECONDS", "30")))
KB_PREFLIGHT_TIMEOUT_SECONDS = max(
    5, int(os.getenv("KB_PREFLIGHT_TIMEOUT_SECONDS", "120"))
)
KB_PREFLIGHT_TTL_SECONDS = max(
    60, int(os.getenv("KB_PREFLIGHT_TTL_SECONDS", "900"))
)
KB_CATEGORICAL_PROFILE_CONCURRENCY = max(
    1, int(os.getenv("KB_CATEGORICAL_PROFILE_CONCURRENCY", "4"))
)
KB_STAGE4_BATCH_SIZE = max(1, int(os.getenv("KB_STAGE4_BATCH_SIZE", "25")))
KB_STAGE4_BATCH_CONCURRENCY = max(
    1, int(os.getenv("KB_STAGE4_BATCH_CONCURRENCY", "5"))
)
KB_AGENT3D_CHUNK_CONCURRENCY = max(
    1, int(os.getenv("KB_AGENT3D_CHUNK_CONCURRENCY", "4"))
)
# When false (default), Agent 3C does not add LLM join candidates; 3B Pattern 1/3 only.
KB_AGENT3_LLM_JOIN_INFERENCE = os.getenv(
    "KB_AGENT3_LLM_JOIN_INFERENCE", ""
).lower() in ("1", "true", "yes")
KB_PROFILE_CONCURRENCY = max(1, int(os.getenv("KB_PROFILE_CONCURRENCY", "12")))
KB_PROFILE_LARGE_CATALOG_THRESHOLD = max(
    1, int(os.getenv("KB_PROFILE_LARGE_CATALOG_THRESHOLD", "100"))
)
KB_PROFILE_WIDE_TABLE_COLUMN_THRESHOLD = max(
    10, int(os.getenv("KB_PROFILE_WIDE_TABLE_COLUMN_THRESHOLD", "50"))
)
KB_RELATIONSHIP_EVIDENCE_CONCURRENCY = max(
    1, int(os.getenv("KB_RELATIONSHIP_EVIDENCE_CONCURRENCY", "8"))
)
KB_RELATIONSHIP_EVIDENCE_TIMEOUT_BASE = max(
    60, int(os.getenv("KB_RELATIONSHIP_EVIDENCE_TIMEOUT_BASE", "60"))
)
KB_PROFILE_CACHE_ENABLED = os.getenv("KB_PROFILE_CACHE_ENABLED", "true").strip().lower() in (
    "1",
    "true",
)
KB_PROFILE_CACHE_TTL_SECONDS = max(
    300, int(os.getenv("KB_PROFILE_CACHE_TTL_SECONDS", "86400"))
)
KB_B1_AGENT_CACHE_ENABLED = os.getenv("KB_B1_AGENT_CACHE_ENABLED", "true").strip().lower() in (
    "1",
    "true",
)
KB_B1_AGENT_CACHE_TTL_SECONDS = max(
    300, int(os.getenv("KB_B1_AGENT_CACHE_TTL_SECONDS", "604800"))
)
KB_B1_RELATIONSHIP_CONTEXT_MAX = max(
    50, int(os.getenv("KB_B1_RELATIONSHIP_CONTEXT_MAX", "500"))
)
KB_CATEGORICAL_PROFILE_TIMEOUT_SECONDS = max(
    1.0, float(os.getenv("KB_CATEGORICAL_PROFILE_TIMEOUT_SECONDS", "10"))
)
KB_CATEGORICAL_PROFILE_SAMPLE_LIMIT = max(
    10, int(os.getenv("KB_CATEGORICAL_PROFILE_SAMPLE_LIMIT", "100"))
)

# MetaKB warehouse catalog ingestion (Phase 1+)
METAKB_ENABLED = os.getenv("METAKB_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
METAKB_FULL_SYNC_ON_CONNECT_DEFAULT = os.getenv(
    "METAKB_FULL_SYNC_ON_CONNECT_DEFAULT",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
METAKB_AGENT_EAGER_VALUES_DEFAULT = os.getenv(
    "METAKB_AGENT_EAGER_VALUES_DEFAULT",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
METAKB_DATA_SENSITIVITY_ENABLED = os.getenv(
    "METAKB_DATA_SENSITIVITY_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
METAKB_SYNC_TIME_LIMIT_SECONDS = max(
    60,
    int(os.getenv("METAKB_SYNC_TIME_LIMIT_SECONDS", "3600")),
)
METAKB_SYNC_SOFT_TIME_LIMIT_SECONDS = max(
    30,
    int(os.getenv("METAKB_SYNC_SOFT_TIME_LIMIT_SECONDS", "3300")),
)
METAKB_LOCK_LEASE_SECONDS = max(
    30,
    int(os.getenv("METAKB_LOCK_LEASE_SECONDS", "120")),
)
METAKB_LOCK_HEARTBEAT_SECONDS = max(
    10,
    int(os.getenv("METAKB_LOCK_HEARTBEAT_SECONDS", "30")),
)
METAKB_RUN_RECOVERY_SECONDS = max(
    60,
    int(os.getenv("METAKB_RUN_RECOVERY_SECONDS", "300")),
)
METAKB_EVENT_BATCH_SIZE = max(
    1,
    int(os.getenv("METAKB_EVENT_BATCH_SIZE", "50")),
)
METAKB_OUTBOX_STALE_CLAIM_MINUTES = max(
    1,
    int(os.getenv("METAKB_OUTBOX_STALE_CLAIM_MINUTES", "2")),
)
METAKB_DUE_RUN_BATCH_SIZE = max(
    1,
    int(os.getenv("METAKB_DUE_RUN_BATCH_SIZE", "25")),
)
METAKB_SYNC_INTERVAL_DAYS = max(
    1,
    int(os.getenv("METAKB_SYNC_INTERVAL_DAYS", "7")),
)
METAKB_STEP_LOG_ENABLED = os.getenv("METAKB_STEP_LOG_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
METAKB_STEP_LOG_FILE = os.getenv("METAKB_STEP_LOG_FILE", "metakb_logs.txt").strip()
CHART_REFRESH_SCHEDULER_ENABLED = os.getenv(
    "CHART_REFRESH_SCHEDULER_ENABLED",
    "true",
).strip().lower() in ("1", "true", "yes", "on")
CHART_REFRESH_SCHEDULER_SECONDS = max(
    15,
    int(os.getenv("CHART_REFRESH_SCHEDULER_SECONDS", "60")),
)
CHART_REFRESH_DISPATCH_LOCK_SECONDS = max(
    CELERY_TASK_TIME_LIMIT_SECONDS + 300,
    int(os.getenv("CHART_REFRESH_DISPATCH_LOCK_SECONDS", "3900")),
)
CHART_REFRESH_FAST_LANE_INTERVAL_SECONDS = max(
    CHART_REFRESH_SCHEDULER_SECONDS,
    int(os.getenv("CHART_REFRESH_FAST_LANE_INTERVAL_SECONDS", "60")),
)
CHART_REFRESH_MISFIRE_GRACE_SECONDS = max(
    5,
    int(os.getenv("CHART_REFRESH_MISFIRE_GRACE_SECONDS", "30")),
)
CHART_REFRESH_PROBE_MAX_PER_TICK = max(
    1,
    int(os.getenv("CHART_REFRESH_PROBE_MAX_PER_TICK", "5")),
)
CHART_REFRESH_PROBE_CONCURRENCY = max(
    1,
    int(os.getenv("CHART_REFRESH_PROBE_CONCURRENCY", "3")),
)
# MVP backoff: failure 1 → 5m, failure 2 → 15m, failure 3+ → auto-pause.
CHART_REFRESH_BACKOFF_SECONDS = [
    max(60, int(x.strip()))
    for x in os.getenv("CHART_REFRESH_BACKOFF_SECONDS", "300,900").split(",")
    if x.strip()
] or [300, 900]
CHART_REFRESH_AUTO_PAUSE_FAILURES = max(
    2,
    int(os.getenv("CHART_REFRESH_AUTO_PAUSE_FAILURES", "3")),
)
CHART_REFRESH_PROBE_LOCK_SECONDS = max(
    30,
    int(os.getenv("CHART_REFRESH_PROBE_LOCK_SECONDS", "120")),
)
CHART_REFRESH_PROXY_PROBE_TIMEOUT_SECONDS = max(
    2.0,
    float(os.getenv("CHART_REFRESH_PROXY_PROBE_TIMEOUT_SECONDS", "10")),
)
CHART_REFRESH_TASK_TIME_LIMIT_SECONDS = max(
    60,
    int(os.getenv("CHART_REFRESH_TASK_TIME_LIMIT_SECONDS", "600")),
)
CHART_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS = max(
    30,
    min(
        CHART_REFRESH_TASK_TIME_LIMIT_SECONDS - 30,
        int(os.getenv("CHART_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS", "540")),
    ),
)
REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS = max(
    60, int(os.getenv("REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS", "900"))
)
REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS = max(
    30,
    min(
        REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS - 30,
        int(os.getenv("REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS", "840")),
    ),
)
SCHEMA_REFRESH_TASK_TIME_LIMIT_SECONDS = max(
    60, int(os.getenv("SCHEMA_REFRESH_TASK_TIME_LIMIT_SECONDS", "1500"))
)
SCHEMA_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS = max(
    30,
    min(
        SCHEMA_REFRESH_TASK_TIME_LIMIT_SECONDS - 30,
        int(os.getenv("SCHEMA_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS", "1440")),
    ),
)


def _build_redis_url(*, db: int) -> str:
    """Build a Redis URL that safely supports passwords with special chars."""
    auth_segment = ""
    if REDIS_PASSWORD:
        auth_segment = f":{quote(REDIS_PASSWORD, safe='')}@"
    return f"redis://{auth_segment}{REDIS_HOST}:{REDIS_PORT}/{db}"


def _build_rabbitmq_url(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    vhost: str,
) -> str:
    safe_user = quote(username, safe="")
    safe_password = quote(password, safe="")
    safe_vhost = quote(vhost or "/", safe="")
    return f"amqp://{safe_user}:{safe_password}@{host}:{port}/{safe_vhost}"


def _default_job_broker_url() -> str:
    if JOB_QUEUE_BROKER == "redis":
        return _build_redis_url(db=JOB_QUEUE_REDIS_DB)
    return _build_rabbitmq_url(
        host=RABBITMQ_HOST,
        port=RABBITMQ_PORT,
        username=RABBITMQ_USER,
        password=RABBITMQ_PASSWORD,
        vhost=RABBITMQ_VHOST,
    )


CELERY_BROKER_URL = os.getenv(
    "CELERY_BROKER_URL",
    _default_job_broker_url(),
)
CELERY_RESULT_BACKEND = (os.getenv("CELERY_RESULT_BACKEND") or "").strip() or None


# =============================================================================
# Maven DB (mavenerp) Off-Hours Access Restriction
# =============================================================================
# Configure through environment variables; restart API, scheduler, and workers
# after changes so every process enforces the same access window.
_MAVEN_HH_MM_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def parse_maven_db_time(raw: str, setting_name: str) -> time:
    """Parse strict zero-padded HH:MM (00:00–23:59) for Maven cutoff/resume times."""
    text = (raw or "").strip()
    match = _MAVEN_HH_MM_PATTERN.match(text)
    if not match:
        raise ValueError(
            f"Invalid {setting_name}={raw!r}. Expected zero-padded HH:MM (00:00–23:59)."
        )
    return time(hour=int(match.group(1)), minute=int(match.group(2)))


MAVEN_DB_RESTRICTION_ENABLED = os.getenv(
    "MAVEN_DB_RESTRICTION_ENABLED",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
MAVEN_DB_CUTOFF_TIME = parse_maven_db_time(
    os.getenv("MAVEN_DB_CUTOFF_TIME", "15:30"),
    "MAVEN_DB_CUTOFF_TIME",
)
MAVEN_DB_RESUME_TIME = parse_maven_db_time(
    os.getenv("MAVEN_DB_RESUME_TIME", "00:00"),
    "MAVEN_DB_RESUME_TIME",
)
if MAVEN_DB_CUTOFF_TIME == MAVEN_DB_RESUME_TIME:
    raise ValueError(
        "MAVEN_DB_CUTOFF_TIME and MAVEN_DB_RESUME_TIME must differ. "
        f"Both are set to {MAVEN_DB_CUTOFF_TIME.strftime('%H:%M')}."
    )

MAVEN_DB_HOST = os.getenv("MAVEN_DB_HOST", "45.33.124.62").strip().lower()
MAVEN_DB_PORT = int(os.getenv("MAVEN_DB_PORT", "3306"))
MAVEN_DB_NAME = os.getenv("MAVEN_DB_NAME", "mavenerp").strip().lower()
MAVEN_DB_USER = os.getenv("MAVEN_DB_USER", "spxbi_table").strip().lower()


# =============================================================================
# Cache Configuration
# =============================================================================
# Cache TTL (Time To Live)
CACHE_TTL_SCHEMA = 7200               # 2 hours for schema info
CACHE_TTL_CHART_SUGGESTION = 3600     # 1 hour for chart suggestions
CACHE_TTL_TABLE_NAMES = 604800         # 1 week for table names list
CACHE_TTL_TABLE_SCHEMA = 604800        # 1 week for table schema info

# Jev API key is configured via superadmin runtime settings (JEV_API_KEY).
# Jev + Luna fallback pipeline thresholds (tuned on golden set; not compiler rules)
JEV_TABLE_SCORE_THRESHOLD = float(os.getenv("JEV_TABLE_SCORE_THRESHOLD", "0.35"))
JEV_TABLE_CAP = int(os.getenv("JEV_TABLE_CAP", "5"))
JEV_JOIN_SCORE_THRESHOLD = float(os.getenv("JEV_JOIN_SCORE_THRESHOLD", "0.40"))
JEV_TABLE_BATCH_SIZE = int(os.getenv("JEV_TABLE_BATCH_SIZE", "50"))
JEV_JOIN_BATCH_SIZE = int(os.getenv("JEV_JOIN_BATCH_SIZE", "30"))


def read_shadow_mode(env_var: str, default: str = "off") -> ShadowMode:
    """Resolve off | shadow | on from env, falling back to the settings default."""
    raw = os.getenv(env_var, default).strip().lower()
    if raw in {"on", "1", "true", "live"}:
        return "on"
    if raw == "shadow":
        return "shadow"
    return "off"


# Shadow-mode guardrail flags (env overrides these defaults).
# Edit the *_DEFAULT values here to enable without touching .env.
COLUMN_VALIDATOR_AST_VETO_DEFAULT = "on"
JEV_JOIN_DEFER_SELF_EDGES_DEFAULT = "on"
JEV_JOIN_CARD_TOPOLOGY_DEFAULT = "on"
JEV_JOIN_CONNECTIVITY_REPAIR_DEFAULT = "on"

# Cache key prefixes
CACHE_PREFIX_SCHEMA = "schema_cache:"
CACHE_PREFIX_CHART = "chart_cache:"
CACHE_PREFIX_TABLE_NAMES = "db_tables:"
CACHE_PREFIX_TABLE_SCHEMA = "db_table_schema:"
CACHE_PREFIX_TABLE_METADATA = "db_table_metadata:"
CACHE_TTL_TABLE_METADATA = 604800       # 1 week for persisted table metadata snapshot

# Alerting cache prefixes
CACHE_PREFIX_ALERT_CONFIG = "alert:config:"
CACHE_PREFIX_ALERT_STATUS = "alert:status:"
CACHE_PREFIX_ALERT_THROTTLE = "alert:last_notified:"
CACHE_PREFIX_WIDGET_VALUE = "widget:value:"
CACHE_PREFIX_ALERT_EMAIL_SENT = "alert:email_sent:"
REDIS_CHANNEL_ALERT_TRIGGER = "alert:trigger"


# =============================================================================
# Enums
# =============================================================================
class RefreshFrequency(str, PyEnum):
    """Dashboard/Widget refresh frequency options."""
    MANUAL = "manual"
    HOURLY = "60"
    EIGHT_HOURS = "480"
    DAILY = "1440"
    WEEKLY = "10080"


# =============================================================================
# Helper Functions
# =============================================================================
def _shopify_prefix_filter(column_name: str) -> str:
    """Generate SQL filter clause for Shopify table prefixes."""
    clauses: list[str] = []
    for prefix in SHOPIFY_ALLOWED_TABLE_PREFIXES:
        escaped_prefix = prefix.replace("_", "\\_")
        clauses.append(f"{column_name} LIKE '{escaped_prefix}%' ESCAPE '\\'")
    return "(" + " OR ".join(clauses) + ")"


def get_mysql_database_url() -> str:
    """Get async MySQL database URL."""
    return f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"


def get_postgres_dsn(schema_name: str = None) -> str:
    """Get PostgreSQL connection string."""
    base = f"postgresql://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/{PG_DATABASE}"
    if schema_name:
        return f"{base}?options=-c%20search_path%3D{schema_name}"
    return base
