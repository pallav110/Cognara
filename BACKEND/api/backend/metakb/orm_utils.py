"""ORM helpers safe across async session commits."""

from __future__ import annotations

from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session
from sqlalchemy.orm.attributes import set_committed_value


def stable_orm_pk(instance: object) -> int:
    """Return an ORM row primary key without lazy-loading expired attributes."""
    try:
        state = sa_inspect(instance)
    except NoInspectionAvailable:
        pk = getattr(instance, "id", None)
        if pk is not None:
            return int(pk)
        raise TypeError(f"Cannot resolve primary key for {type(instance).__name__}") from None

    identity = state.identity
    if identity is not None:
        return int(identity[0])
    pk = state.dict.get("id")
    if pk is not None:
        return int(pk)
    raise TypeError(f"Cannot resolve primary key for {type(instance).__name__}")


def _resolve_sync_session(db: Any) -> Any:
    if hasattr(db, "sync_session"):
        return db.sync_session
    if hasattr(db, "sync"):
        return db.sync
    return db


def sync_in_memory_orm_attrs(
    db: AsyncSession | None,
    instance: object,
    **attrs: Any,
) -> None:
    """Set in-memory ORM attributes without scheduling them for ``db.flush()``."""
    if not attrs:
        return
    attached = object_session(instance) if hasattr(instance, "__mapper__") else None
    sync_db = _resolve_sync_session(db) if db is not None else None

    for key, value in attrs.items():
        if attached is not None and sync_db is not None and attached is sync_db:
            set_committed_value(instance, key, value)
        else:
            setattr(instance, key, value)
