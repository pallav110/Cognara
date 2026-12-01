import logging
from time import time

from config.settings import CHART_REFRESH_DISPATCH_LOCK_SECONDS


logger = logging.getLogger(__name__)


def chart_refresh_dispatch_key(chart_id: int) -> str:
    return f"chart_refresh:dispatched:{chart_id}"


async def acquire_chart_refresh_dispatch_lock(redis_client, chart_id: int) -> bool:
    if redis_client is None:
        return True

    try:
        return bool(
            await redis_client.set(
                chart_refresh_dispatch_key(chart_id),
                str(time()),
                nx=True,
                ex=CHART_REFRESH_DISPATCH_LOCK_SECONDS,
            )
        )
    except Exception:
        logger.warning(
            "Chart refresh dispatch lock unavailable for chart_id=%s; dispatching fail-open.",
            chart_id,
            exc_info=True,
        )
        return True


async def release_chart_refresh_dispatch_lock(redis_client, chart_id: int) -> None:
    if redis_client is None:
        return

    try:
        await redis_client.delete(chart_refresh_dispatch_key(chart_id))
    except Exception:
        logger.warning(
            "Could not release chart refresh dispatch lock for chart_id=%s.",
            chart_id,
            exc_info=True,
        )
