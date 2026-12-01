"""
Scheduled tasks module for APScheduler jobs.
Contains all background job functions and the scheduler instance.
"""
import asyncio
import json
import logging
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional
from models import AlertDefinition, Connection, Chart, Dashboard, DashboardWidget
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import selectinload
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent

from config.settings import (
    CHART_REFRESH_FAST_LANE_INTERVAL_SECONDS,
    CHART_REFRESH_MISFIRE_GRACE_SECONDS,
    CHART_REFRESH_PROBE_CONCURRENCY,
    CHART_REFRESH_PROBE_MAX_PER_TICK,
    CHART_REFRESH_SCHEDULER_SECONDS,
    DB_HOST,
    DB_PORT,
    DB_NAME,
    DB_USER,
    DB_PASSWORD,
    CONNECTION_SCHEMA_REFRESH_SECONDS,
    CONNECTION_SCHEMA_REFRESH_MAX_INSTANCES,
    CONNECTION_METADATA_CACHE_SYNC_SECONDS,
    REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS,
    REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS,
)
from config.database import db_manager
from services.connection_metadata_service import (
    sync_connection_metadata_cache,
)
from services.cache import redis_manager
from services.chart_refresh_connection_skip import (
    ConnectionHealthStatus,
    evaluate_dispatch_gate,
    probe_connection_for_refresh,
    record_connection_refresh_failure,
    record_connection_refresh_success,
    release_connection_probe_lock,
    resolve_chart_connection_ids,
)

# Expected next fire time for chart-refresh scheduler lag metrics.
_chart_scheduler_next_fire_at: Optional[datetime] = None
# Process-local misfire counters keyed by APScheduler job id.
_scheduler_misfire_counts: dict[str, int] = {}
_scheduler_listeners_registered = False

from services.job_dispatcher import (
    dispatch_chart_refresh,
    dispatch_connection_schema_refresh,
    dispatch_drain_vector_outbox,
    dispatch_metakb_claim_due_runs,
    dispatch_metakb_drain_events,
    dispatch_metakb_recover_runs,
    dispatch_report_email,
)


# Initialize scheduler with safe defaults so every job inherits grace /
# coalesce / single-instance unless explicitly overridden.
scheduler = AsyncIOScheduler(
    job_defaults={
        "coalesce": True,
        "max_instances": 1,
        "misfire_grace_time": CHART_REFRESH_MISFIRE_GRACE_SECONDS,
    }
)
logger = logging.getLogger(__name__)
connection_metadata_cache_sync_lock = asyncio.Lock()
connection_schema_refresh_lock = asyncio.Lock()
vector_outbox_drain_lock = asyncio.Lock()
metakb_outbox_drain_lock = asyncio.Lock()
doc_intel_lifecycle_lock = asyncio.Lock()
metakb_claim_due_runs_lock = asyncio.Lock()
metakb_run_recovery_lock = asyncio.Lock()


def get_scheduler_misfire_count(job_id: Optional[str] = None) -> int:
    """Return process-local misfire count for one job or all jobs."""
    if job_id is None:
        return sum(_scheduler_misfire_counts.values())
    return int(_scheduler_misfire_counts.get(job_id, 0))


def reset_scheduler_misfire_counts() -> None:
    """Test helper: clear process-local misfire counters."""
    _scheduler_misfire_counts.clear()


def _on_scheduler_job_missed(event: JobExecutionEvent) -> None:
    job_id = getattr(event, "job_id", None) or "unknown"
    _scheduler_misfire_counts[job_id] = _scheduler_misfire_counts.get(job_id, 0) + 1
    scheduled_run = getattr(event, "scheduled_run_time", None)
    logger.warning(
        "CHART_REFRESH_SCHEDULER_MISFIRE job_id=%s scheduled_at=%s "
        "misfire_count=%s",
        job_id,
        scheduled_run.isoformat() if hasattr(scheduled_run, "isoformat") else scheduled_run,
        _scheduler_misfire_counts[job_id],
    )


def register_scheduler_event_listeners(target_scheduler=None) -> bool:
    """
    Attach EVENT_JOB_MISSED listener once per process.

    Returns True when the listener was newly registered.
    """
    global _scheduler_listeners_registered
    sched = target_scheduler if target_scheduler is not None else scheduler
    if target_scheduler is None and _scheduler_listeners_registered:
        return False
    sched.add_listener(_on_scheduler_job_missed, EVENT_JOB_MISSED)
    if target_scheduler is None:
        _scheduler_listeners_registered = True
    logger.info(
        "Scheduler misfire listener registered grace_seconds=%s",
        CHART_REFRESH_MISFIRE_GRACE_SECONDS,
    )
    return True


async def run_vector_outbox_drain_scheduler():
    """Periodic scheduler task to drain pending KB vector outbox items."""
    if vector_outbox_drain_lock.locked():
        logger.info("Vector Outbox Drain: previous run still active; skipping duplicate tick.")
        return

    async with vector_outbox_drain_lock:
        try:
            res = await dispatch_drain_vector_outbox(batch_size=50)
            logger.info("Vector Outbox Drain scheduler completed: %s", res)
        except Exception as exc:
            logger.exception("Vector Outbox Drain scheduler failed: %s", exc)


async def run_doc_intel_lifecycle_scheduler():
    """Hourly retention / stale / S3 orphan pass for document intelligence."""
    if doc_intel_lifecycle_lock.locked():
        logger.info("Doc intel lifecycle: previous run still active; skipping tick.")
        return

    async with doc_intel_lifecycle_lock:
        try:
            from document_intelligence.lifecycle import run_lifecycle_once

            if db_manager.SessionLocal is None:
                await db_manager.initialize_connection()
            async with db_manager.SessionLocal() as db:
                res = await run_lifecycle_once(db)
            logger.info("Doc intel lifecycle scheduler completed: %s", res)
        except Exception as exc:
            logger.exception("Doc intel lifecycle scheduler failed: %s", exc)


async def run_metakb_drain_events_scheduler():
    """Periodic scheduler task to drain MetaKB lifecycle outbox rows."""
    if metakb_outbox_drain_lock.locked():
        logger.info("MetaKB outbox drain: previous run still active; skipping tick.")
        return

    async with metakb_outbox_drain_lock:
        try:
            res = await dispatch_metakb_drain_events()
            logger.info("MetaKB outbox drain scheduler completed: %s", res)
        except Exception as exc:
            logger.exception("MetaKB outbox drain scheduler failed: %s", exc)


async def run_metakb_claim_due_runs_scheduler():
    """Claim due MetaKB metadata and FieldValues schedules and enqueue sync work."""
    if metakb_claim_due_runs_lock.locked():
        logger.info("MetaKB due-run claimer: previous run still active; skipping tick.")
        return

    async with metakb_claim_due_runs_lock:
        try:
            res = await dispatch_metakb_claim_due_runs()
            logger.info("MetaKB due-run claimer scheduler completed: %s", res)
        except Exception as exc:
            logger.exception("MetaKB due-run claimer scheduler failed: %s", exc)


async def run_metakb_recover_runs_scheduler():
    """Recover stale MetaKB sync runs after heartbeat expiry."""
    if metakb_run_recovery_lock.locked():
        return

    async with metakb_run_recovery_lock:
        try:
            res = await dispatch_metakb_recover_runs()
            logger.info("MetaKB run recovery scheduler completed: %s", res)
        except Exception as exc:
            logger.exception("MetaKB run recovery scheduler failed: %s", exc)


def is_chart_refresh_due(
    last_refreshed_at: datetime | None,
    interval_seconds: int,
    now: datetime,
) -> bool:
    if last_refreshed_at is None:
        return True
    return (now - last_refreshed_at).total_seconds() >= interval_seconds


def take_unscheduled_chart_ids(
    candidate_ids: list[int],
    scheduled_ids: set[int],
) -> list[int]:
    unique_ids = [
        chart_id
        for chart_id in dict.fromkeys(candidate_ids)
        if chart_id not in scheduled_ids
    ]
    scheduled_ids.update(unique_ids)
    return unique_ids


def calculate_next_run(
    frequency: str,
    schedule_time: str,
    timezone_str: str,
    day_of_week: Optional[int] = None,
    day_of_month: Optional[int] = None
) -> datetime:
    """
    Calculate the next scheduled run time based on frequency and timezone.
    
    Args:
        frequency: 'daily', 'weekly', or 'monthly'
        schedule_time: 'HH:MM' format (24h)
        timezone_str: User timezone string e.g. 'Asia/Kolkata'
        day_of_week: 0-6 (Mon-Sun) for weekly schedules
        day_of_month: 1-31 for monthly schedules
    
    Returns:
        datetime in UTC for storing in database
    """
    from zoneinfo import ZoneInfo
    
    try:
        tz = ZoneInfo(timezone_str)
    except Exception:
        tz = ZoneInfo("UTC")
    
    # Parse schedule time
    hour, minute = map(int, schedule_time.split(':'))
    
    # Get current time in user's timezone
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    
    if frequency == 'daily':
        # Next occurrence at schedule_time
        next_run = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now_local:
            next_run += timedelta(days=1)
    
    elif frequency == 'weekly':
        # Default to current weekday if not specified
        target_day = day_of_week if day_of_week is not None else now_local.weekday()
        days_ahead = target_day - now_local.weekday()
        
        next_run = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        next_run += timedelta(days=days_ahead)
        
        # If that time has passed this week, go to next week
        if next_run <= now_local:
            next_run += timedelta(weeks=1)
    
    elif frequency == 'monthly':
        # Default to current day of month if not specified
        target_day = day_of_month if day_of_month is not None else now_local.day
        # Clamp to valid day range (1-28 to be safe for all months)
        target_day = min(target_day, 28)
        
        year = now_local.year
        month = now_local.month
        
        try:
            next_run = now_local.replace(day=target_day, hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            # Day doesn't exist in this month, use last day
            next_run = now_local.replace(day=28, hour=hour, minute=minute, second=0, microsecond=0)
        
        if next_run <= now_local:
            # Move to next month
            if month == 12:
                next_run = next_run.replace(year=year + 1, month=1)
            else:
                next_run = next_run.replace(month=month + 1)
    
    else:
        # Fallback: run tomorrow
        next_run = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=1)
    
    # Convert back to UTC for storage
    return next_run.astimezone(timezone.utc).replace(tzinfo=None)


async def _claim_scheduled_email_run(
    db: AsyncSession,
    *,
    schedule_model,
    schedule_type: str,
    schedule_id: int,
    triggered_at: datetime,
    load_options: tuple = (),
):
    """Serialize duplicate delivery claims on the schedule row."""
    from models import ScheduleRunLog

    statement = (
        select(schedule_model)
        .where(schedule_model.id == schedule_id)
        .with_for_update()
    )
    if load_options:
        statement = statement.options(*load_options)
    schedule = (await db.execute(statement)).scalar_one_or_none()

    existing = (
        await db.execute(
            select(ScheduleRunLog)
            .where(
                ScheduleRunLog.schedule_type == schedule_type,
                ScheduleRunLog.schedule_id == schedule_id,
                ScheduleRunLog.run_at == triggered_at,
            )
            .order_by(ScheduleRunLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        stale_after = timedelta(seconds=REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS + 300)
        is_live_claim = (
            existing.status == "running"
            and existing.started_at is not None
            and datetime.utcnow() - existing.started_at <= stale_after
        )
        if existing.status in {"success", "skipped"} or is_live_claim:
            await db.commit()
            logger.info(
                "[%s_email] duplicate suppressed schedule_id=%s triggered_at=%s status=%s",
                schedule_type,
                schedule_id,
                triggered_at,
                existing.status,
            )
            return None, None
        if existing.status == "running":
            existing.status = "failed"
            existing.finished_at = datetime.utcnow()
            existing.error_message = "Stale execution claim superseded by retry"

    if schedule is None:
        run_log = ScheduleRunLog(
            schedule_type=schedule_type,
            schedule_id=schedule_id,
            status="skipped",
            run_at=triggered_at,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message="Schedule not found",
        )
        db.add(run_log)
        await db.commit()
        return None, None

    if not schedule.is_active or (
        schedule.last_sent_at and schedule.last_sent_at >= triggered_at
    ):
        reason = (
            "Schedule inactive"
            if not schedule.is_active
            else f"Duplicate: already sent at {schedule.last_sent_at}"
        )
        run_log = ScheduleRunLog(
            schedule_type=schedule_type,
            schedule_id=schedule_id,
            status="skipped",
            run_at=triggered_at,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message=reason,
        )
        db.add(run_log)
        await db.commit()
        return None, None

    run_log = ScheduleRunLog(
        schedule_type=schedule_type,
        schedule_id=schedule_id,
        status="running",
        run_at=triggered_at,
        started_at=datetime.utcnow(),
    )
    db.add(run_log)
    await db.commit()
    await db.refresh(run_log)
    return schedule, run_log


async def process_scheduled_report_email(schedule_id: int, triggered_at: datetime):
    """
    Background task: generate report CSV and email recipients.
    Runs on a Celery worker (never on the API container).
    Logs each run to schedule_run_logs and self-schedules the next ETA task on success.

    triggered_at: the UTC naive run_at value the task was enqueued with.
                  Used as a deduplication guard against double-delivery.
    """
    from models import ReportEmailSchedule, ScheduleRunLog
    from services.csv import generate_report_csv
    from services.email import send_report_csv_email

    print(f"🔄 [report_email] schedule_id={schedule_id} triggered_at={triggered_at}")

    async_engine = create_async_engine(
        f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}",
        echo=False,
        pool_pre_ping=True,
    )
    async_session_factory = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )

    async with async_session_factory() as db:
        run_log = None
        try:
            schedule, run_log = await _claim_scheduled_email_run(
                db,
                schedule_model=ReportEmailSchedule,
                schedule_type="report",
                schedule_id=schedule_id,
                triggered_at=triggered_at,
                load_options=(
                    selectinload(ReportEmailSchedule.report),
                    selectinload(ReportEmailSchedule.owner),
                ),
            )
            if schedule is None or run_log is None:
                return

            try:
                recipient_emails = json.loads(schedule.recipient_emails)
            except json.JSONDecodeError:
                recipient_emails = [schedule.recipient_emails]

            if schedule.include_sender and schedule.owner:
                sender_email = schedule.owner.email or schedule.owner.notificationemail
                if sender_email:
                    if sender_email.startswith("["):
                        try:
                            parsed = json.loads(sender_email)
                            if isinstance(parsed, list) and len(parsed) > 0:
                                sender_email = parsed[0]
                        except Exception:
                            pass
                    if sender_email and "@" in sender_email:
                        recipient_emails.append(sender_email)

            recipient_emails = list(set(e.strip().lower() for e in recipient_emails if e.strip()))
            if not recipient_emails:
                run_log.status = "skipped"
                run_log.error_message = "No recipients"
                run_log.finished_at = datetime.utcnow()
                await db.commit()
                return

            sender_name = schedule.owner.name or schedule.owner.username or f"User {schedule.owner.id}"
            sender_email = schedule.owner.email or schedule.owner.notificationemail or "noreply@spxbi.ai"
            if sender_email.startswith("["):
                try:
                    parsed = json.loads(sender_email)
                    if isinstance(parsed, list) and len(parsed) > 0:
                        sender_email = parsed[0]
                except Exception:
                    sender_email = "noreply@spxbi.ai"

            async with asyncio.timeout(REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS):
                csv_content, report_name = await generate_report_csv(
                    report_id=schedule.report_id, user_id=schedule.user_id
                )

                await send_report_csv_email(
                    recipient_emails=recipient_emails,
                    report_name=report_name,
                    csv_content=csv_content,
                    sender_name=sender_name,
                    sender_email=sender_email,
                    custom_message=schedule.custom_message,
                    custom_subject=schedule.custom_subject,
                )

            # Update schedule
            now_utc = datetime.utcnow()
            schedule.last_sent_at = now_utc
            schedule.next_run_at = calculate_next_run(
                frequency=schedule.frequency,
                schedule_time=schedule.schedule_time,
                timezone_str=schedule.timezone,
                day_of_week=schedule.day_of_week,
                day_of_month=schedule.day_of_month,
            )

            # Update log
            run_log.status = "success"
            run_log.finished_at = now_utc
            run_log.recipient_count = len(recipient_emails)
            run_log.next_run_enqueued_at = schedule.next_run_at

            await db.commit()
            print(f"✅ [report_email] schedule_id={schedule_id} sent to {len(recipient_emails)}, next={schedule.next_run_at}")

            # Self-schedule next run — enqueue with ETA, off this container
            from services.job_dispatcher import dispatch_report_email
            await dispatch_report_email(schedule_id, run_at=schedule.next_run_at)

        except Exception as e:
            err = str(e)
            print(f"❌ [report_email] schedule_id={schedule_id} failed: {err}")
            traceback.print_exc()
            if run_log is None:
                raise
            run_log.status = "failed"
            run_log.error_message = err[:500]
            run_log.finished_at = datetime.utcnow()
            try:
                # Still advance next_run_at and re-queue so it retries on schedule
                result = await db.execute(
                    select(ReportEmailSchedule).where(ReportEmailSchedule.id == schedule_id)
                )
                s = result.scalar_one_or_none()
                if s:
                    s.next_run_at = calculate_next_run(
                        frequency=s.frequency,
                        schedule_time=s.schedule_time,
                        timezone_str=s.timezone,
                        day_of_week=s.day_of_week,
                        day_of_month=s.day_of_month,
                    )
                    run_log.next_run_enqueued_at = s.next_run_at
                    await db.commit()
                    from services.job_dispatcher import dispatch_report_email
                    await dispatch_report_email(schedule_id, run_at=s.next_run_at)
            except Exception:
                await db.rollback()

        finally:
            await async_engine.dispose()


async def process_scheduled_dashboard_email(schedule_id: int, triggered_at: datetime):
    """
    Background task: generate a dashboard PDF and email recipients.
    Runs on a Celery worker (never on the API container).
    Logs each run to schedule_run_logs and self-schedules the next ETA task on success.
    """
    from models import DashboardEmailSchedule, ScheduleRunLog
    from services.pdf import process_dashboard_pdf_share

    print(f"🔄 [dashboard_email] schedule_id={schedule_id} triggered_at={triggered_at}")

    async_engine = create_async_engine(
        f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}",
        echo=False,
        pool_pre_ping=True,
    )
    async_session_factory = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )

    async with async_session_factory() as db:
        run_log = None
        try:
            schedule, run_log = await _claim_scheduled_email_run(
                db,
                schedule_model=DashboardEmailSchedule,
                schedule_type="dashboard",
                schedule_id=schedule_id,
                triggered_at=triggered_at,
                load_options=(
                    selectinload(DashboardEmailSchedule.owner),
                    selectinload(DashboardEmailSchedule.dashboard),
                ),
            )
            if schedule is None or run_log is None:
                return

            try:
                recipient_emails = json.loads(schedule.recipient_emails)
            except json.JSONDecodeError:
                recipient_emails = [schedule.recipient_emails]

            if schedule.include_sender and schedule.owner:
                sender_email = schedule.owner.email or schedule.owner.notification_email
                if sender_email and "@" in str(sender_email):
                    recipient_emails.append(str(sender_email))

            recipient_emails = list(set(e.strip().lower() for e in recipient_emails if e and e.strip()))
            if not recipient_emails:
                run_log.status = "skipped"
                run_log.error_message = "No recipients"
                run_log.finished_at = datetime.utcnow()
                await db.commit()
                return

            sender_name = (
                getattr(schedule.owner, "name", None)
                or getattr(schedule.owner, "username", None)
                or f"User {schedule.owner.id}"
            )
            sender_email_raw = (
                getattr(schedule.owner, "email", None)
                or getattr(schedule.owner, "notification_email", None)
                or "noreply@spxbi.ai"
            )

            await process_dashboard_pdf_share(
                dashboard_id=schedule.dashboard_id,
                recipient_emails=recipient_emails,
                sender_user_id=schedule.user_id,
                sender_name=sender_name,
                sender_email=str(sender_email_raw),
                custom_message=schedule.custom_message,
                custom_subject=schedule.custom_subject,
            )

            now_utc = datetime.utcnow()
            schedule.last_sent_at = now_utc
            schedule.next_run_at = calculate_next_run(
                frequency=schedule.frequency,
                schedule_time=schedule.schedule_time,
                timezone_str=schedule.timezone,
                day_of_week=schedule.day_of_week,
                day_of_month=schedule.day_of_month,
            )

            run_log.status = "success"
            run_log.finished_at = now_utc
            run_log.recipient_count = len(recipient_emails)
            run_log.next_run_enqueued_at = schedule.next_run_at

            await db.commit()
            print(f"✅ [dashboard_email] schedule_id={schedule_id} sent to {len(recipient_emails)}, next={schedule.next_run_at}")

            from services.job_dispatcher import dispatch_dashboard_email
            await dispatch_dashboard_email(schedule_id, run_at=schedule.next_run_at)

        except Exception as e:
            err = str(e)
            print(f"❌ [dashboard_email] schedule_id={schedule_id} failed: {err}")
            traceback.print_exc()
            if run_log is None:
                raise
            run_log.status = "failed"
            run_log.error_message = err[:500]
            run_log.finished_at = datetime.utcnow()
            try:
                result = await db.execute(
                    select(DashboardEmailSchedule).where(DashboardEmailSchedule.id == schedule_id)
                )
                s = result.scalar_one_or_none()
                if s:
                    s.next_run_at = calculate_next_run(
                        frequency=s.frequency,
                        schedule_time=s.schedule_time,
                        timezone_str=s.timezone,
                        day_of_week=s.day_of_week,
                        day_of_month=s.day_of_month,
                    )
                    run_log.next_run_enqueued_at = s.next_run_at
                    await db.commit()
                    from services.job_dispatcher import dispatch_dashboard_email
                    await dispatch_dashboard_email(schedule_id, run_at=s.next_run_at)
            except Exception:
                await db.rollback()

        finally:
            await async_engine.dispose()


async def _update_next_run_time(conn: Connection, now: datetime):
    """Helper to calculate next run time based on frequency string"""
    try:
        if conn.refresh_frequency == "manual":
            conn.next_refresh_at = None
            return

        minutes = int(conn.refresh_frequency)
        conn.last_refreshed_at = now
        conn.next_refresh_at = now + timedelta(minutes=minutes)
    except (ValueError, TypeError):
        print(f"⚠️ Invalid frequency '{conn.refresh_frequency}' for connection {conn.id}, pausing schedule.")
        conn.next_refresh_at = None

async def _probe_due_connection(conn: Connection, now: datetime) -> dict:
    """
    Bounded connection-lane probe. Returns whether charts may fan out.
    """
    gate = await evaluate_dispatch_gate(
        connection=conn,
        redis_client=redis_manager.redis_client,
        now=now,
        allow_half_open_probe=True,
    )
    if not gate.allow:
        return {
            "connection_id": conn.id,
            "connection_name": conn.connection_name,
            "ok": False,
            "reason": gate.outcome,
        }

    probe_ok = False
    probe_error: Optional[BaseException] = None
    try:
        probe_ok, probe_error = await probe_connection_for_refresh(conn)
    finally:
        await release_connection_probe_lock(
            redis_manager.redis_client,
            conn.id,
        )

    if not probe_ok:
        from services.chart_refresh_connection_skip import (
            ErrorCategory,
            classify_refresh_error,
        )

        classified = classify_refresh_error(probe_error or "probe failed")
        if classified.category == ErrorCategory.RESTRICTED:
            logger.info(
                "CHART_REFRESH_CONN_PROBE_RESTRICTED connection_id=%s error_code=%s",
                conn.id,
                classified.reason_code.value if classified.reason_code else "MAVEN_DB_OFF_HOURS",
            )
            return {
                "connection_id": conn.id,
                "connection_name": conn.connection_name,
                "ok": False,
                "reason": "restricted",
                "error_code": (
                    classified.reason_code.value
                    if classified.reason_code
                    else "MAVEN_DB_OFF_HOURS"
                ),
            }

    async with db_manager.SessionLocal() as db:
        if probe_ok:
            await record_connection_refresh_success(
                db,
                conn.id,
                redis_client=redis_manager.redis_client,
                now=now,
            )
            return {
                "connection_id": conn.id,
                "connection_name": conn.connection_name,
                "ok": True,
                "reason": "probe_ok",
            }

        await record_connection_refresh_failure(
            db,
            conn.id,
            probe_error or "could not connect to source (probe failed)",
            redis_client=redis_manager.redis_client,
            now=now,
        )
        return {
            "connection_id": conn.id,
            "connection_name": conn.connection_name,
            "ok": False,
            "reason": "probe_failed",
        }


async def run_kb_run_recovery_scheduler() -> dict:
    """Re-dispatch durable KB runs abandoned by broker or worker outages."""
    from config.settings import (
        KB_RUN_MAX_RECOVERY_AGE_SECONDS,
        KB_RUN_PUBLISH_LEASE_SECONDS,
        KB_RUN_QUEUE_REDISPATCH_SECONDS,
        KB_RUN_SEGMENT_A_LEASE_SECONDS,
        KB_RUN_SEGMENT_B1_LEASE_SECONDS,
        KB_RUN_SEGMENT_B2_LEASE_SECONDS,
    )
    from knowledge_base.governance import run_service
    from knowledge_base.governance.constants import WorkflowState
    from services.job_dispatcher import (
        dispatch_kb_segment_a,
        dispatch_kb_segment_b1,
        dispatch_kb_segment_b2,
        dispatch_kb_segment_c,
    )

    lock_key = "scheduler:kb_run_recovery"
    logger.info("KB_RUN_RECOVERY_SCAN_START lock_key=%s", lock_key)
    lock_acquired = True
    if redis_manager.redis_client is not None:
        try:
            lock_acquired = bool(
                await redis_manager.redis_client.set(lock_key, "1", nx=True, ex=55)
            )
        except Exception:
            logger.warning(
                "KB_RUN_RECOVERY_LOCK_UNAVAILABLE proceeding_with_database_cas",
                exc_info=True,
            )
            lock_acquired = True
    if not lock_acquired:
        logger.info("KB_RUN_RECOVERY_SCAN_SKIPPED reason=lock_held")
        return {"status": "skipped", "reason": "lock_held", "recovered": 0}

    try:
        async with db_manager.SessionLocal() as db:
            recovered = await run_service.recover_stalled_runs(
                db,
                queued_after_seconds=KB_RUN_QUEUE_REDISPATCH_SECONDS,
                max_recovery_age_seconds=KB_RUN_MAX_RECOVERY_AGE_SECONDS,
                segment_a_lease_seconds=KB_RUN_SEGMENT_A_LEASE_SECONDS,
                segment_b1_lease_seconds=KB_RUN_SEGMENT_B1_LEASE_SECONDS,
                segment_b2_lease_seconds=KB_RUN_SEGMENT_B2_LEASE_SECONDS,
                publish_lease_seconds=KB_RUN_PUBLISH_LEASE_SECONDS,
            )
            await db.commit()

        dispatch_results = []
        for item in recovered:
            run_id = item["run_id"]
            state = item["dispatch_state"]
            try:
                if state == WorkflowState.CREATED.value:
                    dispatch = await dispatch_kb_segment_a(run_id)
                elif state in {
                    WorkflowState.SEGMENT_B1_QUEUED.value,
                    WorkflowState.SEGMENT_B1_RUNNING.value,
                }:
                    dispatch = await dispatch_kb_segment_b1(run_id)
                elif state in {
                    WorkflowState.SEGMENT_B2_QUEUED.value,
                    WorkflowState.SEGMENT_B2_RUNNING.value,
                }:
                    dispatch = await dispatch_kb_segment_b2(run_id)
                elif state == WorkflowState.PUBLISH_QUEUED.value:
                    dispatch = await dispatch_kb_segment_c(run_id)
                else:
                    continue
                dispatch_results.append({**item, "dispatch_status": dispatch.get("status")})
            except Exception as exc:
                logger.exception("KB recovery dispatch failed run_id=%s", run_id)
                dispatch_results.append({**item, "dispatch_status": "failed", "error": type(exc).__name__})

        if recovered:
            logger.warning(
                "KB_RUN_RECOVERY recovered=%s results=%s",
                len(recovered),
                dispatch_results,
            )
        else:
            logger.debug("KB_RUN_RECOVERY_SCAN_COMPLETE recovered=0")
        return {
            "status": "completed",
            "recovered": len(recovered),
            "dispatches": dispatch_results,
        }
    finally:
        if redis_manager.redis_client is not None:
            try:
                await redis_manager.redis_client.delete(lock_key)
            except Exception:
                logger.warning("KB_RUN_RECOVERY_LOCK_RELEASE_FAILED", exc_info=True)


async def run_scheduler_job():
    """
    Main scheduler loop running every 60s.

    Refresh lanes (processed in order; Chart.is_refreshing lock prevents double-work):
      1. Connection lane      — charts belonging to connections whose refresh_frequency is due.
      1b. Half-open retries  — degraded connections (incl. manual) past next_refresh_retry_at.
      2. Dashboard lane       — charts in dashboards with an explicit refresh_interval_minutes,
                               but only for widgets that have NO widget-level override.
      3. Widget lane          — individual widgets with their own refresh_interval_minutes.
      4. Custom interval lane — charts with a chart-level refresh_interval_minutes set.
      5. Fast lane            — charts linked to active alerts and due for refresh.

    Alert integration: chart_refresh.refresh_chart() calls publish_widget_data_update()
    after every successful refresh, which triggers alert evaluation regardless of which
    lane initiated the refresh.
    """
    global _chart_scheduler_next_fire_at

    started_at = datetime.now()
    scheduled_at = _chart_scheduler_next_fire_at or started_at
    lag_seconds = max(0.0, (started_at - scheduled_at).total_seconds())
    print(f"Scheduler: Job started at {started_at}")

    connections_to_process = []
    dashboard_chart_ids = []
    widget_chart_ids = []
    custom_interval_charts = []
    high_priority_charts = []
    probes_attempted = 0
    probes_failed = 0
    due_chart_map: dict[int, list[int]] = {}
    probe_candidates: list[Connection] = []

    async with db_manager.SessionLocal() as db:
        try:
            now = datetime.now()

            # ── Lane 1: Connection-based ──────────────────────────────────────
            stmt = select(Connection).where(
                Connection.next_refresh_at <= now,
                Connection.refresh_frequency != "manual",
                Connection.is_deleted == 0,
            ).order_by(
                Connection.next_refresh_at.asc(),
                Connection.id.asc(),
            ).limit(CHART_REFRESH_PROBE_MAX_PER_TICK)
            result = await db.execute(stmt)
            connections_due = list(result.scalars().all())

            for conn in connections_due:
                chart_stmt = select(Chart.id, Chart.last_refreshed_at).where(
                    Chart.connection_id == conn.id,
                    Chart.is_frozen == 0,
                )
                chart_result = await db.execute(chart_stmt)
                try:
                    connection_interval_seconds = int(conn.refresh_frequency) * 60
                except (TypeError, ValueError):
                    connection_interval_seconds = 0
                chart_ids = [
                    chart_id
                    for chart_id, last_refreshed_at in chart_result.all()
                    if connection_interval_seconds > 0
                    and is_chart_refresh_due(last_refreshed_at, connection_interval_seconds, now)
                ]

                # Advance schedule even when skipping so we retry next interval.
                await _update_next_run_time(conn, now)

                if not chart_ids:
                    continue

                gate = await evaluate_dispatch_gate(
                    connection=conn,
                    redis_client=redis_manager.redis_client,
                    now=now,
                    allow_half_open_probe=False,
                )
                if not gate.allow and gate.outcome == "skipped_connection_paused":
                    print(
                        f"Scheduler: Skipping paused connection {conn.id} "
                        f"({conn.connection_name}); {len(chart_ids)} chart(s) not enqueued."
                    )
                    continue

                if not gate.allow and gate.outcome == "skipped_connection_degraded":
                    # Only probe when retry window is open (half-open).
                    retry_at = getattr(conn, "next_refresh_retry_at", None)
                    if retry_at is not None and now < retry_at:
                        print(
                            f"Scheduler: Skipping degraded connection {conn.id} "
                            f"({conn.connection_name}) until {retry_at}; "
                            f"{len(chart_ids)} chart(s) not enqueued."
                        )
                        continue

                due_chart_map[conn.id] = chart_ids
                probe_candidates.append(conn)

            # ── Lane 1b: Half-open retries (includes manual sources) ───────────
            # Connection lane only selects non-manual due schedules. Manual and
            # not-yet-due degraded sources still need one probe at retry_at.
            remaining_probe_slots = max(
                0,
                CHART_REFRESH_PROBE_MAX_PER_TICK - len(probe_candidates),
            )
            retry_connections = []
            if remaining_probe_slots:
                retry_stmt = select(Connection).where(
                    Connection.health_status == ConnectionHealthStatus.DEGRADED.value,
                    Connection.next_refresh_retry_at.isnot(None),
                    Connection.next_refresh_retry_at <= now,
                    Connection.is_deleted == 0,
                ).order_by(
                    Connection.next_refresh_retry_at.asc(),
                    Connection.id.asc(),
                ).limit(remaining_probe_slots)
                retry_result = await db.execute(retry_stmt)
                retry_connections = list(retry_result.scalars().all())
            for conn in retry_connections:
                if conn.id in due_chart_map:
                    continue
                chart_stmt = select(Chart.id).where(Chart.connection_id == conn.id)
                chart_result = await db.execute(chart_stmt)
                chart_ids = list(chart_result.scalars().all())
                due_chart_map[conn.id] = chart_ids
                probe_candidates.append(conn)
                print(
                    f"Scheduler: Half-open retry probe queued for connection {conn.id} "
                    f"({conn.connection_name}); charts={len(chart_ids)} "
                    f"frequency={conn.refresh_frequency}."
                )

            await db.commit()

        except Exception as e:
            print(f"CRITICAL: Scheduler database error: {e}")
            await db.rollback()
            _chart_scheduler_next_fire_at = started_at + timedelta(
                seconds=CHART_REFRESH_SCHEDULER_SECONDS
            )
            return

    # External probes run outside the long-lived DB transaction.
    if probe_candidates:
        semaphore = asyncio.Semaphore(CHART_REFRESH_PROBE_CONCURRENCY)

        async def _bounded_probe(conn: Connection):
            async with semaphore:
                return await _probe_due_connection(conn, now)

        probe_results = await asyncio.gather(
            *(_bounded_probe(conn) for conn in probe_candidates),
            return_exceptions=True,
        )
        for conn, probe_result in zip(probe_candidates, probe_results):
            chart_ids = due_chart_map.get(conn.id) or []
            if isinstance(probe_result, Exception):
                probes_attempted += 1
                probes_failed += 1
                logger.exception(
                    "Scheduler probe crashed connection_id=%s",
                    conn.id,
                )
                continue
            probes_attempted += 1
            if probe_result.get("ok"):
                connections_to_process.append({
                    "connection_id": conn.id,
                    "connection_name": conn.connection_name,
                    "refresh_frequency": conn.refresh_frequency,
                    "chart_ids": chart_ids,
                })
            else:
                probes_failed += 1
                print(
                    f"Scheduler: Connection probe skipped/failed for {conn.id} "
                    f"({conn.connection_name}) reason={probe_result.get('reason')}; "
                    f"skipping {len(chart_ids)} chart(s)."
                )

    async with db_manager.SessionLocal() as db:
        try:
            now = datetime.now()

            # ── Lane 2: Per-dashboard ─────────────────────────────────────────
            dash_stmt = select(Dashboard).where(
                Dashboard.next_refresh_at <= now,
                Dashboard.refresh_interval_minutes.isnot(None),
            )
            dash_result = await db.execute(dash_stmt)
            dashboards_due = dash_result.scalars().all()

            for dashboard in dashboards_due:
                widget_stmt = (
                    select(Chart.id, Chart.last_refreshed_at)
                    .join(DashboardWidget, DashboardWidget.chart_id == Chart.id)
                    .where(
                        DashboardWidget.dashboard_id == dashboard.id,
                        DashboardWidget.refresh_interval_minutes.is_(None),
                        Chart.is_frozen == 0,
                    )
                )
                widget_result = await db.execute(widget_stmt)
                interval_seconds = int(dashboard.refresh_interval_minutes) * 60
                cids = [
                    chart_id
                    for chart_id, last_refreshed_at in widget_result.all()
                    if is_chart_refresh_due(last_refreshed_at, interval_seconds, now)
                ]
                dashboard_chart_ids.extend(cids)

                dashboard.next_refresh_at = now + timedelta(
                    minutes=dashboard.refresh_interval_minutes
                )

            # ── Lane 3: Per-widget ────────────────────────────────────────────
            widget_stmt = (
                select(DashboardWidget, Chart.last_refreshed_at)
                .join(Chart, Chart.id == DashboardWidget.chart_id)
                .where(
                    DashboardWidget.next_refresh_at <= now,
                    DashboardWidget.refresh_interval_minutes.isnot(None),
                    Chart.is_frozen == 0,
                )
            )
            widget_result = await db.execute(widget_stmt)
            widgets_due = widget_result.all()

            for widget, last_refreshed_at in widgets_due:
                if is_chart_refresh_due(
                    last_refreshed_at,
                    int(widget.refresh_interval_minutes) * 60,
                    now,
                ):
                    widget_chart_ids.append(widget.chart_id)
                widget.next_refresh_at = now + timedelta(
                    minutes=widget.refresh_interval_minutes
                )

            # ── Lane 4: Chart-level custom interval ───────────────────────────
            custom_stmt = select(Chart).where(
                Chart.refresh_interval_minutes.isnot(None),
                Chart.is_frozen == 0,
            )
            custom_result = await db.execute(custom_stmt)
            all_custom = custom_result.scalars().all()

            for chart in all_custom:
                interval_secs = chart.refresh_interval_minutes * 60
                if (chart.last_refreshed_at is None or
                        (now - chart.last_refreshed_at).total_seconds() >= interval_secs):
                    custom_interval_charts.append(chart.id)

            # ── Lane 5: Fast lane — active alerts ─────────────────────────────
            fast_lane_stmt = (
                select(Chart)
                .join(DashboardWidget, DashboardWidget.chart_id == Chart.id)
                .join(AlertDefinition, AlertDefinition.widget_id == DashboardWidget.id)
                .where(
                    AlertDefinition.is_active == 1,
                    Chart.is_frozen == 0,
                )
                .distinct()
            )
            fast_lane_result = await db.execute(fast_lane_stmt)
            active_alert_charts = fast_lane_result.scalars().all()
            for chart in active_alert_charts:
                interval_seconds = (
                    chart.refresh_interval_minutes * 60
                    if chart.refresh_interval_minutes
                    else CHART_REFRESH_FAST_LANE_INTERVAL_SECONDS
                )
                if is_chart_refresh_due(
                    chart.last_refreshed_at,
                    interval_seconds,
                    now,
                ):
                    high_priority_charts.append(chart.id)

            unresolved_ids = list(
                {
                    *dashboard_chart_ids,
                    *widget_chart_ids,
                    *custom_interval_charts,
                    *high_priority_charts,
                }
            )
            connection_by_chart = await resolve_chart_connection_ids(db, unresolved_ids)

            await db.commit()

        except Exception as e:
            print(f"CRITICAL: Scheduler database error: {e}")
            await db.rollback()
            return

    connection_dispatch = [
        (chart_id, item["connection_id"])
        for item in connections_to_process
        for chart_id in item["chart_ids"]
    ]
    lane_candidates = (
        ("CONNECTION", connection_dispatch),
        ("DASHBOARD", [(cid, connection_by_chart.get(cid)) for cid in dashboard_chart_ids]),
        ("WIDGET", [(cid, connection_by_chart.get(cid)) for cid in widget_chart_ids]),
        (
            "CUSTOM INTERVAL",
            [(cid, connection_by_chart.get(cid)) for cid in custom_interval_charts],
        ),
        ("FAST", [(cid, connection_by_chart.get(cid)) for cid in high_priority_charts]),
    )
    globally_scheduled_ids = set()
    total_enqueued = 0
    total_duplicates = 0
    total_skipped = 0
    total_errors = 0

    for lane_name, candidate_items in lane_candidates:
        unique_ids = take_unscheduled_chart_ids(
            [chart_id for chart_id, _connection_id in candidate_items],
            globally_scheduled_ids,
        )
        if not unique_ids:
            continue

        connection_by_unique = {
            chart_id: connection_id
            for chart_id, connection_id in candidate_items
            if chart_id in set(unique_ids) and connection_id is not None
        }

        print(
            f"Scheduler: Processing {lane_name} LANE for "
            f"{len(unique_ids)} chart(s)..."
        )
        results = await asyncio.gather(
            *(
                dispatch_chart_refresh(
                    chart_id,
                    connection_id=connection_by_unique.get(chart_id),
                )
                for chart_id in unique_ids
            ),
            return_exceptions=True,
        )
        enqueued = sum(
            1
            for result in results
            if isinstance(result, dict) and result.get("status") == "enqueued"
        )
        duplicates = sum(
            1
            for result in results
            if isinstance(result, dict) and result.get("status") == "already_queued"
        )
        skipped = sum(
            1
            for result in results
            if isinstance(result, dict)
            and str(result.get("status", "")).startswith("skipped_connection")
        )
        failed_dispatch = sum(
            1
            for result in results
            if isinstance(result, dict) and result.get("status") == "failed_dispatch"
        )
        error_results = [result for result in results if isinstance(result, Exception)]
        total_enqueued += enqueued
        total_duplicates += duplicates
        total_skipped += skipped
        total_errors += len(error_results) + failed_dispatch
        print(
            f"Scheduler: {lane_name} lane done. "
            f"enqueued={enqueued} already_queued={duplicates} "
            f"connection_skipped={skipped} failed_dispatch={failed_dispatch} "
            f"errors={len(error_results)}."
        )

    finished_at = datetime.now()
    duration_seconds = max(0.0, (finished_at - started_at).total_seconds())
    next_fire = scheduled_at + timedelta(seconds=CHART_REFRESH_SCHEDULER_SECONDS)
    while next_fire <= started_at:
        next_fire += timedelta(seconds=CHART_REFRESH_SCHEDULER_SECONDS)
    _chart_scheduler_next_fire_at = next_fire
    logger.info(
        "CHART_REFRESH_SCHEDULER_METRICS scheduled_at=%s started_at=%s "
        "lag_seconds=%.3f duration_seconds=%.3f probes_attempted=%s "
        "probes_failed=%s enqueued=%s already_queued=%s skipped=%s errors=%s "
        "misfire_count=%s",
        scheduled_at.isoformat(),
        started_at.isoformat(),
        lag_seconds,
        duration_seconds,
        probes_attempted,
        probes_failed,
        total_enqueued,
        total_duplicates,
        total_skipped,
        total_errors,
        get_scheduler_misfire_count("chart_refresh_scheduler"),
    )
    print(
        f"Scheduler: Job finished at {finished_at} "
        f"enqueued={total_enqueued} skipped={total_skipped} "
        f"probes_failed={probes_failed} lag_s={lag_seconds:.2f} "
        f"duration_s={duration_seconds:.2f}"
    )


async def run_connection_metadata_cache_sync():
    """
    Keep Redis schema metadata in sync with persisted `table_info` rows for
    all connections, even when DB rows are changed outside the normal app flow.
    """
    if not redis_manager.redis_client:
        print("Connection Metadata Cache Sync: Redis unavailable, skipping.")
        return

    if connection_metadata_cache_sync_lock.locked():
        print("Connection Metadata Cache Sync: previous run still in progress, skipping overlap.")
        return

    started_at = datetime.now()

    print(
        "Connection Metadata Cache Sync: Job started at "
        f"{started_at} interval={CONNECTION_METADATA_CACHE_SYNC_SECONDS}s"
    )

    async with connection_metadata_cache_sync_lock:
        try:
            if db_manager.SessionLocal is None:
                await db_manager.initialize_connection()

            async with db_manager.SessionLocal() as db:
                result = await db.execute(
                    select(Connection)
                    .where(Connection.is_deleted == 0)
                    .order_by(Connection.id.asc())
                )
                connections = result.scalars().all()

                refreshed = 0
                unchanged = 0
                cleared = 0
                failed = 0

                for connection in connections:
                    try:
                        sync_result = await sync_connection_metadata_cache(
                            db,
                            connection=connection,
                        )
                        status = sync_result.get("status")
                        if status == "refreshed":
                            refreshed += 1
                            print(
                                "Connection Metadata Cache Sync: refreshed "
                                f"connection_id={connection.id} user_id={connection.user_id} "
                                f"tables={sync_result.get('table_count')}"
                            )
                        elif status == "cleared_no_tables":
                            cleared += 1
                            print(
                                "Connection Metadata Cache Sync: cleared empty cache "
                                f"connection_id={connection.id} user_id={connection.user_id}"
                            )
                        else:
                            unchanged += 1
                    except Exception as exc:
                        failed += 1
                        logger.exception(
                            "Connection Metadata Cache Sync failed for connection_id=%s user_id=%s",
                            connection.id,
                            connection.user_id,
                        )
                        print(
                            "Connection Metadata Cache Sync: failed "
                            f"connection_id={connection.id} user_id={connection.user_id} error={exc}"
                        )

                duration_seconds = (datetime.now() - started_at).total_seconds()
                print(
                    "Connection Metadata Cache Sync: complete "
                    f"connections={len(connections)} refreshed={refreshed} "
                    f"unchanged={unchanged} cleared={cleared} failed={failed} "
                    f"duration_seconds={duration_seconds:.2f}"
                )
        except Exception:
            logger.exception("Connection Metadata Cache Sync job failed")


async def run_tres_proxy_schema_cache_sync():
    """
    Backward-compatible alias. The sync now runs for all connections.
    """
    await run_connection_metadata_cache_sync()


async def run_connection_schema_refresh_scheduler():
    """
    Refresh persisted schema metadata from live sources for all active
    connections. This keeps `table_info`, recommendations, and Redis fresh
    even when upstream databases change without a webhook.
    """
    if connection_schema_refresh_lock.locked():
        print("Connection Schema Refresh: previous run still in progress, skipping overlap.")
        return

    started_at = datetime.now()
    print(
        "Connection Schema Refresh: Job started at "
        f"{started_at} interval={CONNECTION_SCHEMA_REFRESH_SECONDS}s"
    )

    async with connection_schema_refresh_lock:
        try:
            if db_manager.SessionLocal is None:
                await db_manager.initialize_connection()

            async with db_manager.SessionLocal() as db:
                result = await db.execute(
                    select(Connection.id, Connection.user_id)
                    .where(
                        Connection.is_deleted == 0,
                        Connection.isConnected == 1,
                    )
                    .order_by(Connection.id.asc())
                )
                connection_refs = result.all()

                refreshed = 0
                unchanged = 0
                restricted = 0
                failed = 0

                for connection_id, connection_user_id in connection_refs:
                    try:
                        refresh_result = await dispatch_connection_schema_refresh(
                            connection_id,
                            connection_user_id,
                        )
                        if refresh_result.get("status") == "missing_owner":
                            failed += 1
                            print(
                                "Connection Schema Refresh: missing owner "
                                f"connection_id={connection_id} user_id={connection_user_id}"
                            )
                        elif refresh_result.get("status") == "skipped_inactive":
                            unchanged += 1
                            print(
                                "Connection Schema Refresh: skipped inactive connection "
                                f"connection_id={connection_id} user_id={connection_user_id}"
                            )
                        elif refresh_result.get("status") == "restricted":
                            restricted += 1
                            print(
                                "Connection Schema Refresh: restricted "
                                f"connection_id={connection_id} user_id={connection_user_id} "
                                f"error_code={refresh_result.get('error_code', 'MAVEN_DB_OFF_HOURS')}"
                            )
                        elif refresh_result.get("status") == "enqueued":
                            refreshed += 1
                            print(
                                "Connection Schema Refresh: enqueued "
                                f"connection_id={connection_id} user_id={connection_user_id}"
                            )
                        elif refresh_result.get("schema_changed"):
                            refreshed += 1
                            print(
                                "Connection Schema Refresh: refreshed "
                                f"connection_id={connection_id} user_id={connection_user_id} "
                                f"source={refresh_result.get('schema_source')} "
                                f"tables={refresh_result.get('table_count', 0)}"
                            )
                        else:
                            unchanged += 1
                    except Exception as exc:
                        failed += 1
                        logger.exception(
                            "Connection Schema Refresh failed for connection_id=%s user_id=%s",
                            connection_id,
                            connection_user_id,
                        )
                        print(
                            "Connection Schema Refresh: failed "
                            f"connection_id={connection_id} user_id={connection_user_id} error={exc}"
                        )

                duration_seconds = (datetime.now() - started_at).total_seconds()
                print(
                    "Connection Schema Refresh: complete "
                    f"connections={len(connection_refs)} refreshed={refreshed} "
                    f"unchanged={unchanged} restricted={restricted} failed={failed} "
                    f"duration_seconds={duration_seconds:.2f}"
                )
        except Exception:
            logger.exception("Connection Schema Refresh job failed")
