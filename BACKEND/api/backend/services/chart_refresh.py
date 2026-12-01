"""
Chart refresh services and helpers.
Extracted from main.py to avoid circular imports.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Union

logger = logging.getLogger(__name__)

from sqlalchemy import select, text
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from config.settings import CACHE_PREFIX_WIDGET_VALUE, REDIS_CHANNEL_ALERT_TRIGGER
from core.connection_pool import connection_pool
from models import Chart, Connection, DashboardWidget, ReportWidget
from services.cache import redis_manager
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    is_maven_db_access_allowed,
    is_maven_db_connection,
    unwrap_maven_db_restriction,
)
from services.chart_refresh_connection_skip import (
    ErrorCategory,
    classify_refresh_error,
    evaluate_dispatch_gate,
    record_connection_refresh_failure,
    record_connection_refresh_success,
    sanitize_error_message,
)
from utils.query_timeout import apply_statement_timeout, estimate_query_timeout_seconds
from utils.report_helpers import convert_decimals_for_json


def _connection_details_for_pool(connection: Connection) -> dict:
    return {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
    }


async def _clear_chart_refresh_lock(db: AsyncSession, chart_id: int) -> None:
    """Clear in-progress flags without writing a failure onto last_refresh_error."""
    await db.execute(
        text(
            """
            UPDATE charts
            SET is_refreshing = 0,
                refresh_started_at = NULL
            WHERE id = :chart_id
            """
        ),
        {"chart_id": chart_id},
    )
    await db.commit()


# Global semaphore to limit concurrent refreshes to avoid DB pool exhaustion
REFRESH_SEMAPHORE = asyncio.Semaphore(10)


async def dashboard_has_blocked_maven_charts(db: AsyncSession, dashboard_id: int) -> bool:
    """True when the dashboard has Maven-backed charts and off-hours access is blocked."""
    from core.maven_db_guard import is_maven_db_access_allowed, is_maven_db_connection

    if is_maven_db_access_allowed():
        return False

    stmt = (
        select(Connection)
        .join(Chart, Chart.connection_id == Connection.id)
        .join(DashboardWidget, DashboardWidget.chart_id == Chart.id)
        .where(
            DashboardWidget.dashboard_id == dashboard_id,
            DashboardWidget.chart_id.isnot(None),
            Chart.connection_id.isnot(None),
        )
    )
    result = await db.execute(stmt)
    for connection in result.scalars().unique():
        if is_maven_db_connection(connection):
            return True
    return False


async def assert_dashboard_manual_refresh_allowed(
    db: AsyncSession,
    dashboard_id: int,
) -> None:
    """Raise MavenDBAccessRestrictedError when manual refresh must be blocked."""
    from core.maven_db_guard import MavenDBAccessRestrictedError

    if await dashboard_has_blocked_maven_charts(db, dashboard_id):
        raise MavenDBAccessRestrictedError()


async def publish_widget_data_update(widget_id: int, value: Any):
    """
    Trigger function called after data ingestion.
    1. Updates the materialized view in Redis.
    2. Publishes a trigger event.
    """
    if not redis_manager.redis_client:
        return

    try:
        numeric_val = None

        if isinstance(value, (int, float)):
            numeric_val = float(value)
        elif isinstance(value, list) and len(value) > 0:
            first_row = value[0]
            if isinstance(first_row, dict):
                # Grab the first value that is numeric
                for k, v in first_row.items():
                    try:
                        numeric_val = float(v)
                        logger.debug(
                            "Widget value extracted widget_id=%s column=%s value=%s",
                            widget_id,
                            k,
                            numeric_val,
                        )
                        break
                    except (ValueError, TypeError):
                        continue

        if numeric_val is not None:
            # 1. Update cache (Materialized View)
            await redis_manager.redis_client.set(f"{CACHE_PREFIX_WIDGET_VALUE}{widget_id}", numeric_val)
            logger.debug(
                "Widget value cached widget_id=%s value=%s",
                widget_id,
                numeric_val,
            )

            # 2. Trigger engine
            await redis_manager.redis_client.publish(REDIS_CHANNEL_ALERT_TRIGGER, widget_id)
            logger.debug("Widget alert trigger published widget_id=%s", widget_id)
        else:
            logger.debug("No numeric widget value found widget_id=%s", widget_id)

    except Exception as e:
        logger.warning(
            "Failed to publish widget data update widget_id=%s: %s",
            widget_id,
            e,
        )


class DataRefreshService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def refresh_chart(self, chart_id: int, force: bool = False):
        """
        Refreshes a chart with Atomic Locking and Detailed Audit Logging.
        force=True bypasses the is_refreshing lock (used for first-ever seed on alert creation).
        """
        import time as _time_ref
        _refresh_start = _time_ref.time()
        logger.info(
            "CHART_REFRESH_START chart_id=%s timestamp=%s",
            chart_id,
            _refresh_start,
        )

        connection_id_for_skip: int | None = None

        # Pre-lock durable gate so sibling charts do not take the is_refreshing lock.
        # force=True (alert seed) still attempts once.
        if not force:
            pre_result = await self.db.execute(
                select(Connection)
                .join(Chart, Chart.connection_id == Connection.id)
                .where(Chart.id == chart_id)
            )
            pre_connection = pre_result.scalar_one_or_none()
            if pre_connection is not None:
                connection_id_for_skip = pre_connection.id
                if (
                    is_maven_db_connection(pre_connection)
                    and not is_maven_db_access_allowed()
                ):
                    # Dispose any warm Maven pool; do not take the refresh lock.
                    try:
                        await connection_pool.establish_connection(
                            pre_connection.id,
                            _connection_details_for_pool(pre_connection),
                        )
                    except MavenDBAccessRestrictedError:
                        pass
                    logger.info(
                        "CHART_REFRESH_RESTRICTED chart_id=%s connection_id=%s "
                        "error_code=MAVEN_DB_OFF_HOURS",
                        chart_id,
                        connection_id_for_skip,
                    )
                    return False
                gate = await evaluate_dispatch_gate(
                    connection=pre_connection,
                    redis_client=redis_manager.redis_client,
                    allow_half_open_probe=False,
                )
                if not gate.allow:
                    logger.info(
                        "CHART_REFRESH_SKIPPED_CONN chart_id=%s connection_id=%s gate=%s",
                        chart_id,
                        connection_id_for_skip,
                        gate.outcome,
                    )
                    return False

        # 1. Atomic Lock
        # force=True: skip is_refreshing check so a concurrent refresh doesn't block the initial seed
        if force:
            lock_condition = "AND sql_query IS NOT NULL"
        else:
            lock_condition = "AND is_refreshing = 0 AND sql_query IS NOT NULL"

        stmt = text(f"""
            UPDATE charts
            SET is_refreshing = 1,
                last_refresh_error = NULL,
                refresh_started_at = :now
            WHERE id = :chart_id
                {lock_condition}
        """)
        result = await self.db.execute(stmt, {"chart_id": chart_id, "now": datetime.now()})
        await self.db.commit()

        if result.rowcount == 0:
            return False
        
        try:
            # 2. Fetch Chart Details
            stmt = select(Chart).options(selectinload(Chart.connection)).where(Chart.id == chart_id)
            result = await self.db.execute(stmt)
            chart = result.scalar_one_or_none()

            if not chart:
                logger.warning("Chart refresh target not found chart_id=%s", chart_id)
                return False

            previous_data_snapshot = chart.chart_data
            executed_query = chart.sql_query

            # 3. Connection Logic
            connection = chart.connection
            connection_id_for_skip = connection.id

            if not force:
                gate = await evaluate_dispatch_gate(
                    connection=connection,
                    redis_client=redis_manager.redis_client,
                    allow_half_open_probe=False,
                )
                if not gate.allow:
                    logger.info(
                        "CHART_REFRESH_SKIPPED_CONN chart_id=%s connection_id=%s gate=%s",
                        chart_id,
                        connection.id,
                        gate.outcome,
                    )
                    chart.is_refreshing = 0
                    chart.refresh_started_at = None
                    await self.db.commit()
                    return False

            # Always re-check Maven (enqueue can cross cutoff). For Maven, always
            # call establish so warm pools are disposed when restricted.
            conn_details = _connection_details_for_pool(connection)
            needs_pool_establish = (
                connection.id not in connection_pool.pools
                or is_maven_db_connection(connection)
            )
            if needs_pool_establish:
                try:
                    established = await connection_pool.establish_connection(
                        connection.id,
                        conn_details,
                    )
                except MavenDBAccessRestrictedError:
                    logger.info(
                        "CHART_REFRESH_RESTRICTED chart_id=%s connection_id=%s "
                        "error_code=MAVEN_DB_OFF_HOURS",
                        chart_id,
                        connection.id,
                    )
                    await self.db.rollback()
                    await _clear_chart_refresh_lock(self.db, chart_id)
                    return False
                if not established:
                    raise Exception("Connection pool unavailable")

            # 4. Execute Query
            import time as _time_refresh
            _pool_check_time = _time_refresh.time()
            pool_info = connection_pool.pools.get(connection.id)
            if not pool_info:
                logger.critical(
                    f"CHART_REFRESH_POOL_UNAVAILABLE chart_id={chart_id} connection_id={connection.id} timestamp={_pool_check_time}"
                )
                raise Exception("Connection pool unavailable")
            
            def execute_sync():
                timeout_s = estimate_query_timeout_seconds(chart.sql_query)
                with pool_info["pool"].connect() as pool_conn:
                    apply_statement_timeout(pool_conn, timeout_s)
                    if connection.type.lower() == "postgresql" and connection.schema_name:
                        pool_conn.execute(text(f'SET search_path TO "{connection.schema_name}", public'))

                    result = pool_conn.execute(text(chart.sql_query))
                    return [dict(row) for row in result.mappings().all()]

            try:
                new_data = await asyncio.to_thread(execute_sync)
            except Exception as execute_exc:
                restricted = unwrap_maven_db_restriction(execute_exc)
                if restricted is not None:
                    raise restricted
                raise

            # 5. Process Data & Update JSON
            cleaned_data = await asyncio.to_thread(convert_decimals_for_json, new_data)

            # Push refreshed values to any widgets backed by this chart
            widget_stmt = select(DashboardWidget.id).where(DashboardWidget.chart_id == chart_id)
            widget_result = await self.db.execute(widget_stmt)
            widget_ids = [row[0] for row in widget_result.all()]

            logger.debug(
                "Publishing refreshed chart data chart_id=%s widgets=%s",
                chart_id,
                len(widget_ids),
            )
            
            for widget_id in widget_ids:
                await publish_widget_data_update(widget_id, cleaned_data)

            current_config = json.loads(chart.chart_data) if chart.chart_data else {}
            if isinstance(current_config, list):
                current_config = {"data": cleaned_data, "type": chart.chart_type}
            else:
                current_config["data"] = cleaned_data

            # Update the chart object
            chart.chart_data = json.dumps(current_config, default=str)
            chart.last_refreshed_at = datetime.now()

            # 6. Unlock
            chart.is_refreshing = 0
            chart.refresh_started_at = None

            await self.db.commit()

            await record_connection_refresh_success(
                self.db,
                connection.id,
                redis_client=redis_manager.redis_client,
            )

            _refresh_end = _time_ref.time()
            _refresh_duration = _refresh_end - _refresh_start
            logger.info(
                "CHART_REFRESH_SUCCESS chart_id=%s duration_s=%.2f",
                chart_id,
                _refresh_duration,
            )
            return True

        except MavenDBAccessRestrictedError:
            _refresh_end = _time_ref.time()
            logger.info(
                "CHART_REFRESH_RESTRICTED chart_id=%s duration_s=%.2f error_code=MAVEN_DB_OFF_HOURS",
                chart_id,
                _refresh_end - _refresh_start,
            )
            await self.db.rollback()
            await _clear_chart_refresh_lock(self.db, chart_id)
            return False

        except Exception as e:
            restricted = unwrap_maven_db_restriction(e)
            if restricted is not None:
                _refresh_end = _time_ref.time()
                logger.info(
                    "CHART_REFRESH_RESTRICTED chart_id=%s duration_s=%.2f error_code=MAVEN_DB_OFF_HOURS",
                    chart_id,
                    _refresh_end - _refresh_start,
                )
                await self.db.rollback()
                await _clear_chart_refresh_lock(self.db, chart_id)
                return False

            _refresh_end = _time_ref.time()
            _refresh_duration = _refresh_end - _refresh_start
            classified = classify_refresh_error(e)
            logger.error(
                "CHART_REFRESH_FAILED chart_id=%s duration_s=%.2f category=%s error=%s",
                chart_id,
                _refresh_duration,
                classified.category.value,
                classified.raw_preview,
            )

            await self.db.rollback()

            if (
                connection_id_for_skip is not None
                and classified.category == ErrorCategory.CONNECTION
            ):
                await record_connection_refresh_failure(
                    self.db,
                    connection_id_for_skip,
                    e,
                    redis_client=redis_manager.redis_client,
                )

            safe_chart_error = sanitize_error_message(e, max_len=500)
            error_stmt = text("""
                UPDATE charts
                SET is_refreshing = 0,
                    last_refresh_error = :error,
                    refresh_started_at = NULL
                WHERE id = :chart_id
            """)
            await self.db.execute(
                error_stmt,
                {"chart_id": chart_id, "error": safe_chart_error},
            )
            await self.db.commit()
            return False

    async def refresh_dashboard_stream(self, dashboard_id: int):
        """
        Refreshes dashboard charts in parallel and yields progress events (SSE).
        """
        if await dashboard_has_blocked_maven_charts(self.db, dashboard_id):
            from core.maven_db_guard import format_maven_db_restricted_sse_event

            yield format_maven_db_restricted_sse_event()
            return

        # 1. Fetch all widgets with charts
        stmt = select(DashboardWidget).where(
            DashboardWidget.dashboard_id == dashboard_id,
            DashboardWidget.chart_id.isnot(None)
        )
        result = await self.db.execute(stmt)
        widgets = result.scalars().all()

        # Deduplicate chart IDs
        unique_chart_ids = list({w.chart_id for w in widgets})
        total_charts = len(unique_chart_ids)

        if total_charts == 0:
            yield f"data: {json.dumps({'status': 'complete', 'message': 'No charts to refresh'})}\n\n"
            return

        # 2. Yield Initial Status
        yield f"data: {json.dumps({'status': 'start', 'total': total_charts, 'completed': 0})}\n\n"

        # 3. Create Tasks
        tasks = [process_scheduled_chart_refresh(cid) for cid in unique_chart_ids]

        # 4. Stream Results as they complete
        completed_count = 0
        failed_count = 0

        for coro in asyncio.as_completed(tasks):
            try:
                # Wait for the next task to finish
                res = await coro
                completed_count += 1

                is_success = not isinstance(res, Exception) and res is not False
                if not is_success:
                    failed_count += 1

                # Construct progress payload
                payload = {
                    "status": "progress",
                    "total": total_charts,
                    "completed": completed_count,
                    "percent": round((completed_count / total_charts) * 100),
                    "success": is_success
                }
                yield f"data: {json.dumps(payload)}\n\n"

            except Exception as e:
                logger.error(f"Stream error during dashboard refresh: {e}")
                completed_count += 1
                failed_count += 1

        # 5. Yield Final Completion Event
        final_payload = {
            "status": "complete",
            "total": total_charts,
            "failed": failed_count,
            "message": "Dashboard refresh complete"
        }
        yield f"data: {json.dumps(final_payload)}\n\n"

    async def refresh_report(self, report_id: int):
        """
        Refreshes all widgets in a report in PARALLEL batches.
        """
        # Find all charts associated with this report
        stmt = select(ReportWidget).where(
            ReportWidget.report_id == report_id,
            ReportWidget.chart_id.isnot(None)
        )
        result = await self.db.execute(stmt)
        widgets = result.scalars().all()

        unique_chart_ids = list({w.chart_id for w in widgets})
        if not unique_chart_ids:
            return 0

        logger.info(f"Starting parallel refresh for {len(unique_chart_ids)} charts in Report {report_id}")

        tasks = [process_scheduled_chart_refresh(cid) for cid in unique_chart_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        refreshed_count = sum(1 for r in results if r is True)

        logger.info(f"Report refresh complete. {refreshed_count}/{len(unique_chart_ids)} charts refreshed.")
        return refreshed_count


async def process_scheduled_chart_refresh(chart_id: int) -> Union[bool, Exception]:
    """
    Helper for the scheduler.
    Frozen charts (their connection was soft-deleted) are silently skipped.
    """
    async with REFRESH_SEMAPHORE:
        # Use one bounded session lifecycle per chart task.
        # Keeping both the frozen-check and refresh in the same context avoids
        # bursty pre-check sessions that can pressure the async pool.
        async with db_manager.SessionLocal() as db:
            try:
                check_result = await db.execute(
                    select(Chart.is_frozen).where(Chart.id == chart_id)
                )
                row = check_result.scalar_one_or_none()
                if row is None:
                    return False  # Chart doesn't exist
                if row == 1:
                    logger.debug(f"Scheduler: Chart {chart_id} is frozen (connection deleted). Skipping refresh.")
                    return False

                service = DataRefreshService(db)
                return await service.refresh_chart(chart_id)
            except Exception as e:
                return e


async def run_chart_refresh_task(chart_id: int, force: bool = False):
    """Creates a fresh DB session for the background task."""
    async with db_manager.SessionLocal() as db:
        service = DataRefreshService(db)
        await service.refresh_chart(chart_id, force=force)


async def run_dashboard_refresh_task(dashboard_id: int):
    """
    Refreshes all charts in a dashboard in PARALLEL using isolated sessions.
    """
    chart_ids = []

    # 1. Fetch all chart IDs for this dashboard (Quick read-only session)
    async with db_manager.SessionLocal() as db:
        stmt = select(DashboardWidget.chart_id).where(
            DashboardWidget.dashboard_id == dashboard_id,
            DashboardWidget.chart_id.isnot(None)
        )
        result = await db.execute(stmt)
        # Filter out None values just in case
        chart_ids = [row for row in result.scalars().all() if row]

    if not chart_ids:
        logger.info(f"Dashboard {dashboard_id} has no charts to refresh.")
        return

    logger.info(f"Triggering parallel refresh for {len(chart_ids)} charts in Dashboard {dashboard_id}")

    tasks = [process_scheduled_chart_refresh(cid) for cid in chart_ids]

    # 3. Wait for all to complete
    await asyncio.gather(*tasks, return_exceptions=True)

    logger.info(f"Dashboard {dashboard_id} refresh complete.")


async def run_report_refresh_task(report_id: int):
    """Creates a fresh DB session for the report background task."""
    async with db_manager.SessionLocal() as db:
        service = DataRefreshService(db)
        await service.refresh_report(report_id)
