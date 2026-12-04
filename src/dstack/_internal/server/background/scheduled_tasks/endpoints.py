"""Periodic Endpoint Controller reconciliation + quarantine clearing."""

from dstack._internal.server import settings
from dstack._internal.server.services.endpoints.reconciliation import (
    process_endpoint_quarantines,
    reconcile_endpoint_routes,
)
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def process_endpoint_routes() -> None:
    if not settings.ENDPOINTS_ENABLED:
        return
    try:
        count = await reconcile_endpoint_routes()
        if count:
            logger.debug("Reconciled %s endpoint route(s)", count)
        cleared = await process_endpoint_quarantines()
        if cleared:
            logger.debug("Cleared %s quarantined endpoint(s)", cleared)
    except Exception:
        logger.exception("Endpoint route reconciliation failed")
