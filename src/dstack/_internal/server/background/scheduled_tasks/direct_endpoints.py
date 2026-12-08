"""Periodic Direct-Origin health, reconcile, recovery (Postgres only)."""

from dstack._internal.server import settings
from dstack._internal.server.db import is_db_postgres
from dstack._internal.server.services.direct_endpoints.health_worker import (
    retain_health_history,
    run_local_health_pass,
    run_public_health_pass,
)
from dstack._internal.server.services.direct_endpoints.reconciliation import (
    process_direct_endpoint_quarantines,
    reconcile_direct_endpoint_routes,
)
from dstack._internal.server.services.direct_endpoints.recovery import list_recovering_endpoints
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


def _enabled() -> bool:
    return bool(settings.DIRECT_ORIGINS_ENABLED and is_db_postgres())


async def process_direct_origin_health() -> None:
    """DirectOriginHealthPipeline tick (local + public)."""
    if not _enabled():
        return
    try:
        local_n = await run_local_health_pass()
        public_n = await run_public_health_pass()
        if local_n or public_n:
            logger.debug(
                "Direct-Origin health checked local=%s public=%s", local_n, public_n
            )
    except Exception:
        logger.exception("Direct-Origin health pass failed")


async def process_direct_origin_reconcile() -> None:
    """DirectOriginReconcilePipeline tick."""
    if not _enabled():
        return
    try:
        n = await reconcile_direct_endpoint_routes()
        cleared = await process_direct_endpoint_quarantines()
        if n or cleared:
            logger.debug(
                "Direct-Origin reconcile=%s quarantine_cleared=%s", n, cleared
            )
    except Exception:
        logger.exception("Direct-Origin reconcile failed")


async def process_direct_origin_recovery() -> None:
    """DirectOriginRecoveryPipeline tick — ownership preserved; re-activate."""
    if not _enabled():
        return
    try:
        recovering = await list_recovering_endpoints()
        if not recovering:
            return
        # Re-run reconcile/activate for recovering endpoints (never release)
        n = await reconcile_direct_endpoint_routes()
        logger.debug(
            "Direct-Origin recovery tick: recovering=%s reconcile=%s",
            len(recovering),
            n,
        )
    except Exception:
        logger.exception("Direct-Origin recovery failed")


async def process_direct_origin_health_retention() -> None:
    if not _enabled():
        return
    try:
        deleted = await retain_health_history(days=7)
        if deleted:
            logger.debug("Direct-Origin health history deleted=%s", deleted)
    except Exception:
        logger.exception("Direct-Origin health retention failed")
