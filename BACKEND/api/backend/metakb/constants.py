"""MetaKB shared constants."""

from enum import Enum


METAKB_SUPPORTED_ENGINES = frozenset({"postgresql", "mysql", "mongodb"})

# MongoDB catalog sampling (Metabase-style head/tail inference).
MONGO_SAMPLE_DOCS_PER_SIDE = 50
MONGO_MAX_LEAF_FIELDS_PER_COLLECTION = 2_000
MONGO_MAX_NESTING_DEPTH = 8
MONGO_SYSTEM_COLLECTION_PREFIXES = ("system.",)


class MetaKBEventType(str, Enum):
    CONNECTION_CREATED = "metakb.connection_created"
    CONNECTION_VISIBILITY_CHANGED = "metakb.connection_visibility_changed"
    CONNECTION_CREDENTIALS_CHANGED = "metakb.connection_credentials_changed"
    CONNECTION_SCHEDULE_CHANGED = "metakb.connection_schedule_changed"
    CONNECTION_RECONNECTED = "metakb.connection_reconnected"
    CONNECTION_PAUSED = "metakb.connection_paused"
    CONNECTION_DELETED = "metakb.connection_deleted"
    SCHEDULED_SYNC = "metakb.scheduled_sync"
    MANUAL_SYNC = "metakb.manual_sync"
    RUN_RECOVERY = "metakb.run_recovery"


class MetaKBOutboxStatus(str, Enum):
    PENDING = "pending"
    CLAIMED = "claimed"
    PROCESSED = "processed"
    FAILED = "failed"


class MetaKBSyncRunStatus(str, Enum):
    PENDING = "pending"
    CLAIMED = "claimed"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"


class MetaKBInitialSyncStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETE = "complete"
    ABORTED = "aborted"


class MetaKBSyncPhase(str, Enum):
    PROBE = "probe"
    METADATA = "metadata"
    ANALYZE = "analyze"
    SENSITIVITY = "sensitivity"
    FIELD_VALUES = "field_values"


class MetaKBSyncMode(str, Enum):
    PROBE = "probe"
    METADATA = "metadata"
    METADATA_ANALYZE = "metadata_analyze"
    FIELD_VALUES = "field_values"
    FULL = "full"


# Metabase parity constants (Section 5.4 of implementation guide).
MAX_SAMPLE_ROWS = 10_000
TEXT_TRUNCATION_LENGTH = 1_234
CATEGORY_DISTINCT_THRESHOLD = 30
NO_PREVIEW_AVERAGE_LENGTH_THRESHOLD = 50
DISTINCT_LIMIT = 1_000
FIELD_VALUES_TOTAL_LENGTH_LIMIT = 100_000
FIELD_VALUES_NOMINAL_ENTRY_LENGTH = 100
DISTINCT_BATCH_SIZE = 50
ACTIVE_FIELD_VALUES_CUTOFF_DAYS = 14
HLL_LG_K = 16
SYNC_MAX_FIELDS_PER_TABLE = 10_000
FINGERPRINT_MAX_FIELDS_PER_TABLE = 10_000
MAX_REFINGERPRINT_FIELD_COUNT = 1_000
LATEST_FINGERPRINT_VERSION = 6
FIELD_NAME_MAX_LENGTH = 254
FIELD_METADATA_BATCH_SIZE = 1000
TABLE_METADATA_BATCH_SIZE = 200
# MySQL bulk information_schema column streams can exceed server/net timeouts on large catalogs.
BULK_FIELD_ENUMERATION_MAX_TABLES = 50
ANALYZE_SAMPLE_ROW_CHUNK_SIZE = 100
