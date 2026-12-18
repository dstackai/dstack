from dstack._internal.core.backends.features import get_backends_with_resource_listing_support
from dstack._internal.core.errors import BackendError, NotYetTerminated
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import OrphanCleanupMode
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.server import settings
from dstack._internal.server.background.pipeline_tasks.base import NOW_PLACEHOLDER
from dstack._internal.server.background.pipeline_tasks.instances.common import (
    ProcessResult,
    get_termination_deadline,
    next_termination_retry_at,
    set_status_update,
)
from dstack._internal.server.models import InstanceModel
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.services.instances import get_instance_provisioning_data
from dstack._internal.server.services.ssh_targets.instances import get_instance_owner
from dstack._internal.server.services.ssh_targets.pool import get_ssh_connection_pool
from dstack._internal.utils.common import get_current_datetime, run_async
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def terminate_instance(instance_model: InstanceModel) -> ProcessResult:
    result = ProcessResult()
    now = get_current_datetime()
    if (
        instance_model.last_termination_retry_at is not None
        and next_termination_retry_at(instance_model.last_termination_retry_at) > now
    ):
        return result

    job_provisioning_data = get_instance_provisioning_data(instance_model)
    if job_provisioning_data is not None and job_provisioning_data.backend != BackendType.REMOTE:
        try:
            await _terminate_in_backend(instance_model, job_provisioning_data)
        except Exception as exc:
            first_retry_at = instance_model.first_termination_retry_at
            if first_retry_at is None:
                first_retry_at = now
                result.instance_update_map["first_termination_retry_at"] = NOW_PLACEHOLDER
            result.instance_update_map["last_termination_retry_at"] = NOW_PLACEHOLDER
            if next_termination_retry_at(now) < get_termination_deadline(first_retry_at):
                if isinstance(exc, NotYetTerminated):
                    logger.debug(
                        "Instance %s termination in progress: %s",
                        instance_model.name,
                        exc,
                    )
                else:
                    logger.warning(
                        "Failed to terminate instance %s. Will retry. Error: %r",
                        instance_model.name,
                        exc,
                        exc_info=not isinstance(exc, BackendError),
                    )
                return result
            next_step = "Please terminate the instance manually to avoid unexpected charges."
            if _is_to_be_deleted_by_orphan_cleanup(instance_model, job_provisioning_data):
                next_step = "Orphan cleanup will retry deleting the instance."
            result.event_messages.append(
                f"Failed all attempts to terminate instance in the backend. {next_step}"
                f" Last error: {_format_error(exc)}"
            )
            logger.error(
                "Failed all attempts to terminate instance %s. %s Error: %r",
                instance_model.name,
                next_step,
                exc,
                exc_info=not isinstance(exc, BackendError),
            )

    if job_provisioning_data is not None:
        owner = get_instance_owner(job_provisioning_data)
        if owner is not None:
            get_ssh_connection_pool().drop_owner(owner)

    result.instance_update_map["deleted"] = True
    result.instance_update_map["deleted_at"] = NOW_PLACEHOLDER
    result.instance_update_map["finished_at"] = NOW_PLACEHOLDER
    set_status_update(
        update_map=result.instance_update_map,
        instance_model=instance_model,
        new_status=InstanceStatus.TERMINATED,
    )
    # The fleet may have become empty and ready to be deleted.
    result.wake_fleet_id = instance_model.fleet_id
    return result


async def _terminate_in_backend(
    instance_model: InstanceModel, job_provisioning_data: JobProvisioningData
):
    async with backends_cache.lease_project_backend_by_type(
        project=instance_model.project,
        backend_type=job_provisioning_data.backend,
    ) as backend:
        if backend is None:
            logger.error(
                "Failed to terminate instance %s. Backend %s not available.",
                instance_model.name,
                job_provisioning_data.backend,
            )
            return
        logger.debug("Terminating runner instance %s", job_provisioning_data.hostname)
        await run_async(
            backend.compute().terminate_instance,
            job_provisioning_data.instance_id,
            job_provisioning_data.region,
            job_provisioning_data.backend_data,
        )


def _format_error(exc: Exception) -> str:
    if isinstance(exc, BackendError):
        return str(exc) or type(exc).__name__
    return type(exc).__name__  # avoid leaking internal details


def _is_to_be_deleted_by_orphan_cleanup(
    instance_model: InstanceModel, job_provisioning_data: JobProvisioningData
) -> bool:
    return (
        settings.ORPHAN_CLEANUP_MODE == OrphanCleanupMode.DELETE
        and instance_model.provider_ref is not None
        and job_provisioning_data.backend in get_backends_with_resource_listing_support()
    )
