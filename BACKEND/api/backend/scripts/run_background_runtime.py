import asyncio
import logging
import signal
import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from core.runtime_role import (
    get_app_runtime_role,
    is_api_runtime_role,
    is_background_runtime_role,
)
from services.runtime_bootstrap import (
    initialize_application_runtime,
    shutdown_application_runtime,
)


logger = logging.getLogger(__name__)


async def _run_background_runtime() -> None:
    runtime_role = get_app_runtime_role()
    if not is_background_runtime_role(runtime_role):
        raise RuntimeError(
            "Background runtime runner requires APP_RUNTIME_ROLE=scheduler "
            f"(or all). Current value: {runtime_role}"
        )

    logger.info("Starting background runtime with APP_RUNTIME_ROLE=%s", runtime_role)
    runtime_state = await initialize_application_runtime(
        enable_background_jobs=True,
        enable_vector_bootstrap=is_api_runtime_role(runtime_role),
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        await shutdown_application_runtime(runtime_state)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    asyncio.run(_run_background_runtime())


if __name__ == "__main__":
    main()
