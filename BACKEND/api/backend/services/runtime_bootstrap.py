import asyncio
import logging
from dataclasses import dataclass

from sqlalchemy import text

from config.database import db_manager
from config.settings import (
    CHART_REFRESH_MISFIRE_GRACE_SECONDS,
    CHART_REFRESH_SCHEDULER_ENABLED,
    CHART_REFRESH_SCHEDULER_SECONDS,
    CONNECTION_SCHEMA_REFRESH_MAX_INSTANCES,
    CONNECTION_SCHEMA_REFRESH_SECONDS,
    KB_RUN_RECOVERY_INTERVAL_SECONDS,
    METAKB_RUN_RECOVERY_SECONDS,
)
from core.connection_pool import connection_pool
from core.runtime_role import is_api_runtime_role
from services.alert_monitor import reload_alerts_to_redis, run_alert_cooldown_monitor
from services.cache import redis_manager
from services.email import AlertEmailService
from services.runtime_settings import refresh_runtime_settings_cache
from services.job_queue import is_celery_job_backend
from services.scheduled_tasks import (
    register_scheduler_event_listeners,
    run_connection_schema_refresh_scheduler,
    run_doc_intel_lifecycle_scheduler,
    run_kb_run_recovery_scheduler,
    run_metakb_claim_due_runs_scheduler,
    run_metakb_drain_events_scheduler,
    run_metakb_recover_runs_scheduler,
    run_scheduler_job,
    run_vector_outbox_drain_scheduler,
    scheduler,
)


logger = logging.getLogger(__name__)

# The module logger alone is not enough here: nothing else configures the
# root logger when uvicorn is launched as `main:app` (it is, in compose.yml),
# so `logger.info` in this module reaches no handler and startup logging is
# invisible in container output. The warmup in particular must not fail
# silently -- a warmup that quietly does nothing looks exactly like one that
# worked, and the symptom only shows up as a slow first answer. Given its own
# stderr handler, following `proactive_engine.tracing.install_engine_logger`.
_warmup_logger = logging.getLogger("services.runtime_bootstrap.warmup")
_warmup_logger.setLevel(logging.INFO)
_warmup_logger.propagate = False
if not any(getattr(h, "_doc_answer_warmup", False) for h in _warmup_logger.handlers):
    _warmup_handler = logging.StreamHandler()
    _warmup_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    _warmup_handler._doc_answer_warmup = True  # type: ignore[attr-defined]
    _warmup_logger.addHandler(_warmup_handler)


@dataclass
class RuntimeBootstrapState:
    alert_monitor_task: asyncio.Task | None = None
    scheduler_started: bool = False


def _start_background_scheduler() -> bool:
    if scheduler.running:
        logger.info("Background scheduler already running; skipping duplicate start.")
        return False

    logger.info(
        "Background job execution backend: %s",
        "celery" if is_celery_job_backend() else "inline",
    )

    if CHART_REFRESH_SCHEDULER_ENABLED:
        logger.info(
            "Starting Data Scheduler with interval=%ss...",
            CHART_REFRESH_SCHEDULER_SECONDS,
        )
        scheduler.add_job(
            run_scheduler_job,
            "interval",
            seconds=CHART_REFRESH_SCHEDULER_SECONDS,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
            id="chart_refresh_scheduler",
            replace_existing=True,
        )
    else:
        logger.info(
            "Chart refresh scheduler is disabled. "
            "Set CHART_REFRESH_SCHEDULER_ENABLED=true to enable it."
        )

    logger.info(
        "Connection Metadata Cache Sync scheduler is disabled. "
        "Redis metadata refresh now happens inline when table metadata changes."
    )

    if CONNECTION_SCHEMA_REFRESH_SECONDS > 0:
        logger.info("Starting Connection Schema Refresh job...")
        scheduler.add_job(
            run_connection_schema_refresh_scheduler,
            "interval",
            seconds=CONNECTION_SCHEMA_REFRESH_SECONDS,
            max_instances=CONNECTION_SCHEMA_REFRESH_MAX_INSTANCES,
            coalesce=True,
            misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
            id="connection_schema_refresh_scheduler",
            replace_existing=True,
        )
    else:
        logger.info(
            "Connection Schema Refresh job is disabled. "
            "Set CONNECTION_SCHEMA_REFRESH_SECONDS > 0 to enable it."
        )

    logger.info("Starting KB Vector Outbox Drain scheduler...")
    scheduler.add_job(
        run_vector_outbox_drain_scheduler,
        "interval",
        minutes=5,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
        id="vector_outbox_drain_scheduler",
        replace_existing=True,
    )

    logger.info("Starting durable KB run recovery scheduler...")
    scheduler.add_job(
        run_kb_run_recovery_scheduler,
        "interval",
        seconds=KB_RUN_RECOVERY_INTERVAL_SECONDS,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
        id="kb_run_recovery_scheduler",
        replace_existing=True,
    )

    logger.info("Starting MetaKB outbox drain scheduler...")
    scheduler.add_job(
        run_metakb_drain_events_scheduler,
        "interval",
        minutes=1,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
        id="metakb_outbox_drain_scheduler",
        replace_existing=True,
    )

    logger.info("Starting MetaKB due-run claimer scheduler...")
    scheduler.add_job(
        run_metakb_claim_due_runs_scheduler,
        "interval",
        minutes=1,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
        id="metakb_claim_due_runs_scheduler",
        replace_existing=True,
    )

    logger.info("Starting MetaKB run recovery scheduler...")
    scheduler.add_job(
        run_metakb_recover_runs_scheduler,
        "interval",
        seconds=METAKB_RUN_RECOVERY_SECONDS,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
        id="metakb_run_recovery_scheduler",
        replace_existing=True,
    )

    logger.info("Starting Doc Intel lifecycle scheduler (hourly)...")
    scheduler.add_job(
        run_doc_intel_lifecycle_scheduler,
        "interval",
        hours=1,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CHART_REFRESH_MISFIRE_GRACE_SECONDS,
        id="doc_intel_lifecycle_scheduler",
        replace_existing=True,
    )

    register_scheduler_event_listeners()
    scheduler.start()
    return True


async def _sync_spicepod_on_startup() -> None:
    """Spice's spicepod lives on a shared volume that is only rewritten on group
    changes; rebuild it at boot so federated datasets survive restarts."""
    try:
        from services.connection_groups.spice_sync import sync_runtime_spicepod_safe

        async with db_manager.SessionLocal() as db:
            result = await sync_runtime_spicepod_safe(db)
        logger.info(
            "Spicepod startup sync status=%s datasets=%s reason=%s",
            result.get("status"),
            result.get("datasets"),
            result.get("reason"),
        )
    except Exception as exc:
        logger.warning("Spicepod startup sync failed: %s", exc)


async def _warm_document_answer_llm() -> None:
    """Build the document-answer LLM client at boot, off the request path.

    The first document answer in a fresh process paid ~37s before it could
    send anything, and it was all client construction: importing
    `langchain_openai` pulls in the `openai` SDK, whose type registry alone
    is ~17s, and `validate_environment` adds ~10s more. Every later answer
    in that process was unaffected.

    That would be a one-off cost per deploy if it happened once. It does
    not: the dev server runs uvicorn with `--reload`, so *any* code edit
    restarts the app and the next question pays the 37s again. The cost is
    therefore worth moving off the request path.

    Built in a thread because the client construction is blocking
    (pydantic validation, module imports) and this coroutine runs on the
    app's event loop.
    """
    try:
        await asyncio.to_thread(_build_document_answer_llm)
    except Exception as exc:  # noqa: BLE001
        _warmup_logger.warning("Document answer LLM warmup failed: %s", exc)


def _build_document_answer_llm() -> None:
    from document_intelligence.llm_answer import default_answer_llm

    model = default_answer_llm()
    _warmup_logger.info(
        "Document answer LLM warm: model=%s",
        str(getattr(model, "model_name", None) or getattr(model, "model", "") or "?"),
    )


async def initialize_application_runtime(
    *,
    enable_background_jobs: bool,
    enable_vector_bootstrap: bool = True,
) -> RuntimeBootstrapState:
    logger.info("Connecting to database...")
    await db_manager.initialize_connection()
    logger.info("Database connection initialized.")

    try:
        await refresh_runtime_settings_cache()
        logger.info("Runtime settings cache initialized.")
    except Exception as exc:
        logger.warning("Runtime settings cache initialization skipped: %s", exc)

    logger.info(
        "Startup schema mutations are disabled. Apply SQL migrations explicitly before runtime boot."
    )
    try:
        async with db_manager.engine.begin() as conn:
            try:
                await conn.execute(
                    text("UPDATE charts SET is_refreshing = 0 WHERE is_refreshing = 1")
                )
            except Exception as exc:
                logger.warning("Could not reset chart refresh flags: %s", exc)

        logger.info("Startup runtime state checks completed successfully.")
    except Exception as exc:
        logger.error("Database startup initialization issue: %s", exc)

    if enable_vector_bootstrap:
        try:
            from services.feedback_rules import (
                init_qdrant_collection as init_feedback_collection,
            )
            from services.vector_db import (
                init_qdrant_collection as init_sql_context_collection,
            )

            init_sql_context_collection()
            await init_feedback_collection()
            logger.info("Qdrant collections safely initialized.")
        except Exception as exc:
            logger.warning(
                "Qdrant initialization failed (collections will skip setup): %s",
                exc,
            )
    else:
        logger.info("Qdrant initialization skipped for this runtime role.")

    logger.info("Connecting to Redis...")
    await redis_manager.connect()
    logger.info("Redis connection initialized.")

    if enable_vector_bootstrap:
        asyncio.create_task(_sync_spicepod_on_startup())

    # Only roles that serve document answers pay for this, and it runs in the
    # background so it cannot delay readiness.
    if is_api_runtime_role():
        asyncio.create_task(_warm_document_answer_llm())

    state = RuntimeBootstrapState()
    if not enable_background_jobs:
        logger.info("Background schedulers and monitors are disabled for this runtime role.")
        logger.info("ML assets configured for lazy loading.")
        return state

    if redis_manager.redis_client:
        async with db_manager.SessionLocal() as db:
            await reload_alerts_to_redis(db)

        logger.info("Starting Alert Cooldown Monitor...")
        state.alert_monitor_task = asyncio.create_task(
            run_alert_cooldown_monitor(AlertEmailService.send_alert_email)
        )
    else:
        logger.warning("Redis unavailable; alert cooldown monitor will not start.")

    state.scheduler_started = _start_background_scheduler()
    logger.info("ML assets configured for lazy loading.")
    return state


async def shutdown_application_runtime(state: RuntimeBootstrapState) -> None:
    import core.alert_engine as alert_engine_module

    if state.scheduler_started and scheduler.running:
        logger.info("Stopping Scheduler...")
        scheduler.shutdown()

    if state.alert_monitor_task:
        logger.info("Stopping Alert Cooldown Monitor...")
        state.alert_monitor_task.cancel()
        try:
            await state.alert_monitor_task
        except asyncio.CancelledError:
            pass

    if alert_engine_module.alert_engine:
        await alert_engine_module.alert_engine.stop()

    await redis_manager.close()

    if db_manager.engine:
        await db_manager.engine.dispose()
        logger.info("Database engine disposed.")

    if connection_pool:
        await connection_pool.shutdown()
        logger.info("External connection pools closed.")
