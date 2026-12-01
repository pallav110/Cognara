"""Shared analyze sync context."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

from metakb.drivers.base import MetaKBDriver
from metakb.sync.counters import AnalyzeSyncCounters
from models import Connection, MetaKBDatabase, MetaKBSyncRun


HeartbeatCallback = Callable[[], Coroutine[Any, Any, None]]
WorkCommitCallback = Callable[[], Coroutine[Any, Any, None]]


@dataclass
class AnalyzeSyncContext:
    connection: Connection
    catalog: MetaKBDatabase
    run: MetaKBSyncRun
    generation: int
    driver: MetaKBDriver
    pool_info: dict[str, Any]
    schema_filter: str | None
    counters: AnalyzeSyncCounters = field(default_factory=AnalyzeSyncCounters)
    on_heartbeat: HeartbeatCallback | None = None
    on_work_commit: WorkCommitCallback | None = None
    refingerprint: bool = False

    @property
    def connection_id(self) -> int:
        return int(self.connection.id)

    @property
    def database_id(self) -> int:
        return int(self.catalog.id)
