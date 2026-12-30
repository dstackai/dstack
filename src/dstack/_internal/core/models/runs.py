from datetime import datetime, timedelta
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, Self
from urllib.parse import urlparse

from pydantic import UUID4, ConfigDict, Field, model_validator

from dstack._internal.core.backends.profile_options import AnyBackendProfileOptions
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import (
    ApplyAction,
    CoreModel,
    NetworkMode,
    RegistryAuth,
    drop_merged_profile,
    validate_extra_ignore,
)
from dstack._internal.core.models.configurations import (
    DEFAULT_PROBE_METHOD,
    DEFAULT_PROBE_UNTIL_READY,
    DEFAULT_REPLICA_GROUP_NAME,
    LEGACY_REPO_DIR,
    AnyRunConfiguration,
    HTTPHeaderSpec,
    HTTPMethod,
    RepoExistsAction,
    ServiceConfiguration,
)
from dstack._internal.core.models.files import FileArchiveMapping
from dstack._internal.core.models.instances import (
    GpuDriverInfo,
    InstanceOfferWithAvailability,
    InstanceType,
    SSHConnectionParams,
)
from dstack._internal.core.models.profiles import (
    CreationPolicy,
    Profile,
    ProfileParams,
    RetryEvent,
    SpotPolicy,
    UtilizationPolicy,
)
from dstack._internal.core.models.repos import AnyRunRepoData
from dstack._internal.core.models.resources import Memory, ResourcesSpec
from dstack._internal.core.models.services import AnyModel
from dstack._internal.core.models.unix import UnixUser
from dstack._internal.core.models.volumes import MountPoint
from dstack._internal.utils import common as common_utils
from dstack._internal.utils.common import format_pretty_duration, format_price


class AppSpec(CoreModel):
    port: int
    map_to_port: Optional[int] = None
    app_name: str
    url_path: Optional[str] = None
    url_query_params: Optional[Dict[str, str]] = None


class JobStatus(str, Enum):
    SUBMITTED = "submitted"
    PROVISIONING = "provisioning"
    PULLING = "pulling"
    RUNNING = "running"
    TERMINATING = "terminating"
    TERMINATED = "terminated"
    ABORTED = "aborted"
    FAILED = "failed"
    DONE = "done"

    @classmethod
    def finished_statuses(cls) -> List["JobStatus"]:
        return [cls.TERMINATED, cls.ABORTED, cls.FAILED, cls.DONE]

    def is_finished(self):
        return self in self.finished_statuses()


class Retry(CoreModel):
    on_events: List[RetryEvent]
    duration: int

    def pretty_format(self) -> str:
        pretty_duration = format_pretty_duration(self.duration)
        events = ", ".join(event.value for event in self.on_events)
        return f"{pretty_duration}[{events}]"


class RunTerminationReason(str, Enum):
    ALL_JOBS_DONE = "all_jobs_done"
    JOB_FAILED = "job_failed"
    RETRY_LIMIT_EXCEEDED = "retry_limit_exceeded"
    STOPPED_BY_USER = "stopped_by_user"
    ABORTED_BY_USER = "aborted_by_user"
    SERVER_ERROR = "server_error"
    GATEWAY_ERROR = "gateway_error"

    def to_job_termination_reason(self) -> "JobTerminationReason":
        """
        Converts run termination reason to job termination reason.
        Used to set job termination reason for non-terminated jobs on run termination.
        """
        mapping = {
            self.ALL_JOBS_DONE: JobTerminationReason.DONE_BY_RUNNER,
            self.JOB_FAILED: JobTerminationReason.TERMINATED_BY_SERVER,
            self.RETRY_LIMIT_EXCEEDED: JobTerminationReason.TERMINATED_BY_SERVER,
            self.STOPPED_BY_USER: JobTerminationReason.TERMINATED_BY_USER,
            self.ABORTED_BY_USER: JobTerminationReason.ABORTED_BY_USER,
            self.SERVER_ERROR: JobTerminationReason.TERMINATED_BY_SERVER,
            self.GATEWAY_ERROR: JobTerminationReason.TERMINATED_BY_SERVER,
        }
        return mapping[self]

    def to_status(self) -> "RunStatus":
        mapping = {
            self.ALL_JOBS_DONE: RunStatus.DONE,
            self.JOB_FAILED: RunStatus.FAILED,
            self.RETRY_LIMIT_EXCEEDED: RunStatus.FAILED,
            self.STOPPED_BY_USER: RunStatus.TERMINATED,
            self.ABORTED_BY_USER: RunStatus.TERMINATED,
            self.SERVER_ERROR: RunStatus.FAILED,
            self.GATEWAY_ERROR: RunStatus.FAILED,
        }
        return mapping[self]

    def to_error(self) -> Optional[str]:
        if self == RunTerminationReason.RETRY_LIMIT_EXCEEDED:
            return "retry limit exceeded"
        elif self == RunTerminationReason.SERVER_ERROR:
            return "server error"
        elif self == RunTerminationReason.GATEWAY_ERROR:
            return "gateway error"
        else:
            return None


class JobTerminationReason(str, Enum):
    # Set by the server
    FAILED_TO_START_DUE_TO_NO_CAPACITY = "failed_to_start_due_to_no_capacity"
    INTERRUPTED_BY_NO_CAPACITY = "interrupted_by_no_capacity"
    INSTANCE_UNREACHABLE = "instance_unreachable"
    INSTANCE_ACCESS_REVOKED = "instance_access_revoked"
    WAITING_INSTANCE_LIMIT_EXCEEDED = "waiting_instance_limit_exceeded"
    WAITING_RUNNER_LIMIT_EXCEEDED = "waiting_runner_limit_exceeded"
    TERMINATED_BY_USER = "terminated_by_user"
    VOLUME_ERROR = "volume_error"
    GATEWAY_ERROR = "gateway_error"
    SCALED_DOWN = "scaled_down"
    DONE_BY_RUNNER = "done_by_runner"
    ABORTED_BY_USER = "aborted_by_user"
    TERMINATED_BY_SERVER = "terminated_by_server"
    INACTIVITY_DURATION_EXCEEDED = "inactivity_duration_exceeded"
    TERMINATED_DUE_TO_UTILIZATION_POLICY = "terminated_due_to_utilization_policy"
    # Set by the runner
    CONTAINER_EXITED_WITH_ERROR = "container_exited_with_error"
    PORTS_BINDING_FAILED = "ports_binding_failed"
    CREATING_CONTAINER_ERROR = "creating_container_error"
    EXECUTOR_ERROR = "executor_error"
    MAX_DURATION_EXCEEDED = "max_duration_exceeded"
    LOG_QUOTA_EXCEEDED = "log_quota_exceeded"

    def to_status(self) -> JobStatus:
        mapping = {
            self.FAILED_TO_START_DUE_TO_NO_CAPACITY: JobStatus.FAILED,
            self.INTERRUPTED_BY_NO_CAPACITY: JobStatus.FAILED,
            self.INSTANCE_UNREACHABLE: JobStatus.FAILED,
            self.INSTANCE_ACCESS_REVOKED: JobStatus.FAILED,
            self.WAITING_INSTANCE_LIMIT_EXCEEDED: JobStatus.FAILED,
            self.WAITING_RUNNER_LIMIT_EXCEEDED: JobStatus.FAILED,
            self.TERMINATED_BY_USER: JobStatus.TERMINATED,
            self.VOLUME_ERROR: JobStatus.FAILED,
            self.GATEWAY_ERROR: JobStatus.FAILED,
            self.SCALED_DOWN: JobStatus.TERMINATED,
            self.DONE_BY_RUNNER: JobStatus.DONE,
            self.ABORTED_BY_USER: JobStatus.ABORTED,
            self.TERMINATED_BY_SERVER: JobStatus.TERMINATED,
            self.INACTIVITY_DURATION_EXCEEDED: JobStatus.TERMINATED,
            self.TERMINATED_DUE_TO_UTILIZATION_POLICY: JobStatus.TERMINATED,
            self.CONTAINER_EXITED_WITH_ERROR: JobStatus.FAILED,
            self.PORTS_BINDING_FAILED: JobStatus.FAILED,
            self.CREATING_CONTAINER_ERROR: JobStatus.FAILED,
            self.EXECUTOR_ERROR: JobStatus.FAILED,
            self.MAX_DURATION_EXCEEDED: JobStatus.TERMINATED,
            self.LOG_QUOTA_EXCEEDED: JobStatus.FAILED,
        }
        return mapping[self]

    def to_retry_event(self) -> Optional[RetryEvent]:
        """
        Returns:
            the retry event this termination reason triggers
            or None if this termination reason should not be retried
        """
        mapping = {
            self.FAILED_TO_START_DUE_TO_NO_CAPACITY: RetryEvent.NO_CAPACITY,
            self.INTERRUPTED_BY_NO_CAPACITY: RetryEvent.INTERRUPTION,
        }
        default = RetryEvent.ERROR if self.to_status() == JobStatus.FAILED else None
        return mapping.get(self, default)

    def to_error(self) -> Optional[str]:
        # Should return None for values that are already
        # handled and shown in status_message.
        error_mapping = {
            JobTerminationReason.INSTANCE_UNREACHABLE: "instance unreachable",
            JobTerminationReason.INSTANCE_ACCESS_REVOKED: "instance access revoked",
            JobTerminationReason.WAITING_INSTANCE_LIMIT_EXCEEDED: "waiting instance limit exceeded",
            JobTerminationReason.WAITING_RUNNER_LIMIT_EXCEEDED: "waiting runner limit exceeded",
            JobTerminationReason.VOLUME_ERROR: "volume error",
            JobTerminationReason.GATEWAY_ERROR: "gateway error",
            JobTerminationReason.SCALED_DOWN: "scaled down",
            JobTerminationReason.INACTIVITY_DURATION_EXCEEDED: "inactivity duration exceeded",
            JobTerminationReason.TERMINATED_DUE_TO_UTILIZATION_POLICY: "utilization policy",
            JobTerminationReason.PORTS_BINDING_FAILED: "ports binding failed",
            JobTerminationReason.CREATING_CONTAINER_ERROR: "runner error",
            JobTerminationReason.EXECUTOR_ERROR: "executor error",
            JobTerminationReason.MAX_DURATION_EXCEEDED: "max duration exceeded",
            JobTerminationReason.LOG_QUOTA_EXCEEDED: "log quota exceeded",
        }
        return error_mapping.get(self)


class Requirements(CoreModel):
    resources: ResourcesSpec
    max_price: Optional[float] = None
    spot: Optional[bool] = None
    reservation: Optional[str] = None
    multinode: Optional[bool] = None
    """Backends can use `multinode` to filter out offers when some offers support multinode and some do not.
    """
    backend_options: Optional[List[AnyBackendProfileOptions]] = None

    def pretty_format(self, resources_only: bool = False):
        res = self.resources.pretty_format()
        if not resources_only:
            if self.spot is not None:
                res += f", {'spot' if self.spot else 'on-demand'}"
            if self.max_price is not None:
                res += f" under {format_price(self.max_price)} per hour"
        return res


class JobSSHKey(CoreModel):
    private: str
    public: str


class ProbeSpec(CoreModel):
    type: Literal["http"]
    """`type` currently expects `http`, but other probe types such as `exec` may be added later."""
    url: str
    method: HTTPMethod = DEFAULT_PROBE_METHOD
    headers: list[HTTPHeaderSpec] = []
    body: Optional[str] = None
    timeout: int
    interval: int
    ready_after: int
    until_ready: bool = DEFAULT_PROBE_UNTIL_READY


class JobSpec(CoreModel):
    # Fields renamed in Python keep their old names in JSON, which is what the DB, the runner,
    # and the API see
    model_config = ConfigDict(
        serialize_by_alias=True, validate_by_name=True, validate_by_alias=True
    )

    replica_num: int = 0
    """`replica_num` uses a default value for backward compatibility."""
    job_num: int
    job_name: str
    jobs_per_replica: int = 1
    """`jobs_per_replica` uses a default value for backward compatibility."""
    replica_group: str = DEFAULT_REPLICA_GROUP_NAME
    app_specs: Optional[List[AppSpec]] = None
    user: Optional[UnixUser] = None
    """`user` uses a default value for backward compatibility."""
    commands: List[str]
    stop_commands: Optional[List[str]] = None
    """The command the runner runs to stop the job instead of interrupting it, built from the
    configuration's `stop_commands` the way `commands` is. `None` if there are none, so that job
    specs of runs without them stay unchanged, and so do jobs submitted before it was added.
    """
    env: Dict[str, str]
    home_dir: Optional[str] = None
    image_name: str
    privileged: bool = False
    single_branch: Optional[bool] = None
    max_duration: Optional[int] = None
    volume_detach_duration: Annotated[
        Optional[int],
        Field(
            alias="stop_duration",
            description=(
                "The maximum duration of detaching the job's volumes, in seconds."
                " After it elapses, volumes that are still attached are force detached."
                " `null` means never."
                " Named `stop_duration` for compatibility: it is unrelated to the run's"
                " `stop_duration`"
            ),
        ),
    ] = None
    utilization_policy: Optional[UtilizationPolicy] = None
    registry_auth: Optional[RegistryAuth] = None
    requirements: Requirements
    retry: Optional[Retry] = None
    volumes: Optional[List[MountPoint]] = None
    ssh_key: Optional[JobSSHKey] = None
    working_dir: Optional[str] = None
    repo_data: Annotated[Optional[AnyRunRepoData], Field(discriminator="repo_type")] = None
    """`repo_data` is optional for client compatibility with pre-0.19.17 servers and for jobs
    submitted before 0.19.17. All new jobs are expected to have non-`None` `repo_data`.
    For `--no-repo` runs, `repo_data` is `VirtualRunRepoData()`.
    """
    # TODO: drop this compatibility note when support for jobs submitted before 0.19.17 is no longer relevant.
    repo_code_hash: Optional[str] = None
    """`repo_code_hash` can be `None` because it is not used for the repo or because the job was
    submitted before 0.19.17. See `_get_repo_code_hash` for how to get the correct value.
    """
    repo_dir: str = LEGACY_REPO_DIR
    """`repo_dir` was added in 0.19.27 and uses a default value for backward compatibility."""
    repo_exists_action: Optional[RepoExistsAction] = None
    """`repo_exists_action` is `None` for jobs without a repo and for jobs submitted by pre-0.20.0 clients."""
    file_archives: list[FileArchiveMapping] = []
    service_port: Optional[int] = None
    """`service_port` is `None` for non-services and pre-0.19.19 services. See `get_service_port`."""
    probes: list[ProbeSpec] = []
    node_group_index: int = 0
    """`node_group_index` uses a default value for backward compatibility."""
    node_group_name: str = DEFAULT_REPLICA_GROUP_NAME
    """`node_group_name` uses a default value for backward compatibility."""
    node_group_job_index: int = 0
    """That node's index inside its group (0 .. group.nodes-1).
    Example:
      groups:
        - nodes: 2   # jobs get node_group_job_index 0 and 1
        - nodes: 1   # job gets node_group_job_index 0
    Default for backward compatibility.
    """


class JobProvisioningData(CoreModel):
    """
    Describes the instance: a VM or a host, or the job's container on container-based backends.
    The instance stores it, and each job on the instance stores a copy.

    If the instance is shared (see `JobRuntimeData.blocks`), `instance_type` in the job's copy is
    the job's share of the instance. All other fields, including `price`, describe the whole
    instance. Jobs assigned by older servers have the whole instance's `instance_type`, so read
    the job's instance type with `get_job_instance_type()`.
    """

    backend: BackendType
    base_backend: Optional[BackendType] = None
    """`base_backend` may be set when a backend provisions an instance in another backend and wants
    to record that backend as `base_backend`.
    """
    instance_type: InstanceType
    instance_id: str
    hostname: Optional[str] = None
    """`hostname` may not be set immediately after instance provisioning.
    It is set to a public IP or, if public IPs are disabled, to a private IP.
    """
    internal_ip: Optional[str] = None
    public_ip_enabled: bool = True
    """`public_ip_enabled` is used to distinguish instances with and without public IPs.
    `hostname` being `None` is not enough because it can be filled after provisioning.
    """
    instance_network: Optional[str] = None
    """`instance_network` stores the multimode installation network, specified as
    `<ip address>/<netmask>`. `internal_ip` will be selected from the specified network.
    """
    region: str
    availability_zone: Optional[str] = None
    reservation: Optional[str] = None
    price: float
    max_price: Optional[float] = None
    """`max_price` is the price per hour above which the provider interrupts the spot instance.
    `None` if there is no limit or it is not known.
    """
    username: str
    ssh_port: Optional[int] = None
    """`ssh_port` may be different from 22 for some backends and may not be set immediately after
    instance provisioning.
    """
    dockerized: bool
    """`dockerized` is `True` when the backend starts the shim."""
    ssh_proxy: Optional[SSHConnectionParams] = None
    backend_data: Optional[str] = None
    """`backend_data` stores backend-specific data in JSON."""
    gpu_driver: Optional[GpuDriverInfo] = None
    """`gpu_driver` is the accelerator driver installed on the host, when known.
    Detected via the shim for VM-based backends and SSH fleets; taken from the
    provider API or node labels for some container-based backends. May be set
    after provisioning.
    """

    def get_base_backend(self) -> BackendType:
        if self.base_backend is not None:
            return self.base_backend
        return self.backend


class JobRuntimeData(CoreModel):
    """
    Holds various information only available after the job is submitted, such as:
        * blocks of the instance occupied by the job
        * volumes used by the job
        * resource constraints for container (depend on the instance)
        * port mapping (reported by the shim only after the container is started)

    Some fields are mutable, for example, `ports` only available when the shim starts
    the container.
    """

    network_mode: NetworkMode
    gpu: Optional[int] = None
    """`gpu` stores the GPU resource share. `None` means all available with no limit."""
    cpu: Optional[float] = None
    """`cpu` stores the CPU resource share. `None` means all available with no limit."""
    memory: Optional[Memory] = None
    """`memory` stores the memory resource share. `None` means all available with no limit."""
    ports: Optional[dict[int, int]] = None
    """`ports` stores the container-to-host port mapping reported by shim. It is an empty dict if
    `network_mode == NetworkMode.HOST`. `None` if data is not yet available
    on VM-based backends and SSH instances, or not applicable on container-based backends.
    """
    volume_names: Optional[list[str]] = None
    """`volume_names` stores the list of volumes used by the job. It is `None` for backward compatibility."""
    offer: Optional[InstanceOfferWithAvailability] = None
    """`offer` stores the offer the job was assigned, the job's share of the instance if the
    instance is shared. It is not updated after provisioning, so it may differ from what the job
    got. It is written only for older servers and clients; read `blocks`, `total_blocks`, and the
    job's `JobProvisioningData` instead. It is `None` for backward compatibility.
    """
    blocks: Optional[int] = None
    """`blocks` stores the number of the instance's blocks the job occupies. It is `None` if the job
    was assigned by an older server; read it with `get_job_blocks()`.
    """
    total_blocks: Optional[int] = None
    """`total_blocks` stores the number of blocks the instance is split into. It is `None` if the
    job was assigned by an older server; read it with `get_job_blocks()`.
    """
    working_dir: Optional[str] = None
    """`working_dir` stores the resolved working directory reported by the runner.
    `None` if the runner has not reported it yet or if it is an old runner.
    """
    username: Optional[str] = None
    """`username` stores the resolved OS username reported by the runner.
    `None` if the runner has not reported it yet or if it is an old runner.
    """


class ClusterInfo(CoreModel):
    job_ips: List[str]
    master_job_ip: str
    gpus_per_job: int
    """GPU count on this node only."""
    gpus_per_node: List[int] = []
    """GPU count for each node in the run, in `job_ips` order.
    Used for heterogeneous node groups where nodes can have different GPU
    counts (e.g. `[2, 8]`). `0` means CPU-only. Empty for older servers.
    """


class Probe(CoreModel):
    success_streak: int


class ImagePullProgress(CoreModel):
    downloaded_bytes: int
    extracted_bytes: int
    total_bytes: int
    """An estimate of the number of bytes to be downloaded and extracted during this pull.
    Does not include cached layers that existed on the instance before the pull.
    """
    is_total_bytes_final: bool
    """Whether `total_bytes` is believed to be the correct final value.
    If `False`, then `total_bytes` is a lower estimate.
    """


class JobSubmission(CoreModel):
    id: UUID4
    submission_num: int
    deployment_num: int = 0
    """`deployment_num` uses a default value for compatibility with pre-0.19.14 servers."""
    submitted_at: datetime
    last_processed_at: datetime
    finished_at: Optional[datetime] = None
    inactivity_secs: Optional[int] = None
    status: JobStatus
    status_message: str = ""
    """`status_message` uses a default value for backward compatibility."""
    termination_reason: Optional[str] = None
    """`termination_reason` stores `JobTerminationReason`.
    `str` allows adding new enum members without breaking compatibility with old clients.
    """
    termination_reason_message: Optional[str] = None
    exit_status: Optional[int] = None
    """`exit_status` is `-N` if the job's process was killed by signal `N`, e.g. `-9` for
    `SIGKILL`, as in Python's `subprocess`. The process is the shell running the job's commands,
    so this happens only if the shell has replaced itself with the command that got the signal.
    Otherwise, the shell exits with `128 + N`. Older runners report `-1` for any signal.
    """
    job_provisioning_data: Optional[JobProvisioningData] = None
    job_runtime_data: Optional[JobRuntimeData] = None
    error: Optional[str] = None
    probes: list[Probe] = []
    image_pull_progress: Optional[ImagePullProgress] = None
    provider_ref: Optional[str] = None
    """`provider_ref` to set on provider resources created by `run_job()` for this submission.
    The server sets it from the submission's placeholder instance before calling `run_job()`.
    It's not stored with the submission.
    """

    @property
    def age(self) -> timedelta:
        return common_utils.get_current_datetime() - self.submitted_at

    @property
    def duration(self) -> timedelta:
        end_time = common_utils.get_current_datetime()
        if self.finished_at is not None:
            end_time = self.finished_at
        return end_time - self.submitted_at


class JobConnectionInfo(CoreModel):
    ide_name: Annotated[
        Optional[str], Field(description="Dev environment IDE name for UI, human-readable.")
    ] = None
    attached_ide_url: Annotated[
        Optional[str],
        Field(
            description=(
                "Dev environment IDE URL."
                " Not set if the job has not started yet."
                " Only works if the user is attached to the run via CLI or Python API."
            )
        ),
    ] = None
    proxied_ide_url: Annotated[
        Optional[str],
        Field(
            description=(
                "Dev environment IDE URL."
                " Not set if the job has hot started yet or sshproxy is not configured."
            )
        ),
    ] = None
    attached_ssh_command: Annotated[
        Optional[list[str]],
        Field(
            description=(
                "SSH command to connect to the job, list of command line arguments."
                " Only works if the user is attached to the run via CLI or Python API."
            )
        ),
    ] = None
    proxied_ssh_command: Annotated[
        Optional[list[str]],
        Field(
            description=(
                "SSH command to connect to the job, list of command line arguments."
                " Not set if sshproxy is not configured."
            )
        ),
    ] = None
    sshproxy_hostname: Annotated[
        Optional[str],
        Field(description="sshproxy hostname. Not set if sshproxy is not configured."),
    ] = None
    sshproxy_port: Annotated[
        Optional[int],
        Field(
            description=(
                "ssproxy port. Not set if sshproxy is not configured."
                " May be not set if it is equal to the default SSH port 22."
            )
        ),
    ] = None
    sshproxy_upstream_id: Annotated[
        Optional[str],
        Field(
            description=(
                "sshproxy identifier for this job. SSH clients send this identifier as a username"
                " to indicate which job they wish to connect."
                " Not set if sshproxy is not configured."
            )
        ),
    ] = None


class Job(CoreModel):
    job_spec: JobSpec
    job_submissions: List[JobSubmission]
    job_connection_info: Optional[JobConnectionInfo] = None


class RunSpec(CoreModel):
    model_config = ConfigDict(json_schema_extra=drop_merged_profile)

    # TODO: consider removing `run_name` here because it is already passed in `configuration`.
    run_name: Annotated[
        Optional[str],
        Field(description="The run name. If not set, the run name is generated automatically."),
    ] = None
    repo_id: Annotated[
        Optional[str],
        Field(
            description=(
                "Same `repo_id` that is specified when initializing the repo"
                " by calling the `/api/project/{project_name}/repos/init` endpoint."
                " If not specified, a default virtual repo is used."
            )
        ),
    ] = None
    repo_data: Annotated[
        Optional[AnyRunRepoData],
        Field(
            discriminator="repo_type",
            description="The repo data such as the current branch and commit.",
        ),
    ] = None
    repo_code_hash: Annotated[
        Optional[str],
        Field(description="The hash of the repo diff. Can be omitted if there is no repo diff."),
    ] = None
    repo_dir: Annotated[
        Optional[str],
        Field(
            description=(
                "The repo path inside the container. Relative paths are resolved"
                " relative to the working directory."
            )
        ),
    ] = None
    file_archives: Annotated[
        list[FileArchiveMapping],
        Field(description="The list of file archive ID to container path mappings."),
    ] = []
    working_dir: Optional[str] = None
    """`working_dir` is kept for compatibility with old clients that still send it, even though the
    server uses `configuration.working_dir` since 0.19.27 and ignores this field.
    """
    configuration_path: Annotated[
        Optional[str],
        Field(
            description=(
                "The path to the run configuration YAML file."
                " It can be omitted when using the programmatic API."
            )
        ),
    ] = None
    configuration: Annotated[AnyRunConfiguration, Field(discriminator="type")]
    profile: Annotated[Optional[Profile], Field(description="The profile parameters")] = None
    ssh_key_pub: Annotated[
        Optional[str],
        Field(
            description="The contents of the SSH public key that will be used to connect to the run."
            " Can be empty only before the run is submitted."
        ),
    ] = None
    # TODO: consider a `property` or `cached_property` instead of an excluded field.
    merged_profile: Annotated[Profile, Field(exclude=True)] = None
    """`merged_profile` stores profile parameters merged from `profile` and `configuration`.
    Read profile parameters from `merged_profile` instead of `profile` directly.
    """

    @model_validator(mode="after")
    def _merged_profile(self) -> Self:
        if self.profile is None:
            merged_profile = Profile(name="default")
        else:
            merged_profile = self.profile.model_copy(deep=True)
        for key in ProfileParams.model_fields:
            conf_val = getattr(self.configuration, key, None)
            if conf_val is not None:
                setattr(merged_profile, key, conf_val)
        if merged_profile.creation_policy is None:
            merged_profile.creation_policy = CreationPolicy.REUSE_OR_CREATE
        self.merged_profile = merged_profile
        return self


class ServiceModelSpec(CoreModel):
    name: str
    base_url: Annotated[
        str, Field(description="Full URL or path relative to dstack-server's base URL")
    ]
    type: str


class ServiceSpec(CoreModel):
    url: Annotated[str, Field(description="Full URL or path relative to dstack-server's base URL")]
    model: Optional[ServiceModelSpec] = None
    options: Dict[str, Any] = {}

    def get_domain(self) -> Optional[str]:
        return urlparse(self.url).hostname

    def get_model_options(self) -> Optional[AnyModel]:
        """
        Returns the `model` of the service configuration, as the server saved it in `options`.
        `None` if the service declares no model.
        """
        model_options = self.options.get("openai", {}).get("model")
        if model_options is None:
            return None
        return validate_extra_ignore(AnyModel, model_options)


class RunStatus(str, Enum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    PROVISIONING = "provisioning"
    RUNNING = "running"
    TERMINATING = "terminating"
    TERMINATED = "terminated"
    FAILED = "failed"
    DONE = "done"

    @classmethod
    def finished_statuses(cls) -> List["RunStatus"]:
        return [cls.TERMINATED, cls.FAILED, cls.DONE]

    def is_finished(self):
        return self in self.finished_statuses()


class RunFleet(CoreModel):
    id: UUID4
    name: str


class Run(CoreModel):
    id: UUID4
    project_name: str
    user: str
    fleet: Optional[RunFleet] = None
    submitted_at: datetime
    last_processed_at: datetime
    status: RunStatus
    status_message: str = ""
    """`status_message` uses a default value for backward compatibility."""
    termination_reason: Optional[str] = None
    """`termination_reason` stores `RunTerminationReason`.
    `str` allows adding new enum members without breaking compatibility with old clients.
    """
    termination_reason_message: Optional[str] = None
    """`termination_reason_message` details a run-level failure that no job explains."""
    run_spec: RunSpec
    jobs: List[Job]
    latest_job_submission: Optional[JobSubmission] = None
    cost: float = 0.0
    service: Optional[ServiceSpec] = None
    deployment_num: int = 0
    """`deployment_num` uses a default value for compatibility with pre-0.19.14 servers."""
    error: Optional[str] = None
    deleted: Optional[bool] = None
    next_triggered_at: Optional[datetime] = None

    def is_deployment_in_progress(self) -> bool:
        return any(
            not j.job_submissions[-1].status.is_finished()
            and j.job_submissions[-1].deployment_num != self.deployment_num
            for j in self.jobs
        )


class JobPlan(CoreModel):
    job_spec: JobSpec
    offers: List[InstanceOfferWithAvailability]
    total_offers: int
    max_price: Optional[float] = None
    interrupts_jobs: bool = False
    """The run interrupts jobs of the projects that import the project's fleet if not enough
    matching instances are idle."""


class RunPlan(CoreModel):
    project_name: str
    user: str
    run_spec: RunSpec
    effective_run_spec: Optional[RunSpec] = None
    job_plans: List[JobPlan]
    current_resource: Optional[Run] = None
    action: ApplyAction

    def get_effective_run_spec(self) -> RunSpec:
        if self.effective_run_spec is not None:
            return self.effective_run_spec
        return self.run_spec


class ApplyRunPlanInput(CoreModel):
    run_spec: RunSpec
    current_resource: Annotated[
        Optional[Run],
        Field(
            description=(
                "The expected current resource."
                " If the resource has changed, the apply fails unless `force: true`."
            )
        ),
    ] = None


def get_policy_map(spot_policy: Optional[SpotPolicy], default: SpotPolicy) -> Optional[bool]:
    """
    Map profile.spot_policy[SpotPolicy|None] to requirements.spot[bool|None]
    """
    if spot_policy is None:
        spot_policy = default
    policy_map = {
        SpotPolicy.AUTO: None,
        SpotPolicy.SPOT: True,
        SpotPolicy.ONDEMAND: False,
    }
    return policy_map[spot_policy]


def get_job_blocks(job_runtime_data: Optional[JobRuntimeData]) -> tuple[int, int]:
    """
    Returns the number of the instance's blocks the job occupies and the number of blocks
    the instance is split into. Both are `1` if the instance is not shared.
    """
    if job_runtime_data is None:
        return 1, 1
    if job_runtime_data.blocks is not None and job_runtime_data.total_blocks is not None:
        return job_runtime_data.blocks, job_runtime_data.total_blocks
    # Assigned by an older server
    if job_runtime_data.offer is not None:
        return job_runtime_data.offer.blocks, job_runtime_data.offer.total_blocks
    return 1, 1


def get_job_instance_type(
    job_provisioning_data: JobProvisioningData, job_runtime_data: Optional[JobRuntimeData]
) -> InstanceType:
    """
    Returns the job's instance type, the job's share of the instance if the instance is shared.
    """
    if (
        job_runtime_data is not None
        and job_runtime_data.blocks is None
        and job_runtime_data.offer is not None
        and job_runtime_data.offer.total_blocks > 1
    ):
        # Older servers copied the whole instance type to the job's provisioning data,
        # and only `offer` has the job's share.
        return job_runtime_data.offer.instance
    return job_provisioning_data.instance_type


def get_service_port(job_spec: JobSpec, configuration: ServiceConfiguration) -> int:
    # Compatibility with pre-0.19.19 job specs that do not have the `service_port` property.
    # TODO: drop when pre-0.19.19 jobs are no longer relevant.
    if job_spec.service_port is None:
        return configuration.port.container_port
    return job_spec.service_port
