"""MetaKB API schemas."""

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class MetaKBSyncRunSummary(BaseModel):
    run_key: Optional[str] = None
    status: Optional[str] = None
    requested_mode: Optional[str] = None
    current_phase: Optional[str] = None
    generation: Optional[int] = None
    attempt: Optional[int] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error_code: Optional[str] = None
    error_safe: Optional[str] = None


class MetaKBFieldValuesResponse(BaseModel):
    field_id: int
    values: list[Any] = Field(default_factory=list)
    has_more_values: bool = False
    from_cache: bool = False
    warehouse_fetched: bool = False


class MetaKBScheduleUpdateRequest(BaseModel):
    metadata_schedule_cron: Optional[str] = Field(
        default=None,
        description="Daily cron (minute hour * * *), e.g. '0 14 * * *'",
    )
    field_values_schedule_cron: Optional[str] = Field(
        default=None,
        description="Daily cron (minute hour * * *), e.g. '30 4 * * *'",
    )
    is_full_sync: Optional[bool] = Field(
        default=None,
        description="When true, new connection syncs include sensitivity and FieldValues phases",
    )
    agent_eager_values: Optional[bool] = Field(
        default=None,
        description="When true, full sync eagerly creates eligible FieldValues",
    )


class MetaKBScheduleResponse(BaseModel):
    connection_id: int
    catalog_id: Optional[int] = None
    metadata_schedule_cron: Optional[str] = None
    field_values_schedule_cron: Optional[str] = None
    next_metadata_sync_at: Optional[datetime] = None
    next_field_values_sync_at: Optional[datetime] = None
    is_full_sync: bool = False
    agent_eager_values: bool = False


class MetaKBManualSyncResponse(BaseModel):
    connection_id: int
    catalog_id: int
    requested_mode: str
    sync_trigger: str
    deduplicated: bool = False
    enqueued: bool = False
    sync_active: bool = False
    sync_pending: bool = False
    run: Optional[MetaKBSyncRunSummary] = None
    outbox_id: Optional[int] = None


class MetaKBStatusResponse(BaseModel):
    enabled: bool
    supported: bool
    connection_id: int
    company_code: Optional[str] = None
    catalog_id: Optional[int] = None
    engine: Optional[str] = None
    initial_sync_status: Optional[str] = None
    current_generation: int = 0
    completed_generation: int = 0
    is_active: bool = False
    is_full_sync: bool = False
    agent_eager_values: bool = False
    metadata_schedule_cron: Optional[str] = None
    field_values_schedule_cron: Optional[str] = None
    last_metadata_sync_at: Optional[datetime] = None
    last_analyze_at: Optional[datetime] = None
    last_field_values_sync_at: Optional[datetime] = None
    next_metadata_sync_at: Optional[datetime] = None
    next_field_values_sync_at: Optional[datetime] = None
    sync_active: bool = False
    sync_pending: bool = False
    # Structure for chat: governed KB publish + JEV Luna snapshot (UI ignores MetaKB catalog).
    metakb_structure_ready: bool = False  # legacy field; not used for structure sync UI
    jev_structure_ready: bool = False
    jev_snapshot_status: Optional[str] = None
    chat_structure_source: Optional[str] = None  # kb_chat | jev_luna | pending
    metakb_manual_sync_allowed: bool = False
    manual_sync_action: Optional[str] = None  # always schema_refresh for UI
    governed_kb_ready: bool = False
    structure_catalog_ready: bool = False
    structure_note: Optional[str] = None
    vector_kb_note: Optional[str] = None
    latest_run: Optional[MetaKBSyncRunSummary] = None
    counters: dict[str, Any] = Field(default_factory=dict)
    safe_error_code: Optional[str] = None
    safe_error_message: Optional[str] = None
