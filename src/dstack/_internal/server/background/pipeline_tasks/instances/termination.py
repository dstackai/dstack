from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from uuid import UUID

from dstack._internal.core.backends.base.compute import Compute, ComputeWithVolumeFlushSupport
from dstack._internal.core.backends.features import get_backends_with_resource_listing_support
from dstack._internal.core.consts import DSTACK_SHIM_HTTP_PORT
from dstack._internal.core.errors import (
    BackendError,
    NotYetTerminated,
)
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
    run_instance_call,
    set_status_update,
)
from dstack._internal.server.models import InstanceModel
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.services.instances import (
    get_instance_provisioning_data,
    get_instance_ssh_private_keys,
)
from dstack._internal.server.services.runner import client
from dstack._internal.server.services.runner.pool import (
    instance_connection_pool,
)
from dstack._internal.server.services.runner.ssh import runner_ssh_tunnel
from dstack._internal.utils.common import get_current_datetime, run_async
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def terminate_instance(
    instance_model: InstanceModel,
    volume_executor: Optional[ThreadPoolExecutor] = None,
    *,
    job_provisioning_data: Optional[JobProvisioningData] = None,
) -> ProcessResult:
    result = ProcessResult()
    now = get_current_datetime()
    if (
        instance_model.last_termination_retry_at is not None
        and next_termination_retry_at(instance_model.last_termination_retry_at) > now
    ):
        return result

    if job_provisioning_data is None:
        job_provisioning_data = get_instance_provisioning_data(instance_model)
    if job_provisioning_data is not None and job_provisioning_data.backend != BackendType.REMOTE:
        try:
            await _terminate_in_backend(instance_model, job_provisioning_data, volume_executor)
            result.release_volume_attachments = list(job_provisioning_data.volume_mounts or ())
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
            if job_provisioning_data.volume_mounts:
                # Keep the VM and its attachment records until termination is confirmed.
                if not isinstance(exc, NotYetTerminated) and (
                    instance_model.last_termination_retry_at is None
                    or next_termination_retry_at(instance_model.last_termination_retry_at)
                    < get_termination_deadline(first_retry_at)
                ):
                    result.event_messages.append(
                        "Volume attachments retained until dstack confirms the VM is gone. "
                        "dstack will keep retrying. "
                        f"Last error: {_format_error(exc)}"
                    )
                logger.warning("Instance %s termination pending: %r", instance_model.name, exc)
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
        if volume_executor is None:
            instance_connection_pool.drop_by_jpd(job_provisioning_data)
        else:
            await run_instance_call(
                volume_executor, instance_connection_pool.drop_by_jpd, job_provisioning_data
            )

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
    instance_model: InstanceModel,
    job_provisioning_data: JobProvisioningData,
    volume_executor: Optional[ThreadPoolExecutor],
) -> None:
    async with backends_cache.lease_project_backend_by_type(
        project=instance_model.project,
        backend_type=job_provisioning_data.backend,
    ) as backend:
        if backend is None:
            if job_provisioning_data.volume_mounts:
                raise BackendError("Backend unavailable while terminating a VM with volumes")
            logger.error(
                "Failed to terminate instance %s. Backend %s not available.",
                instance_model.name,
                job_provisioning_data.backend,
            )
            return
        compute = backend.compute()
        if job_provisioning_data.volume_mounts and job_provisioning_data.hostname:
            if volume_executor is None:
                raise BackendError("Mounted instance termination requires a volume flush")
            await run_instance_call(
                volume_executor,
                _terminate_with_volumes,
                compute,
                job_provisioning_data,
                get_instance_ssh_private_keys(instance_model),
            )
            return
        logger.debug("Terminating runner instance %s", job_provisioning_data.hostname)
        await run_async(
            compute.terminate_instance,
            job_provisioning_data.instance_id,
            job_provisioning_data.region,
            job_provisioning_data.backend_data,
        )


def _terminate_with_volumes(
    compute: Compute,
    data: JobProvisioningData,
    ssh_private_keys: tuple[str, Optional[str]],
) -> None:
    if isinstance(compute, ComputeWithVolumeFlushSupport):
        paths = compute.get_volume_mounts_to_sync(data)
        if paths is None:
            # The provider confirmed this VM is gone. Never issue a second lookup or DELETE.
            return
        if paths:
            if not data.shim_unix_socket:
                raise BackendError("Cannot confirm the volume flush through a private shim socket")
            if data.volume_mount_boot_id is None:
                raise BackendError(
                    "Cannot confirm the guest boot on which the volumes were mounted"
                )
            try:
                _check_volume_flush(ssh_private_keys, data, None, data.volume_mount_boot_id, paths)
            except (client.PeerConnectionError, client.ShimError) as e:
                raise BackendError(f"Cannot confirm the volume flush: {e}") from e
    elif data.volume_mount_boot_id is not None:
        raise BackendError("The backend no longer supports the required volume flush")
    compute.terminate_instance(data.instance_id, data.region, data.backend_data)


@runner_ssh_tunnel
def _check_volume_flush(
    addresses: Mapping[int, client.LocalAddress], boot_id: UUID, paths: list[str]
) -> None:
    shim = client.ShimClient.from_address(addresses[DSTACK_SHIM_HTTP_PORT])
    result = shim.flush_volumes(boot_id, paths)
    if result.status == "pending":
        raise NotYetTerminated("Waiting for the instance to flush its mounted volumes")
    if result.status != "done" or result.error is not None:
        raise BackendError(result.error or "The instance could not flush its mounted volumes")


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
