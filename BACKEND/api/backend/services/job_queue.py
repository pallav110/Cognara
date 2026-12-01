import logging

from celery import Celery
from celery.schedules import crontab
from kombu import Exchange, Queue

from config.settings import (
    CELERY_BROKER_URL,
    CELERY_RESULT_BACKEND,
    CELERY_TASK_SOFT_TIME_LIMIT_SECONDS,
    CELERY_TASK_TIME_LIMIT_SECONDS,
    JOB_EXECUTION_BACKEND,
)


logger = logging.getLogger(__name__)


BACKGROUND_QUEUE_NAMES = (
    "general",
    "chart_refresh",
    "report_email",
    "schema_refresh",
    "kb_build",
    "metakb_sync",
    "feedback_regen",
    "feedback_graph",
    "document_summary",
    "company_onboarding",
    "doc_intel_ingest",
)

AGENT_PIPELINE_QUEUE_NAMES = (
    "agent_plan",
    "agent_execute",
    "agent_validate",
    "agent_repair",
    "agent_memory",
    "agent_notify",
)

DEFAULT_WORKER_QUEUE_NAMES = BACKGROUND_QUEUE_NAMES + AGENT_PIPELINE_QUEUE_NAMES

_BACKGROUND_EXCHANGE = Exchange("background", type="direct", durable=True)
_BACKGROUND_DLX = Exchange("background.dlx", type="direct", durable=True)
_AGENT_EXCHANGE = Exchange("agent_pipeline", type="direct", durable=True)
_AGENT_DLX = Exchange("agent_pipeline.dlx", type="direct", durable=True)


def _primary_queue(
    *,
    name: str,
    exchange: Exchange,
    dead_letter_exchange: Exchange,
    priority_enabled: bool = True,
) -> Queue:
    queue_arguments = {
        "x-dead-letter-exchange": dead_letter_exchange.name,
        "x-dead-letter-routing-key": f"{name}.dead",
    }
    if priority_enabled:
        queue_arguments["x-max-priority"] = 10
    return Queue(
        name,
        exchange=exchange,
        routing_key=name,
        durable=True,
        queue_arguments=queue_arguments,
    )


def _dead_letter_queue(
    *,
    name: str,
    exchange: Exchange,
) -> Queue:
    return Queue(
        f"{name}.dead",
        exchange=exchange,
        routing_key=f"{name}.dead",
        durable=True,
    )


CELERY_TASK_QUEUES = tuple(
    list(
        _primary_queue(
            name=name,
            exchange=_BACKGROUND_EXCHANGE,
            dead_letter_exchange=_BACKGROUND_DLX,
        )
        for name in BACKGROUND_QUEUE_NAMES
    )
    + list(
        _primary_queue(
            name=name,
            exchange=_AGENT_EXCHANGE,
            dead_letter_exchange=_AGENT_DLX,
        )
        for name in AGENT_PIPELINE_QUEUE_NAMES
    )
    + list(
        _dead_letter_queue(name=name, exchange=_BACKGROUND_DLX)
        for name in BACKGROUND_QUEUE_NAMES
    )
    + list(
        _dead_letter_queue(name=name, exchange=_AGENT_DLX)
        for name in AGENT_PIPELINE_QUEUE_NAMES
    )
)


celery_app = Celery(
    "spxbiai_background_jobs",
    broker=CELERY_BROKER_URL,
    backend=CELERY_RESULT_BACKEND,
    include=["services.job_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    result_expires=3600,
    task_ignore_result=True,
    task_track_started=True,
    task_send_sent_event=True,
    worker_send_task_events=True,
    task_acks_late=True,
    task_create_missing_queues=False,
    worker_prefetch_multiplier=1,
    task_default_queue="general",
    task_default_exchange=_BACKGROUND_EXCHANGE.name,
    task_default_exchange_type="direct",
    task_time_limit=CELERY_TASK_TIME_LIMIT_SECONDS,
    task_soft_time_limit=CELERY_TASK_SOFT_TIME_LIMIT_SECONDS,
    broker_connection_retry_on_startup=True,
    broker_heartbeat=30,
    task_queues=CELERY_TASK_QUEUES,
    task_routes={
        "background.refresh_chart": {
            "queue": "chart_refresh",
            "routing_key": "chart_refresh",
        },
        "background.send_report_email": {
            "queue": "report_email",
            "routing_key": "report_email",
        },
        "background.send_dashboard_email": {
            "queue": "report_email",
            "routing_key": "report_email",
        },
        "background.refresh_connection_schema": {
            "queue": "schema_refresh",
            "routing_key": "schema_refresh",
        },
        "background.build_knowledge_base": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_segment_a": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_segment_b1": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_hitl_display_rewrite": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_final_review_snapshot": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_final_review_display_rewrite": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_hitl_answer_batch": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_final_review_submit": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_segment_b2": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.run_kb_segment_c": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.process_kb_vector_outbox": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.regenerate_feedback_candidates": {
            "queue": "feedback_regen",
            "routing_key": "feedback_regen",
        },
        "background.rebuild_feedback_connection_summary": {
            "queue": "feedback_regen",
            "routing_key": "feedback_regen",
        },
        "background.apply_feedback_to_graph": {
            "queue": "feedback_graph",
            "routing_key": "feedback_graph",
        },
        "background.summarize_document": {
            "queue": "document_summary",
            "routing_key": "document_summary",
        },
        "background.rebuild_company_summary": {
            "queue": "document_summary",
            "routing_key": "document_summary",
        },
        "background.doc_intel_enrich": {
            "queue": "document_summary",
            "routing_key": "document_summary",
        },
        "background.company_onboarding_ingest": {
            "queue": "company_onboarding",
            "routing_key": "company_onboarding",
        },
        "background.drain_vector_outbox": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.drain_kb_evaluation_reruns": {
            "queue": "kb_build",
            "routing_key": "kb_build",
        },
        "background.metakb_run_sync": {
            "queue": "metakb_sync",
            "routing_key": "metakb_sync",
        },
        "background.metakb_drain_events": {
            "queue": "metakb_sync",
            "routing_key": "metakb_sync",
        },
        "background.metakb_claim_due_runs": {
            "queue": "metakb_sync",
            "routing_key": "metakb_sync",
        },
        "background.metakb_recover_runs": {
            "queue": "metakb_sync",
            "routing_key": "metakb_sync",
        },
        # Reserved queue lanes for the future agentic pipeline.
        "agent.plan": {
            "queue": "agent_plan",
            "routing_key": "agent_plan",
        },
        "agent.execute": {
            "queue": "agent_execute",
            "routing_key": "agent_execute",
        },
        "agent.validate": {
            "queue": "agent_validate",
            "routing_key": "agent_validate",
        },
        "agent.repair": {
            "queue": "agent_repair",
            "routing_key": "agent_repair",
        },
        "agent.memory": {
            "queue": "agent_memory",
            "routing_key": "agent_memory",
        },
        "agent.notify": {
            "queue": "agent_notify",
            "routing_key": "agent_notify",
        },
    },
    beat_schedule={
        "drain-vector-outbox-every-5-min": {
            "task": "background.drain_vector_outbox",
            "schedule": crontab(minute="*/5"),
            "args": (50, 10),
        },
        "drain-kb-evaluation-reruns-every-5-min": {
            "task": "background.drain_kb_evaluation_reruns",
            "schedule": crontab(minute="*/5"),
            "args": (20,),
        },
        "doc-intel-lifecycle-hourly": {
            "task": "background.doc_intel_lifecycle",
            "schedule": crontab(minute=17),
        },
    },
)


def get_default_worker_queues_csv() -> str:
    return ",".join(DEFAULT_WORKER_QUEUE_NAMES)


def is_celery_job_backend() -> bool:
    return JOB_EXECUTION_BACKEND == "celery"
