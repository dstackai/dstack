from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from dstack._internal.core.models.backends.orphans import OrphanCleanupMode
from dstack._internal.server import settings
from dstack._internal.server.background.scheduled_tasks.direct_endpoints import (
    process_direct_origin_health,
    process_direct_origin_health_retention,
    process_direct_origin_reconcile,
    process_direct_origin_recovery,
)
from dstack._internal.server.background.scheduled_tasks.endpoints import process_endpoint_routes
from dstack._internal.server.background.scheduled_tasks.events import delete_events
from dstack._internal.server.background.scheduled_tasks.gateways import (
    init_gateways_in_background,
    process_gateways_connections,
)
from dstack._internal.server.background.scheduled_tasks.idle_volumes import (
    process_idle_volumes,
)
from dstack._internal.server.background.scheduled_tasks.instance_healthchecks import (
    delete_instance_healthchecks,
)
from dstack._internal.server.background.scheduled_tasks.metrics import (
    collect_metrics,
    delete_metrics,
)
from dstack._internal.server.background.scheduled_tasks.offers_catalog import (
    preload_offers_catalog,
)
from dstack._internal.server.background.scheduled_tasks.orphan_cleanup_enrollment import (
    enroll_backends_in_orphan_cleanup,
)
from dstack._internal.server.background.scheduled_tasks.probes import process_probes
from dstack._internal.server.background.scheduled_tasks.prometheus_metrics import (
    collect_prometheus_metrics,
    delete_prometheus_metrics,
)
from dstack._internal.server.services.backends.cache import close_unused_backends

_scheduler = AsyncIOScheduler()


def get_scheduler() -> AsyncIOScheduler:
    return _scheduler


def start_scheduled_tasks() -> AsyncIOScheduler:
    """
    Start periodic tasks triggered by `apscheduler` at specific times/intervals.
    Suitable for tasks that run infrequently and don't need to lock rows for a long time.
    """
    # DateTrigger() to run one-time init tasks immediately.
    _scheduler.add_job(init_gateways_in_background, DateTrigger(), max_instances=1)
    # Pre-load catalog offers both on server start and before catalog needs reload (15m).
    _scheduler.add_job(preload_offers_catalog, DateTrigger(), max_instances=1)
    _scheduler.add_job(preload_offers_catalog, IntervalTrigger(minutes=10), max_instances=1)
    _scheduler.add_job(process_probes, IntervalTrigger(seconds=3, jitter=1))
    _scheduler.add_job(collect_metrics, IntervalTrigger(seconds=10), max_instances=1)
    _scheduler.add_job(delete_metrics, IntervalTrigger(minutes=5), max_instances=1)
    _scheduler.add_job(delete_events, IntervalTrigger(minutes=7), max_instances=1)
    _scheduler.add_job(process_gateways_connections, IntervalTrigger(seconds=15))
    _scheduler.add_job(close_unused_backends, IntervalTrigger(minutes=1), max_instances=1)
    _scheduler.add_job(
        process_idle_volumes, IntervalTrigger(seconds=60, jitter=10), max_instances=1
    )
    _scheduler.add_job(delete_instance_healthchecks, IntervalTrigger(minutes=5), max_instances=1)
    if settings.ORPHAN_CLEANUP_MODE != OrphanCleanupMode.OFF:
        _scheduler.add_job(
            enroll_backends_in_orphan_cleanup,
            IntervalTrigger(seconds=settings.ORPHAN_CLEANUP_ENROLLMENT_INTERVAL_SECONDS),
            max_instances=1,
        )
    if settings.ENABLE_PROMETHEUS_METRICS:
        _scheduler.add_job(
            collect_prometheus_metrics, IntervalTrigger(seconds=10), max_instances=1
        )
        _scheduler.add_job(delete_prometheus_metrics, IntervalTrigger(minutes=5), max_instances=1)
    if settings.ENDPOINTS_ENABLED:
        _scheduler.add_job(
            process_endpoint_routes, IntervalTrigger(seconds=5, jitter=1), max_instances=1
        )
    if settings.DIRECT_ORIGINS_ENABLED:
        # DirectOriginHealthPipeline / ReconcilePipeline / RecoveryPipeline (P0 scheduled ticks)
        _scheduler.add_job(
            process_direct_origin_health,
            IntervalTrigger(
                seconds=settings.DIRECT_ORIGIN_HEALTH_LOCAL_INTERVAL_SECONDS, jitter=2
            ),
            max_instances=1,
        )
        _scheduler.add_job(
            process_direct_origin_reconcile,
            IntervalTrigger(seconds=15, jitter=2),
            max_instances=1,
        )
        _scheduler.add_job(
            process_direct_origin_recovery,
            IntervalTrigger(seconds=30, jitter=2),
            max_instances=1,
        )
        _scheduler.add_job(
            process_direct_origin_health_retention,
            IntervalTrigger(hours=6),
            max_instances=1,
        )
    _scheduler.start()
    return _scheduler
