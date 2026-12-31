import itertools
import json
from collections.abc import Mapping
from typing import Dict, Iterable, List, Literal, Optional, Tuple, Union
from uuid import UUID

import httpx2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT
from dstack._internal.core.errors import (
    ResourceNotExistsError,
    ServerClientError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import validate_json_extra_ignore
from dstack._internal.core.models.configurations import (
    RunConfigurationType,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.profiles import DEFAULT_STOP_DURATION
from dstack._internal.core.models.runs import (
    ImagePullProgress,
    Job,
    JobConnectionInfo,
    JobProvisioningData,
    JobRuntimeData,
    JobSpec,
    JobStatus,
    JobSubmission,
    JobTerminationReason,
    RegistryAuth,
    RunSpec,
    get_job_blocks,
)
from dstack._internal.core.models.volumes import Volume, VolumeMountPoint, VolumeStatus
from dstack._internal.server import settings
from dstack._internal.server.models import (
    InstanceModel,
    JobModel,
    ProjectModel,
    RunModel,
    VolumeModel,
)
from dstack._internal.server.services import events
from dstack._internal.server.services import volumes as volumes_services
from dstack._internal.server.services.ides import get_ide
from dstack._internal.server.services.instances import (
    get_instance_provisioning_data,
    get_instance_ssh_private_keys,
)
from dstack._internal.server.services.jobs.configurators.base import (
    JobConfigurator,
    interpolate_job_volumes,
)
from dstack._internal.server.services.jobs.configurators.dev import DevEnvironmentJobConfigurator
from dstack._internal.server.services.jobs.configurators.service import ServiceJobConfigurator
from dstack._internal.server.services.jobs.configurators.task import TaskJobConfigurator
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.offers import get_shared_instance_type
from dstack._internal.server.services.probes import probe_model_to_probe
from dstack._internal.server.services.runner import client
from dstack._internal.server.services.runner.ssh import runner_ssh_tunnel
from dstack._internal.server.services.ssh_connections.errors import PeerConnectionError
from dstack._internal.server.services.sshproxy import (
    build_proxied_job_ssh_command,
    build_proxied_job_ssh_url_authority,
    build_proxied_job_upstream_id,
)
from dstack._internal.utils import common
from dstack._internal.utils.common import run_async
from dstack._internal.utils.interpolator import VariablesInterpolator
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.ssh import build_ssh_command, build_ssh_url_authority

logger = get_logger(__name__)


def switch_job_status(
    session: AsyncSession,
    job_model: JobModel,
    new_status: JobStatus,
    actor: events.AnyActor = events.SystemActor(),
):
    """
    Switch job status.

    **NOTE**: When switching to `TERMINATING`, set `termination_reason` and preferably
              `termination_reason_message` before calling this function.
    """
    old_status = job_model.status
    if old_status == new_status:
        return

    job_model.status = new_status
    emit_job_status_change_event(
        session=session,
        job_model=job_model,
        old_status=old_status,
        new_status=new_status,
        termination_reason=job_model.termination_reason,
        termination_reason_message=job_model.termination_reason_message,
        actor=actor,
    )


def get_job_status_change_message(
    old_status: JobStatus,
    new_status: JobStatus,
    termination_reason: Optional[JobTerminationReason],
    termination_reason_message: Optional[str],
) -> str:
    msg = f"Job status changed {old_status.upper()} -> {new_status.upper()}"
    if new_status == JobStatus.TERMINATING:
        if termination_reason is None:
            raise ValueError("termination_reason must be set when switching to TERMINATING status")
        msg += f". Termination reason: {termination_reason.upper()}"
        if termination_reason_message:
            msg += f" ({termination_reason_message})"
    return msg


def emit_job_status_change_event(
    session: AsyncSession,
    job_model: JobModel,
    old_status: JobStatus,
    new_status: JobStatus,
    termination_reason: Optional[JobTerminationReason],
    termination_reason_message: Optional[str],
    actor: events.AnyActor = events.SystemActor(),
) -> None:
    if old_status == new_status:
        return
    events.emit(
        session,
        get_job_status_change_message(
            old_status=old_status,
            new_status=new_status,
            termination_reason=termination_reason,
            termination_reason_message=termination_reason_message,
        ),
        actor=actor,
        targets=[events.Target.from_model(job_model)],
    )


async def get_jobs_from_run_spec(
    run_spec: RunSpec,
    secrets: Dict[str, str],
    replica_num: int,
    replica_group_name: Optional[str] = None,
) -> List[Job]:
    return [
        Job(job_spec=s, job_submissions=[])
        for s in await get_job_specs_from_run_spec(
            run_spec=run_spec,
            secrets=secrets,
            replica_num=replica_num,
            replica_group_name=replica_group_name,
        )
    ]


async def get_job_specs_from_run_spec(
    run_spec: RunSpec,
    secrets: Dict[str, str],
    replica_num: int,
    replica_group_name: Optional[str] = None,
) -> List[JobSpec]:
    job_configurator = _get_job_configurator(
        run_spec=run_spec, secrets=secrets, replica_group_name=replica_group_name
    )
    job_specs = await job_configurator.get_job_specs(replica_num=replica_num)
    return job_specs


def interpolate_job_spec_secrets(job_spec: JobSpec, secrets: Mapping[str, str]) -> None:
    interpolate = VariablesInterpolator({"secrets": secrets}).interpolate_or_error
    job_spec.env = {k: interpolate(v) for k, v in job_spec.env.items()}
    if job_spec.registry_auth is not None:
        job_spec.registry_auth = RegistryAuth(
            username=interpolate(job_spec.registry_auth.username),
            password=interpolate(job_spec.registry_auth.password),
        )


def find_job(jobs: List[Job], replica_num: int, job_num: int) -> Job:
    for job in jobs:
        if job.job_spec.replica_num == replica_num and job.job_spec.job_num == job_num:
            return job
    raise ResourceNotExistsError(
        f"Job with replica_num={replica_num} and job_num={job_num} not found"
    )


def find_jobs(
    jobs: List[Job],
    replica_num: Optional[int] = None,
    job_num: Optional[int] = None,
) -> list[Job]:
    res = jobs
    if replica_num is not None:
        res = [j for j in res if j.job_spec.replica_num == replica_num]
    if job_num is not None:
        res = [j for j in res if j.job_spec.job_num == job_num]
    return res


async def get_run_job_model(
    session: AsyncSession,
    project: ProjectModel,
    run_name: str,
    run_id: Optional[UUID],
    replica_num: int,
    job_num: int,
    job_submission_id: Optional[UUID] = None,
) -> Optional[JobModel]:
    filters = [
        RunModel.project_id == project.id,
        RunModel.run_name == run_name,
    ]
    if job_submission_id is not None:
        filters.append(JobModel.id == job_submission_id)
    else:
        filters.append(JobModel.replica_num == replica_num)
        filters.append(JobModel.job_num == job_num)
    if run_id is not None:
        filters.append(RunModel.id == run_id)
    elif job_submission_id is None:
        # Assuming run_name is unique for non-deleted runs
        filters.append(RunModel.deleted == False)
    res = await session.execute(
        select(JobModel)
        .join(JobModel.run)
        .where(*filters)
        .order_by(JobModel.submission_num.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()


def job_model_to_job_submission(
    job_model: JobModel, include_probes: bool = False
) -> JobSubmission:
    job_provisioning_data = get_job_provisioning_data(job_model)
    if job_provisioning_data is not None:
        # TODO do we really still need this magic? See https://github.com/dstackai/dstack/pull/1682
        # i.e., replacing `jpd.backend` with `jpd.get_base_backend()` should give the same result
        if (
            job_provisioning_data.backend == BackendType.DSTACK
            and job_provisioning_data.backend_data is not None
        ):
            backend_data = json.loads(job_provisioning_data.backend_data)
            job_provisioning_data.backend = backend_data["base_backend"]
    last_processed_at = job_model.last_processed_at
    finished_at = None
    if job_model.status.is_finished():
        finished_at = last_processed_at
    status_message = _get_job_status_message(job_model)
    error = _get_job_error(job_model)
    probes = []
    if include_probes:
        probes = [probe_model_to_probe(pm) for pm in job_model.probes]
    return JobSubmission(
        id=job_model.id,
        submission_num=job_model.submission_num,
        deployment_num=job_model.deployment_num,
        submitted_at=job_model.submitted_at,
        last_processed_at=last_processed_at,
        finished_at=finished_at,
        inactivity_secs=job_model.inactivity_secs,
        status=job_model.status,
        status_message=status_message,
        termination_reason=job_model.termination_reason.value
        if job_model.termination_reason
        else None,
        termination_reason_message=job_model.termination_reason_message,
        exit_status=job_model.exit_status,
        job_provisioning_data=job_provisioning_data,
        job_runtime_data=get_job_runtime_data(job_model),
        error=error,
        probes=probes,
        image_pull_progress=_get_image_pull_progress(job_model),
    )


def get_job_provisioning_data(job_model: JobModel) -> Optional[JobProvisioningData]:
    if job_model.job_provisioning_data is None:
        return None
    return validate_json_extra_ignore(JobProvisioningData, job_model.job_provisioning_data)


def get_job_runtime_data(job_model: JobModel) -> Optional[JobRuntimeData]:
    if job_model.job_runtime_data is None:
        return None
    return validate_json_extra_ignore(JobRuntimeData, job_model.job_runtime_data)


def get_job_provisioning_data_from_instance(
    instance_model: InstanceModel, job_runtime_data: Optional[JobRuntimeData]
) -> Optional[str]:
    """
    Returns the serialized copy of the instance's provisioning data to store in the job.
    If the instance is shared, `instance_type` is replaced with the job's share of the instance.
    If the job was offered the instance as spot, it is spot for the job, even if it is on-demand
    for the project that exports it.
    """
    blocks, total_blocks = get_job_blocks(job_runtime_data)
    spot = (
        job_runtime_data is not None
        and job_runtime_data.offer is not None
        and job_runtime_data.offer.instance.resources.spot
    )
    if blocks == total_blocks and not spot:
        return instance_model.job_provisioning_data
    job_provisioning_data = get_instance_provisioning_data(instance_model)
    if job_provisioning_data is None:
        return None
    if blocks != total_blocks:
        job_provisioning_data.instance_type = get_shared_instance_type(
            job_provisioning_data.instance_type, blocks, total_blocks
        )
    if spot:
        job_provisioning_data.instance_type.resources.spot = True
    return job_provisioning_data.model_dump_json()


def get_extra_authorized_keys(run_spec: RunSpec) -> list[str]:
    """
    Returns the public keys, besides the project key, to authorize on a job's container.

    The user key is included unless `DSTACK_SERVER_SSHPROXY_ENFORCED` is set, in which case the
    user is only let in through the SSH proxy, which authenticates them itself and connects with
    the project key.

    The keys are unvalidated -- whoever writes them to a container must normalize them first,
    see `backends.base.authorized_keys`.
    """
    if settings.SSHPROXY_ENFORCED:
        return []
    return [common.get_or_error(run_spec.ssh_key_pub).strip()]


def _get_image_pull_progress(job_model: JobModel) -> Optional[ImagePullProgress]:
    if job_model.image_pull_progress is None:
        return None
    return validate_json_extra_ignore(ImagePullProgress, job_model.image_pull_progress)


def get_job_spec(job_model: JobModel) -> JobSpec:
    return validate_json_extra_ignore(JobSpec, job_model.job_spec_data)


def job_spec_updatable_in_place(old_job_spec: JobSpec, new_job_spec: JobSpec) -> bool:
    """
    Check if a job running with `old_job_spec` already satisfies `new_job_spec`, that is,
    the job can be marked as up-to-date without redeployment.
    """
    if old_job_spec == new_job_spec:
        return True
    new_job_spec = new_job_spec.model_copy(deep=True)
    # Only read by the server when the job's volumes are detached, so a running job never needs
    # a redeployment for it. It can only differ for jobs submitted by older servers, which derived
    # it from `stop_duration`: the run's `volume_detach_duration` cannot be updated.
    new_job_spec.volume_detach_duration = old_job_spec.volume_detach_duration
    # Older servers always resolved `cpu.arch` to a specific value. Now an unset `arch` means
    # "any architecture supported by the image", so a specific value -> None change only widens
    # the requirements -- an already provisioned job still satisfies them. Without this check,
    # re-applying an unchanged configuration after a server upgrade would trigger redeployment.
    if new_job_spec.requirements.resources.cpu.arch is None:
        new_job_spec.requirements.resources.cpu.arch = old_job_spec.requirements.resources.cpu.arch
    return old_job_spec == new_job_spec


def is_multinode_job(job: Job) -> bool:
    return job.job_spec.jobs_per_replica > 1


def is_master_job(job: Job) -> bool:
    return job.job_spec.job_num == 0


def _get_job_configurator(
    run_spec: RunSpec, secrets: Dict[str, str], replica_group_name: Optional[str] = None
) -> JobConfigurator:
    configuration_type = RunConfigurationType(run_spec.configuration.type)
    configurator_class = _configuration_type_to_configurator_class_map[configuration_type]
    return configurator_class(
        run_spec=run_spec, secrets=secrets, replica_group_name=replica_group_name
    )


_job_configurator_classes = [
    DevEnvironmentJobConfigurator,
    TaskJobConfigurator,
    ServiceJobConfigurator,
]

_configuration_type_to_configurator_class_map = {c.TYPE: c for c in _job_configurator_classes}


def get_job_stop_duration(run_spec: RunSpec, job_spec: JobSpec) -> Optional[int]:
    """
    Returns how long, in seconds, the job has to exit after it is asked to stop, before it is
    killed, or `None` for no limit. The job's group `stop_duration` takes precedence over the
    run's one.

    The run spec should be the run's current one rather than the one the job was submitted
    with, so that a value updated in place applies to jobs that are already running. A job whose
    group is no longer in the run spec, e.g., removed or renamed, gets the run's value.
    """
    stop_duration = _get_job_group_stop_duration(run_spec, job_spec)
    if stop_duration is None:
        stop_duration = run_spec.merged_profile.stop_duration
    if stop_duration is None:
        return DEFAULT_STOP_DURATION
    if stop_duration == "off":
        return None
    return stop_duration


def _get_job_group_stop_duration(
    run_spec: RunSpec, job_spec: JobSpec
) -> Optional[Union[Literal["off"], int]]:
    configuration = run_spec.configuration
    if isinstance(configuration, TaskConfiguration):
        for node_group in configuration.node_groups:
            if node_group.name == job_spec.node_group_name:
                return node_group.stop_duration
    elif isinstance(configuration, ServiceConfiguration):
        for replica_group in configuration.replica_groups:
            if replica_group.name == job_spec.replica_group:
                return replica_group.stop_duration
    return None


async def stop_runner(
    job_model: JobModel, instance_model: InstanceModel, stop_duration: Optional[int]
):
    """
    Asks the runner to stop the job, giving it `stop_duration` seconds to exit before it is
    killed, or as long as it takes if `None`. See `get_job_stop_duration()`.

    Uses a preloaded instance model. `instance_model.project` must be loaded because SSH key
    resolution uses the project keys.
    """
    ssh_private_keys = get_instance_ssh_private_keys(instance_model)
    jpd = get_job_provisioning_data(job_model)
    if jpd is not None:
        jrd = get_job_runtime_data(job_model)
        try:
            await run_async(
                _stop_runner, ssh_private_keys, jpd, jrd, job_model, job_model, stop_duration
            )
        except PeerConnectionError as e:
            logger.debug("%s: failed to stop runner: %s", fmt(job_model), e)


@runner_ssh_tunnel
def _stop_runner(
    addresses: Mapping[int, client.LocalAddress],
    job_model: JobModel,
    stop_duration: Optional[int],
):
    logger.debug("%s: stopping runner", fmt(job_model))
    runner_client = client.RunnerClient.from_address(addresses[DSTACK_RUNNER_HTTP_PORT])
    try:
        runner_client.stop(job_model.id, stop_duration)
    except client.RunnerJobSubmissionMismatchError:
        # The runner the job was submitted to is gone, and this one runs no job of ours to stop
        logger.debug("%s: runner no longer runs the job, nothing to stop", fmt(job_model))
    except (httpx2.HTTPError, client.RunnerError):
        # Stopping the runner is best-effort: the job is being terminated either way.
        logger.exception("%s: failed to stop runner gracefully", fmt(job_model))


def group_jobs_by_replica_latest(jobs: List[JobModel]) -> Iterable[Tuple[int, List[JobModel]]]:
    """
    Args:
        jobs: unsorted list of jobs

    Yields:
        latest jobs in each replica (replica_num, jobs)
    """
    jobs = sorted(jobs, key=lambda j: (j.replica_num, j.job_num, j.submission_num))
    for replica_num, all_replica_jobs in itertools.groupby(jobs, key=lambda j: j.replica_num):
        replica_jobs: List[JobModel] = []
        for job_num, job_submissions in itertools.groupby(
            all_replica_jobs, key=lambda j: j.job_num
        ):
            # take only the latest submission
            # the latest `submission_num` doesn't have to be the same for all jobs
            *_, latest_job_submission = job_submissions
            replica_jobs.append(latest_job_submission)
        yield replica_num, replica_jobs


async def get_instances_ids_with_detaching_volumes(session: AsyncSession) -> List[UUID]:
    res = await session.execute(
        select(JobModel)
        .where(
            JobModel.status == JobStatus.TERMINATING,
            JobModel.used_instance_id.is_not(None),
            JobModel.volumes_detached_at.is_not(None),
        )
        .options(load_only(JobModel.used_instance_id))
    )
    job_models = res.scalars().all()
    return [jm.used_instance_id for jm in job_models if jm.used_instance_id]


async def get_job_configured_volumes(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job_num: int,
    job_spec: Optional[JobSpec] = None,
) -> List[List[Volume]]:
    """
    Returns a list of job volumes grouped by mount points.
    """
    volume_models = await get_job_configured_volume_models(
        session=session,
        project=project,
        run_spec=run_spec,
        job_num=job_num,
        job_spec=job_spec,
    )
    return [
        [volumes_services.volume_model_to_volume(v) for v in mount_point_volume_models]
        for mount_point_volume_models in volume_models
    ]


async def get_job_configured_volume_models(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job_num: int,
    job_spec: Optional[JobSpec] = None,
) -> List[List[VolumeModel]]:
    """
    Returns a list of job volume models grouped by mount points.
    """
    job_volumes = None
    if job_spec is not None:
        job_volumes = job_spec.volumes
    if job_volumes is None:
        # job_spec not provided or a legacy job_spec without volumes
        job_volumes = interpolate_job_volumes(run_spec.configuration.volumes, job_num)
    volume_models = []
    for mount_point in job_volumes:
        if not isinstance(mount_point, VolumeMountPoint):
            continue
        if isinstance(mount_point.name, str):
            names = [mount_point.name]
        else:
            names = mount_point.name
        mount_point_volume_models = []
        for name in names:
            volume_model = await volumes_services.get_project_volume_model_by_name(
                session=session,
                project=project,
                name=name,
            )
            if volume_model is None:
                raise ResourceNotExistsError(f"Volume {mount_point.name} not found")
            if volume_model.to_be_deleted:
                raise ServerClientError(
                    f"Volume {mount_point.name} is marked for deletion and cannot be attached"
                )
            mount_point_volume_models.append(volume_model)
        volume_models.append(mount_point_volume_models)
    return volume_models


def check_can_attach_job_volumes(volumes: List[List[Volume]]):
    """
    Performs basic checks if volumes can be attached.
    This is useful to show error ASAP (when user submits the run).
    If the attachment is to fail anyway, the error will be handled when processing submitted jobs.
    """
    if len(volumes) == 0:
        return
    expected_locations = {(v.get_backend(), v.get_region().lower()) for v in volumes[0]}
    for mount_point_volumes in volumes:
        locations = {(v.get_backend(), v.get_region().lower()) for v in mount_point_volumes}
        if locations != expected_locations:
            raise ServerClientError(
                "Volumes from different locations specified for different mount points"
            )
        for volume in mount_point_volumes:
            if volume.status != VolumeStatus.ACTIVE:
                raise ServerClientError(f"Cannot mount volumes that are not active: {volume.name}")
    volumes_names = [v.name for vs in volumes for v in vs]
    if len(volumes_names) != len(set(volumes_names)):
        raise ServerClientError("Cannot attach the same volume at different mount points")


async def get_job_attached_volumes(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job_num: int,
    job_provisioning_data: JobProvisioningData,
) -> List[Volume]:
    """
    Returns volumes attached to the job.
    """
    job_configured_volumes = await get_job_configured_volumes(
        session=session,
        project=project,
        run_spec=run_spec,
        job_num=job_num,
    )
    job_volumes = []
    for mount_point_volumes in job_configured_volumes:
        job_volumes.append(
            _get_job_mount_point_attached_volume(mount_point_volumes, job_provisioning_data)
        )
    return job_volumes


def remove_job_spec_sensitive_info(spec: JobSpec):
    spec.ssh_key = None


def get_job_connection_info(job_model: JobModel, run_spec: RunSpec) -> JobConnectionInfo:
    # Run.attach() Python API method, used internally by CLI, uses the following as the Hostname
    # in the SSH config:
    # * for the (job=0 replica=0) job - run name, e.g., `my-task`
    # * for other jobs - job name, e.g., `my-task-0-1`
    attached_hostname = run_spec.run_name
    if job_model.job_num != 0 or job_model.replica_num != 0:
        attached_hostname = job_model.job_name
    assert attached_hostname is not None

    # ide_* fields are for dev-environment only
    ide_name: Optional[str] = None
    # IDE URLs are not set until the job status is switched to RUNNING,
    # as JobRuntimeData.working_dir, which is required to build URLs, is returned
    # by dstack-runner's `/api/run` method
    attached_ide_url: Optional[str] = None
    proxied_ide_url: Optional[str] = None
    if (
        run_spec.configuration.type == RunConfigurationType.DEV_ENVIRONMENT.value
        and run_spec.configuration.ide is not None
    ):
        ide = get_ide(run_spec.configuration.ide)
        if ide is not None:
            ide_name = ide.name
            jrd = get_job_runtime_data(job_model)
            if jrd is not None and jrd.working_dir is not None:
                attached_url_authority = build_ssh_url_authority(hostname=attached_hostname)
                attached_ide_url = ide.get_url(attached_url_authority, jrd.working_dir)
                proxied_url_authority = build_proxied_job_ssh_url_authority(job_model)
                if proxied_url_authority is not None:
                    proxied_ide_url = ide.get_url(proxied_url_authority, jrd.working_dir)

    sshproxy_hostname: Optional[str] = None
    sshproxy_port: Optional[int] = None
    sshproxy_upstream_id: Optional[str] = None
    if settings.SSHPROXY_ENABLED:
        sshproxy_hostname = settings.SSHPROXY_HOSTNAME
        sshproxy_port = settings.SSHPROXY_PORT
        sshproxy_upstream_id = build_proxied_job_upstream_id(job_model)

    return JobConnectionInfo(
        ide_name=ide_name,
        attached_ide_url=attached_ide_url,
        proxied_ide_url=proxied_ide_url,
        attached_ssh_command=build_ssh_command(hostname=attached_hostname),
        proxied_ssh_command=build_proxied_job_ssh_command(job_model),
        sshproxy_hostname=sshproxy_hostname,
        sshproxy_port=sshproxy_port,
        sshproxy_upstream_id=sshproxy_upstream_id,
    )


def _get_job_mount_point_attached_volume(
    volumes: List[Volume],
    job_provisioning_data: JobProvisioningData,
) -> Volume:
    """
    Returns the volume attached to the job among the list of possible mount point volumes.
    """
    for volume in volumes:
        if not volume.matches_location(
            job_provisioning_data.get_base_backend(), job_provisioning_data.region
        ):
            continue
        if (
            (volume_availability_zone := volume.get_availability_zone()) is not None
            and job_provisioning_data.availability_zone is not None
            and volume_availability_zone.lower() != job_provisioning_data.availability_zone.lower()
        ):
            continue
        return volume
    raise ServerClientError("Failed to find an eligible volume for the mount point")


def _get_job_status_message(job_model: JobModel) -> str:
    if job_model.status == JobStatus.DONE:
        return "exited (0)"
    elif job_model.status == JobStatus.FAILED:
        if (
            job_model.termination_reason == JobTerminationReason.CONTAINER_EXITED_WITH_ERROR
            # Not set if the job failed outside of its process, e.g. the repo setup failed
            and job_model.exit_status is not None
        ):
            return f"exited ({_get_shell_exit_status(job_model.exit_status)})"
        elif (
            job_model.termination_reason == JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY
        ):
            if (
                job_model.termination_reason_message
                and "No matching fleet found" in job_model.termination_reason_message
            ):
                return "no fleets"
            return "no capacity"
        elif job_model.termination_reason == JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY:
            return "interrupted"
        else:
            return "error"
    elif job_model.status == JobStatus.TERMINATED:
        if job_model.termination_reason == JobTerminationReason.TERMINATED_BY_USER:
            return "stopped"
        elif job_model.termination_reason == JobTerminationReason.ABORTED_BY_USER:
            return "aborted"
    return job_model.status.value


def _get_shell_exit_status(exit_status: int) -> int:
    """
    Converts a signal `N`, stored as `-N`, to `128 + N`, the way shells and Docker report it.
    A forking shell already reports the signal as `128 + N`, so this makes a kill look the same
    whichever shell the job runs in. `-1` is kept as is: older runners report it for any signal.
    """
    if exit_status >= 0 or exit_status == -1:
        return exit_status
    return 128 - exit_status


def _get_job_error(job_model: JobModel) -> Optional[str]:
    if job_model.termination_reason is None:
        return None
    return job_model.termination_reason.to_error()
