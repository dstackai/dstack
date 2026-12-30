from typing import Optional

import gpuhunt

from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.configurations import (
    RUN_PRIORITY_DEFAULT,
    SERVICE_HTTPS_DEFAULT,
    NodeGroup,
    ReplicaGroup,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.profiles import ProfileRetry
from dstack._internal.core.models.repos.virtual import DEFAULT_VIRTUAL_REPO_ID, VirtualRunRepoData
from dstack._internal.core.models.resources import GPUSpec, ResourcesSpec
from dstack._internal.core.models.routers import RouterType
from dstack._internal.core.models.runs import LEGACY_REPO_DIR, AnyRunConfiguration, RunSpec
from dstack._internal.core.models.volumes import InstanceMountPoint
from dstack._internal.core.services import validate_dstack_resource_name
from dstack._internal.core.services.diff import ModelDiff, diff_models
from dstack._internal.server import settings
from dstack._internal.server.models import UserModel
from dstack._internal.server.services.docker import is_valid_docker_volume_target
from dstack._internal.server.services.readiness_gates import (
    DYNAMO_MAX_SYSTEM_PORT,
    DYNAMO_SYSTEM_PORT_ENV,
    get_readiness_gate_env,
)
from dstack._internal.server.services.resources import (
    set_default_gpu_spec,
    set_default_gpu_spec_vendor,
)
from dstack._internal.utils.gpu import detect_gpu_vendors_by_gpu_name
from dstack._internal.utils.interpolator import InterpolatorError
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.nodes_interpolator import (
    contains_groups_ref,
    find_groups_ip_refs,
    validate_groups_ref_bounds,
    validate_groups_ref_member,
    validate_groups_refs,
)

logger = get_logger(__name__)


_UPDATABLE_SPEC_FIELDS = ["configuration_path", "configuration"]
_TYPE_SPECIFIC_UPDATABLE_SPEC_FIELDS = {
    "service": [
        # rolling deployment
        "repo_data",
        "repo_code_hash",
        "file_archives",
        "working_dir",
    ],
}
_CONF_UPDATABLE_FIELDS = [
    "priority",
    # Read from the current run spec when a job is stopped
    "stop_duration",
]
_TYPE_SPECIFIC_CONF_UPDATABLE_FIELDS = {
    "dev-environment": ["inactivity_duration"],
    "service": [
        # in-place
        "replicas",
        "groups",
        "scaling",
        "gateway",
        # rolling deployment
        # NOTE: keep this list in sync with the "Rolling deployment" section in services.md
        "port",
        "probes",
        "resources",
        "volumes",
        "docker",
        "files",
        "image",
        "user",
        "privileged",
        "entrypoint",
        "working_dir",
        "python",
        "nvcc",
        "single_branch",
        "env",
        "shell",
        "commands",
        "stop_commands",
    ],
}


def validate_run_spec_and_set_defaults(
    user: UserModel,
    run_spec: RunSpec,
    legacy_repo_dir: bool = False,
    require_fleets: bool = True,
):
    # This function may set defaults for null run_spec values,
    # although most defaults are resolved when building job_spec
    # so that we can keep both the original user-supplied value (null in run_spec)
    # and the default in job_spec.
    # If a property is stored in job_spec - resolve the default there.
    # Server defaults are preferable over client defaults so that
    # the defaults depend on the server version, not the client version.
    #
    # Callers do not reparse afterwards, so the defaults set here must not touch any field that
    # `ProfileParams` also declares — `run_spec.merged_profile` is computed at parse time and would
    # silently keep the pre-default value. The fields written here (`repo_id`, `repo_data`,
    # `ssh_key_pub`, `configuration.priority`, `configuration.resources`,
    # `configuration.working_dir`) are none of them declared by `ProfileParams`.
    if run_spec.run_name is not None:
        validate_dstack_resource_name(run_spec.run_name)
    _validate_retry_duration(run_spec)
    _validate_groups_ip_refs(run_spec)
    validate_run_spec_fleets(run_spec, require_fleets=require_fleets)
    for mount_point in run_spec.configuration.volumes:
        if not is_valid_docker_volume_target(mount_point.path):
            raise ServerClientError(f"Invalid volume mount path: {mount_point.path}")
    if run_spec.repo_id is None and run_spec.repo_data is not None:
        raise ServerClientError("repo_data must not be set if repo_id is not set")
    if run_spec.repo_id is not None and run_spec.repo_data is None:
        raise ServerClientError("repo_id must not be set if repo_data is not set")
    # Some run_spec parameters have to be set here and not in the model defaults since
    # the client may not pass them or pass null, but they must be always present, e.g. for runner.
    if run_spec.repo_id is None:
        run_spec.repo_id = DEFAULT_VIRTUAL_REPO_ID
    if run_spec.repo_data is None:
        run_spec.repo_data = VirtualRunRepoData()
    if (
        run_spec.merged_profile.utilization_policy is not None
        and run_spec.merged_profile.utilization_policy.time_window
        > settings.SERVER_METRICS_RUNNING_TTL_SECONDS
    ):
        raise ServerClientError(
            f"Maximum utilization_policy.time_window is {settings.SERVER_METRICS_RUNNING_TTL_SECONDS}s"
        )
    if isinstance(run_spec.configuration, ServiceConfiguration):
        if run_spec.merged_profile.schedule and all(
            group.replicas.min == 0 for group in run_spec.configuration.replica_groups
        ):
            raise ServerClientError(
                "Scheduled services with autoscaling to zero are not supported"
            )
        if len(run_spec.configuration.probes or []) > settings.MAX_PROBES_PER_JOB:
            raise ServerClientError(
                f"Cannot configure more than {settings.MAX_PROBES_PER_JOB} probes"
            )
        if any(
            p.timeout is not None and p.timeout > settings.MAX_PROBE_TIMEOUT
            for p in (run_spec.configuration.probes or [])
        ):
            raise ServerClientError(
                f"Probe timeout cannot be longer than {settings.MAX_PROBE_TIMEOUT}s"
            )
        _validate_readiness_gate_env(run_spec.configuration)
    if run_spec.configuration.priority is None:
        run_spec.configuration.priority = RUN_PRIORITY_DEFAULT
    # Homogeneous tasks: keep nodes=1 in stored run_spec so it matches pre-upgrade
    # runs and old clients (Optional nodes defaults to None in the model).
    if (
        isinstance(run_spec.configuration, TaskConfiguration)
        and run_spec.configuration.groups is None
        and run_spec.configuration.nodes is None
    ):
        run_spec.configuration.nodes = 1
    # We do not reject top-level `resources` when `groups` is set. Adding strict checks
    # would be fragile because the spec may be changed later (for example by plugins).
    # Same for task `groups`: provisioning uses each group's resources; top-level is not banned.
    set_run_spec_resources_defaults(run_spec)
    _validate_gpu_vendor_and_image(run_spec)
    _validate_cpu_arch_and_image(run_spec)
    if run_spec.ssh_key_pub is None:
        if user.ssh_public_key:
            run_spec.ssh_key_pub = user.ssh_public_key
        else:
            raise ServerClientError("ssh_key_pub must be set if the user has no ssh_public_key")
    if run_spec.configuration.working_dir is None and legacy_repo_dir:
        run_spec.configuration.working_dir = LEGACY_REPO_DIR


def validate_run_spec_fleets(run_spec: RunSpec, require_fleets: bool) -> None:
    """
    Enforces `settings.SERVER_RUN_FLEETS_LIMIT`, if set. Offer processing grows with
    the number of candidate fleets, so the limit caps `fleets` and, if `require_fleets`,
    requires the run to specify `fleets` or `instances` instead of considering all fleets.
    """
    limit = settings.SERVER_RUN_FLEETS_LIMIT
    if limit is None:
        return
    profile = run_spec.merged_profile
    if profile.fleets is None:
        if require_fleets and profile.instances is None:
            raise ServerClientError(
                "Fleets must be specified: set `fleets` in the configuration or pass `--fleet`"
            )
        return
    if len(profile.fleets) > limit:
        raise ServerClientError(
            f"Too many fleets specified ({len(profile.fleets)}). The maximum is {limit}"
        )


def set_run_spec_resources_defaults(run_spec: RunSpec) -> None:
    """Apply resource defaults to a run spec, including GPU vendor and CPU arch inference."""
    configuration = run_spec.configuration
    _set_resources_defaults(
        resources_spec=configuration.resources,
        image=configuration.image,
        docker=configuration.docker,
    )
    if configuration.type == "service" and configuration.groups is not None:
        for replica_group in configuration.groups:
            image, docker = _get_replica_group_image_and_docker(replica_group, configuration)
            _set_resources_defaults(
                resources_spec=replica_group.resources,
                image=image,
                docker=docker,
            )
    elif isinstance(configuration, TaskConfiguration) and configuration.groups is not None:
        image, docker = configuration.image, configuration.docker
        for node_group in configuration.node_groups:
            _set_resources_defaults(
                resources_spec=node_group.resources,
                image=image,
                docker=docker,
            )


def _set_resources_defaults(
    resources_spec: ResourcesSpec, image: Optional[str], docker: Optional[bool]
) -> None:
    gpu_spec = set_default_gpu_spec(resources_spec)
    set_default_gpu_spec_vendor(gpu_spec=gpu_spec, image=image, docker=docker)


def _validate_retry_duration(run_spec: RunSpec) -> None:
    retry = run_spec.merged_profile.retry
    if isinstance(retry, ProfileRetry) and retry.duration is not None and retry.duration < 0:
        raise ServerClientError("retry.duration cannot be negative")


def _validate_groups_ip_refs(run_spec: RunSpec) -> None:
    """Validate groups IP refs at submit time (CLI and API).

    Refs are only supported in commands. Typo'd and out-of-range refs are rejected.
    """
    for value in run_spec.configuration.env.values():
        if isinstance(value, str) and contains_groups_ref(value):
            raise ServerClientError(
                "groups IP references are only supported in commands, not in `env`"
            )
    for command in _iter_configuration_stop_commands(run_spec.configuration):
        if contains_groups_ref(command):
            raise ServerClientError("groups IP references are not supported in `stop_commands`")
    try:
        for command in _iter_configuration_commands(run_spec.configuration):
            validate_groups_refs(command)
        if isinstance(run_spec.configuration, TaskConfiguration):
            for command in _iter_configuration_commands(run_spec.configuration):
                validate_groups_ref_member(command, "nodes")
            group_sizes = [g.nodes for g in run_spec.configuration.node_groups]
            for command in _iter_configuration_commands(run_spec.configuration):
                validate_groups_ref_bounds(command, group_sizes)
        elif isinstance(run_spec.configuration, ServiceConfiguration):
            for command in _iter_configuration_commands(run_spec.configuration):
                validate_groups_ref_member(command, "replicas")
            group_sizes = [
                group.replicas.min or 0 for group in run_spec.configuration.replica_groups
            ]
            for command in _iter_configuration_commands(run_spec.configuration):
                validate_groups_ref_bounds(command, group_sizes, member="replicas")
    except InterpolatorError as e:
        raise ServerClientError(e.args[0]) from e


def _iter_configuration_commands(configuration: AnyRunConfiguration):
    if isinstance(configuration, TaskConfiguration):
        for group in configuration.node_groups:
            yield from group.commands
        return
    yield from getattr(configuration, "commands", None) or []
    yield from getattr(configuration, "init", None) or []
    if isinstance(configuration, ServiceConfiguration):
        for group in configuration.replica_groups:
            yield from group.commands


def _iter_configuration_stop_commands(configuration: AnyRunConfiguration):
    if not isinstance(configuration, (TaskConfiguration, ServiceConfiguration)):
        return
    yield from configuration.stop_commands
    for group in configuration.groups or []:
        yield from group.stop_commands


def run_spec_has_replica_ip_refs(run_spec: RunSpec) -> bool:
    """True if any service command contains ${{ groups[i].replicas[j].IP_ADDRESS }}."""
    if not isinstance(run_spec.configuration, ServiceConfiguration):
        return False
    for command in _iter_configuration_commands(run_spec.configuration):
        if any(member == "replicas" for _, member, _ in find_groups_ip_refs(command)):
            return True
    return False


def _validate_readiness_gate_env(configuration: ServiceConfiguration) -> None:
    for group in configuration.replica_groups:
        assert group.name is not None, "Replica group name is set by validation"
        for key, value in get_readiness_gate_env(configuration, group.name).items():
            if key == DYNAMO_SYSTEM_PORT_ENV and int(value) > DYNAMO_MAX_SYSTEM_PORT:
                raise ServerClientError(
                    f"Replica group '{group.name}' is a worker, so `port` must be"
                    f" {DYNAMO_MAX_SYSTEM_PORT} or lower: dstack sets `{key}` to it, and Dynamo"
                    " rejects higher values"
                )
            if key in configuration.env and configuration.env[key] != value:
                raise ServerClientError(
                    f"Replica group '{group.name}' is a worker, so `{key}` must be unset or"
                    f" {value}: dstack uses it to check whether the router routes requests to"
                    " the group's replicas"
                )


def _validate_gpu_vendor_and_image(run_spec: RunSpec) -> None:
    configuration = run_spec.configuration
    vendors: set[gpuhunt.AcceleratorVendor] = set()
    invalid_replicas: list[int] = []
    invalid_groups: list[int] = []
    if configuration.type == "service" and configuration.groups is not None:
        for idx, replica_group in enumerate(configuration.groups):
            image, docker = _get_replica_group_image_and_docker(replica_group, configuration)
            _vendors = _detect_gpu_vendors_requiring_image(
                gpu_spec=replica_group.resources.gpu,
                image=image,
                docker=docker,
            )
            if _vendors:
                vendors.update(_vendors)
                invalid_replicas.append(idx)
    elif isinstance(configuration, TaskConfiguration) and configuration.groups is not None:
        image, docker = configuration.image, configuration.docker
        for idx, node_group in enumerate(configuration.node_groups):
            _vendors = _detect_gpu_vendors_requiring_image(
                gpu_spec=node_group.resources.gpu,
                image=image,
                docker=docker,
            )
            if _vendors:
                vendors.update(_vendors)
                invalid_groups.append(idx)
    else:
        vendors = _detect_gpu_vendors_requiring_image(
            gpu_spec=configuration.resources.gpu,
            image=configuration.image,
            docker=configuration.docker,
        )
    if vendors:
        sorted_vendors = sorted(v.value for v in vendors)
        msg = (
            "`image` must be set when the requested accelerator is not supported by"
            f" the default image: {sorted_vendors}"
        )
        if invalid_replicas:
            msg = f"groups{invalid_replicas}: {msg}"
        elif invalid_groups:
            msg = f"groups{invalid_groups}: {msg}"
        raise ServerClientError(msg)


def _detect_gpu_vendors_requiring_image(
    gpu_spec: Optional[GPUSpec], image: Optional[str], docker: Optional[bool]
) -> set[gpuhunt.AcceleratorVendor]:
    if image is not None or docker:
        return set()
    if gpu_spec is None or gpu_spec.count.max == 0:
        return set()
    vendors: set[gpuhunt.AcceleratorVendor] = set()
    if gpu_spec.vendor is not None:
        vendors.add(gpu_spec.vendor)
    else:
        # Unknown models are ignored (loose validation -- skips possible models that
        # won't work with the default dstack image). The other option would be to treat them as
        # non-NVIDIA, forcing the user to set `image`, even if they actually are NVIDIA (overly
        # strict validation)
        for gpu_name in gpu_spec.name or []:
            vendors.update(detect_gpu_vendors_by_gpu_name(gpu_name))
    # * NVIDIA definitely works with our image -- it's built for NVIDIA
    # * Google TPU should work with our image -- all dependencies may be installed from PyPI, there
    #   are no vendors dependencies that must be preinstalled/shipped with the image; basically,
    #    our image is just Ubuntu + pip (uv) for TPU workloads
    # * AMD, Intel Gaudi, Tenstorrent rely on some pinned system packages and/or patched libraries
    #   and ship their own images -- we don't expect them to work on our generic
    #   Ubuntu + CUDA image
    return vendors - {gpuhunt.AcceleratorVendor.NVIDIA, gpuhunt.AcceleratorVendor.GOOGLE}


def _validate_cpu_arch_and_image(run_spec: RunSpec) -> None:
    image_msg = "`image` must be set when ARM CPU requested"
    docker_msg = "`docker: true` is not supported on ARM CPU"
    configuration = run_spec.configuration
    if configuration.type == "service" and configuration.groups is not None:
        invalid_replicas_without_image: list[int] = []
        invalid_replicas_with_docker: list[int] = []
        for idx, replica_group in enumerate(configuration.groups):
            image, docker = _get_replica_group_image_and_docker(replica_group, configuration)
            if replica_group.resources.cpu.arch == gpuhunt.CPUArchitecture.ARM:
                if docker:
                    invalid_replicas_with_docker.append(idx)
                elif image is None:
                    invalid_replicas_without_image.append(idx)
        errors: list[str] = []
        if invalid_replicas_without_image:
            errors.append(f"groups{invalid_replicas_without_image}: {image_msg}")
        if invalid_replicas_with_docker:
            errors.append(f"groups{invalid_replicas_with_docker}: {docker_msg}")
        if errors:
            raise ServerClientError("\n".join(errors))
    elif isinstance(configuration, TaskConfiguration) and configuration.groups is not None:
        image, docker = configuration.image, configuration.docker
        invalid_groups_without_image: list[int] = []
        invalid_groups_with_docker: list[int] = []
        for idx, node_group in enumerate(configuration.node_groups):
            if node_group.resources.cpu.arch == gpuhunt.CPUArchitecture.ARM:
                if docker:
                    invalid_groups_with_docker.append(idx)
                elif image is None:
                    invalid_groups_without_image.append(idx)
        errors: list[str] = []
        if invalid_groups_without_image:
            errors.append(f"groups{invalid_groups_without_image}: {image_msg}")
        if invalid_groups_with_docker:
            errors.append(f"groups{invalid_groups_with_docker}: {docker_msg}")
        if errors:
            raise ServerClientError("\n".join(errors))
    elif configuration.resources.cpu.arch == gpuhunt.CPUArchitecture.ARM:
        if configuration.docker:
            raise ServerClientError(docker_msg)
        if configuration.image is None:
            raise ServerClientError(image_msg)


def _get_replica_group_image_and_docker(
    replica_group: ReplicaGroup, configuration: ServiceConfiguration
) -> tuple[Optional[str], Optional[bool]]:
    image = replica_group.image
    if image is None:
        image = configuration.image
    docker = replica_group.docker
    if docker is None:
        docker = configuration.docker
    return image, docker


def check_can_update_run_spec(current_run_spec: RunSpec, new_run_spec: RunSpec) -> ModelDiff:
    """
    Check if in-place update is possible.

    Returns the diff if it is possible.
    Raises ServerClientError otherwise.
    """
    spec_diff = diff_models(current_run_spec, new_run_spec)
    # Derived from `profile` and `configuration`, whose changes are checked on their own
    spec_diff.pop("merged_profile", None)
    changed_spec_fields = list(spec_diff.keys())
    updatable_spec_fields = _UPDATABLE_SPEC_FIELDS + _TYPE_SPECIFIC_UPDATABLE_SPEC_FIELDS.get(
        new_run_spec.configuration.type, []
    )
    for key in changed_spec_fields:
        if key not in updatable_spec_fields:
            raise ServerClientError(
                f"Failed to update fields {changed_spec_fields}."
                f" Can only update {updatable_spec_fields}."
            )
    # We don't allow update if the order of archives has been changed, as even if the archives
    # are the same (the same id => hash => content and the same container path), the order of
    # unpacking matters when one path is a subpath of another.
    ignore_files = current_run_spec.file_archives == new_run_spec.file_archives
    spec_diff["configuration"] = _check_can_update_configuration(
        current_run_spec.configuration, new_run_spec.configuration, ignore_files
    )
    return spec_diff


def can_update_run_spec(current_run_spec: RunSpec, new_run_spec: RunSpec) -> bool:
    try:
        check_can_update_run_spec(current_run_spec, new_run_spec)
    except ServerClientError as e:
        logger.debug("Run cannot be updated: %s", repr(e))
        return False
    return True


def get_nodes_required_num(run_spec: RunSpec) -> int:
    nodes_required_num = 1
    if run_spec.configuration.type == "task":
        nodes_required_num = run_spec.configuration.nodes_num
    elif run_spec.configuration.type == "service":
        nodes_required_num = sum(
            group.replicas.min or 0 for group in run_spec.configuration.replica_groups
        )
    return nodes_required_num


def check_run_spec_requires_instance_mounts(run_spec: RunSpec) -> bool:
    return any(
        isinstance(mp, InstanceMountPoint) and not mp.optional
        for mp in run_spec.configuration.volumes
    )


def _check_can_update_configuration(
    current: AnyRunConfiguration, new: AnyRunConfiguration, ignore_files: bool
) -> ModelDiff:
    """
    Check if in-place update is possible.

    Returns the diff if it is possible.
    Raises ServerClientError otherwise.
    """
    if current.type != new.type:
        raise ServerClientError(
            f"Configuration type changed from {current.type} to {new.type}, cannot update"
        )

    if isinstance(current, ServiceConfiguration) and isinstance(new, ServiceConfiguration):
        current_router_group = next(
            (g for g in current.replica_groups if g.router is not None), None
        )
        new_router_group = next((g for g in new.replica_groups if g.router is not None), None)
        current_router_group_name = (
            current_router_group.name if current_router_group is not None else None
        )
        new_router_group_name = new_router_group.name if new_router_group is not None else None
        if current_router_group_name != new_router_group_name:
            raise ServerClientError(
                "Cannot update router replica groups in-place (adding/removing `router` or changing "
                "which replica group is the router is not supported). Stop the run and apply again."
            )
        _check_can_update_worker_replica_groups(current, new)
    updatable_fields = _CONF_UPDATABLE_FIELDS + _TYPE_SPECIFIC_CONF_UPDATABLE_FIELDS.get(
        new.type, []
    )
    if ignore_files:
        # We ignore files diff if the file archives are the same. It allows the user to move
        # local files/dirs as long as their name(*), content, and the container path stay the same.
        # (*) We could also ignore local name changes if the names didn't change in the tarballs.
        # Currently, the client preserves the original file/dir name it the tarball, but it could
        # use some generic names like "file"/"directory" instead.
        updatable_fields.append("files")
    if (
        isinstance(current, ServiceConfiguration)
        and isinstance(new, ServiceConfiguration)
        and current.https in (None, SERVICE_HTTPS_DEFAULT)
        and new.https in (None, SERVICE_HTTPS_DEFAULT)
    ):
        # Allow switching between `https: <explicit-default>` and unset `https`. Has no effect.
        updatable_fields.append("https")
    # Like the run's `stop_duration`, read from the current run spec when a job is stopped.
    # Services can update `groups` anyway.
    if (
        isinstance(current, TaskConfiguration)
        and isinstance(new, TaskConfiguration)
        and _is_stop_duration_only_groups_update(current.groups, new.groups)
    ):
        updatable_fields.append("groups")
    # Services allow updating any field in ResourcesSpec via rolling deployment. For other
    # configuration types, only changes that an already provisioned job still satisfies
    # are allowed.
    if "resources" not in updatable_fields and _is_compatible_resources_update(
        current.resources, new.resources
    ):
        updatable_fields.append("resources")
    diff = diff_models(current, new)
    changed_fields = list(diff.keys())
    for key in changed_fields:
        if key not in updatable_fields:
            raise ServerClientError(
                f"Failed to update fields {changed_fields}. Can only update {updatable_fields}"
            )
    return diff


def _check_can_update_worker_replica_groups(
    current: ServiceConfiguration, new: ServiceConfiguration
) -> None:
    # Gates of running worker replicas and the router sync assume that a group's role
    # doesn't change. Setting `worker` on any group changes the role of the others, so an
    # update to one group could otherwise affect another group's running replicas.
    # The exception is a group becoming a worker of the `dynamo` router. Dynamo workers must
    # set `worker`, so no other group's role changes. dstack doesn't register Dynamo workers
    # with the router, and replicas get gates only when they start running, so only the group's
    # new replicas are gated. The reverse stays rejected: nothing would open the gates of the
    # group's replicas that still wait for them.
    current_worker_group_names = {g.name for g in current.worker_replica_groups}
    new_worker_group_names = {g.name for g in new.worker_replica_groups}
    new_group_names = {g.name for g in new.replica_groups}
    can_become_workers = (
        _get_router_type(current) == RouterType.DYNAMO
        and _get_router_type(new) == RouterType.DYNAMO
    )
    changed_group_names = [
        g.name
        for g in current.replica_groups
        if g.name in new_group_names
        and (g.name in current_worker_group_names) != (g.name in new_worker_group_names)
        and not (can_become_workers and g.name in new_worker_group_names)
    ]
    if changed_group_names:
        raise ServerClientError(
            f"Cannot change in-place whether replica groups {changed_group_names} are workers."
            " Only the replica groups that set `worker` are workers or, if none does and the"
            " router is not `dynamo`, all replica groups except the router group."
            " Stop the run and apply again."
        )


def _get_router_type(configuration: ServiceConfiguration) -> Optional[RouterType]:
    for group in configuration.replica_groups:
        if group.router is not None:
            return group.router.type
    return None


def _is_stop_duration_only_groups_update(
    current: Optional[list[NodeGroup]], new: Optional[list[NodeGroup]]
) -> bool:
    """Check if the node groups differ in `stop_duration` only, if at all."""
    if current is None or new is None:
        return current == new
    if len(current) != len(new):
        return False
    return all(
        not diff_models(current_group, new_group, reset={"stop_duration"})
        for current_group, new_group in zip(current, new)
    )


def _is_compatible_resources_update(current: ResourcesSpec, new: ResourcesSpec) -> bool:
    """Check if a job provisioned with the `current` resources still satisfies the `new` ones."""
    diff = diff_models(current, new)
    if not diff:
        return True
    if set(diff) != {"cpu"}:
        return False
    if set(diff_models(current.cpu, new.cpu)) != {"arch"}:
        return False
    # Older servers always resolved `cpu.arch` to a specific value. Now an unset `arch` means
    # "any architecture supported by the image", so a specific value -> None change only
    # widens the requirements. Without this, re-applying an unchanged configuration after
    # a server upgrade would be rejected as a non-updatable change.
    return new.cpu.arch is None
