import os
import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from config.settings import CELERY_WORKER_CONCURRENCY
from services.job_queue import celery_app, get_default_worker_queues_csv


def _positive_int_from_env(name: str) -> int | None:
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        return None
    value = int(raw_value)
    return value if value > 0 else None


def main() -> None:
    queues = os.getenv(
        "CELERY_WORKER_QUEUES",
        get_default_worker_queues_csv(),
    )
    hostname = os.getenv("CELERY_WORKER_HOSTNAME", "spxbiai-worker@%h")
    argv = [
        "worker",
        "--loglevel=INFO",
        "--queues",
        queues,
        "--concurrency",
        str(CELERY_WORKER_CONCURRENCY),
        "--hostname",
        hostname,
    ]
    max_tasks_per_child = _positive_int_from_env(
        "CELERY_WORKER_MAX_TASKS_PER_CHILD"
    )
    if max_tasks_per_child is not None:
        argv.extend(["--max-tasks-per-child", str(max_tasks_per_child)])

    max_memory_per_child_kb = _positive_int_from_env(
        "CELERY_WORKER_MAX_MEMORY_PER_CHILD_KB"
    )
    if max_memory_per_child_kb is not None:
        argv.extend(["--max-memory-per-child", str(max_memory_per_child_kb)])

    celery_app.worker_main(argv)


if __name__ == "__main__":
    main()
