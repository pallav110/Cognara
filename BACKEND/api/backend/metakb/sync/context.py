"""Shared metadata sync context."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

from metakb.drivers.base import MetaKBDriver
from metakb.sync.counters import MetadataSyncCounters
from models import Connection, MetaKBDatabase, MetaKBSyncRun


HeartbeatCallback = Callable[[], Coroutine[Any, Any, None]]
WorkCommitCallback = Callable[[], Coroutine[Any, Any, None]]


@dataclass
class MetadataSyncContext:
    connection: Connection
    catalog: MetaKBDatabase
    run: MetaKBSyncRun
    generation: int
    driver: MetaKBDriver
    pool_info: dict[str, Any]
    schema_filter: str | None
    counters: MetadataSyncCounters = field(default_factory=MetadataSyncCounters)
    on_heartbeat: HeartbeatCallback | None = None
    on_work_commit: WorkCommitCallback | None = None
    defer_generation_publication: bool = False
    _connection_id: int = field(init=False)
    _database_id: int = field(init=False)
    _run_id: int = field(init=False)

    def __post_init__(self) -> None:
        from metakb.orm_utils import stable_orm_pk

        self._connection_id = stable_orm_pk(self.connection)
        self._database_id = stable_orm_pk(self.catalog)
        self._run_id = stable_orm_pk(self.run)

    @property
    def connection_id(self) -> int:
        return self._connection_id

    @property
    def database_id(self) -> int:
        return self._database_id

    @property
    def run_id(self) -> int:
        return self._run_id
