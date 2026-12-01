"""Persisted MetaKB schedule cron helpers.

Phase 0 contract: each catalog gets randomized daily crons once at creation.
Crons are stored on ``metakb_databases`` and must not be re-randomized on restart.

The persisted cron defines the time-of-day anchor. ``METAKB_SYNC_INTERVAL_DAYS``
(default 7) controls how far ``advance_*_due_at`` pushes the next run after a
scheduled sync is claimed (daily when set to 1).
"""

from __future__ import annotations

import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from metakb.settings import METAKB_SYNC_INTERVAL_DAYS

_DAILY_CRON_RE = re.compile(
    r"^(?P<minute>\d{1,2})\s+(?P<hour>\d{1,2})\s+\*\s+\*\s+\*$"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def build_daily_cron(*, hour: int, minute: int = 0) -> str:
    """Build a persisted daily cron (minute hour * * *)."""
    if not 0 <= hour <= 23:
        raise ValueError("hour must be 0-23")
    if not 0 <= minute <= 59:
        raise ValueError("minute must be 0-59")
    return f"{minute} {hour} * * *"


def generate_random_daily_cron(*, hour: int | None = None, minute: int = 0) -> str:
    """Generate a daily cron with hour in 1-23 unless explicitly provided."""
    chosen_hour = hour if hour is not None else random.randint(1, 23)
    return build_daily_cron(hour=chosen_hour, minute=minute)


def generate_catalog_schedule_crons(
    *,
    metadata_hour: int | None = None,
    field_values_hour: int | None = None,
) -> tuple[str, str]:
    """Return (metadata_schedule_cron, field_values_schedule_cron).

    FieldValues hour is offset from metadata when possible (Phase 0 §6).
    """
    meta_hour = metadata_hour if metadata_hour is not None else random.randint(1, 23)
    if field_values_hour is not None:
        fv_hour = field_values_hour
    else:
        offset = random.randint(1, 11)
        fv_hour = (meta_hour + offset) % 24
        if fv_hour == 0:
            fv_hour = (meta_hour + 12) % 24 or 12
    return (
        build_daily_cron(hour=meta_hour),
        build_daily_cron(hour=fv_hour),
    )


def parse_daily_cron(cron: str) -> tuple[int, int]:
    """Parse minute and hour from a daily cron expression."""
    match = _DAILY_CRON_RE.match(str(cron or "").strip())
    if match is None:
        raise ValueError(f"unsupported MetaKB daily cron: {cron!r}")
    minute = int(match.group("minute"))
    hour = int(match.group("hour"))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"invalid MetaKB daily cron: {cron!r}")
    return minute, hour


def compute_next_sync_at(cron: str, *, after: datetime | None = None) -> datetime:
    """Return the next daily run strictly after ``after`` for a persisted cron."""
    minute, hour = parse_daily_cron(cron)
    now = after or _utcnow()
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def apply_sync_interval(next_daily: datetime) -> datetime:
    """Expand a next daily slot to the configured sync interval."""
    interval_days = max(1, int(METAKB_SYNC_INTERVAL_DAYS))
    if interval_days <= 1:
        return next_daily
    return next_daily + timedelta(days=interval_days - 1)


def advance_next_sync_at(cron: str, *, after: datetime | None = None) -> datetime:
    """Return the next scheduled sync time after a due run is claimed."""
    return apply_sync_interval(compute_next_sync_at(cron, after=after))


def initial_schedule_timestamps(
    metadata_cron: str,
    field_values_cron: str,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Compute first due timestamps from persisted crons."""
    anchor = now or _utcnow()
    return (
        compute_next_sync_at(metadata_cron, after=anchor),
        compute_next_sync_at(field_values_cron, after=anchor),
    )


def ensure_catalog_schedule_fields(catalog: Any) -> bool:
    """Backfill missing persisted crons on an existing catalog row.

    Returns True when any field was populated.
    """
    changed = False
    metadata_cron = getattr(catalog, "metadata_schedule_cron", None)
    field_values_cron = getattr(catalog, "field_values_schedule_cron", None)

    if not metadata_cron or not field_values_cron:
        generated_meta, generated_fv = generate_catalog_schedule_crons()
        if not metadata_cron:
            catalog.metadata_schedule_cron = generated_meta
            metadata_cron = generated_meta
            changed = True
        if not field_values_cron:
            catalog.field_values_schedule_cron = generated_fv
            field_values_cron = generated_fv
            changed = True

    if getattr(catalog, "next_metadata_sync_at", None) is None and metadata_cron:
        catalog.next_metadata_sync_at = compute_next_sync_at(metadata_cron)
        changed = True
    if getattr(catalog, "next_field_values_sync_at", None) is None and field_values_cron:
        catalog.next_field_values_sync_at = compute_next_sync_at(field_values_cron)
        changed = True
    return changed


def advance_metadata_due_at(catalog: Any, *, now: datetime | None = None) -> datetime:
    """Advance metadata due timestamp using the catalog's persisted cron."""
    cron = getattr(catalog, "metadata_schedule_cron", None)
    if not cron:
        cron, _ = generate_catalog_schedule_crons()
        catalog.metadata_schedule_cron = cron
    return advance_next_sync_at(str(cron), after=now or _utcnow())


def advance_field_values_due_at(catalog: Any, *, now: datetime | None = None) -> datetime:
    """Advance FieldValues due timestamp using the catalog's persisted cron."""
    cron = getattr(catalog, "field_values_schedule_cron", None)
    if not cron:
        _, cron = generate_catalog_schedule_crons()
        catalog.field_values_schedule_cron = cron
    return advance_next_sync_at(str(cron), after=now or _utcnow())


def recompute_catalog_schedule_due_times(
    catalog: Any,
    *,
    now: datetime | None = None,
) -> None:
    """Recompute ``next_*_sync_at`` from persisted crons without warehouse work."""
    ensure_catalog_schedule_fields(catalog)
    anchor = now or _utcnow()
    catalog.next_metadata_sync_at = compute_next_sync_at(
        str(catalog.metadata_schedule_cron),
        after=anchor,
    )
    catalog.next_field_values_sync_at = compute_next_sync_at(
        str(catalog.field_values_schedule_cron),
        after=anchor,
    )
