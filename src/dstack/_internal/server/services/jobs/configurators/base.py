import json
import shlex
import sys
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Dict, List, Optional

import gpuhunt
from cachetools import TTLCache, cached

from dstack._internal import settings
from dstack._internal.core.consts import (
    DSTACK_RUN_SERVER_URL,
    DSTACK_SERVER_URL_ENV,
)
from dstack._internal.core.errors import (
    DockerRegistryError,
    JobConfigurationError,
    TransientDockerRegistryError,
    TransientJobConfigurationError,
)
from dstack._internal.core.models.common import RegistryAuth
from dstack._internal.core.models.configurations import (
    DEFAULT_PROBE_INTERVAL,
    DEFAULT_PROBE_METHOD,
    DEFAULT_PROBE_READY_AFTER,
    DEFAULT_PROBE_TIMEOUT,
    DEFAULT_PROBE_UNTIL_READY,
    DEFAULT_PROBE_URL,
    DEFAULT_REPLICA_GROUP_NAME,
    LEGACY_REPO_DIR,
    OPENAI_MODEL_PROBE_TIMEOUT,
    HTTPHeaderSpec,
    NodeGroup,
    PortMapping,
    ProbeConfig,
    PythonVersion,
    ReplicaGroup,
    RepoExistsAction,
    RunConfigurationType,
    ServiceConfiguration,
)
from dstack._internal.core.models.profiles import (
    DEFAULT_VOLUME_DETACH_DURATION,
    SpotPolicy,
    UtilizationPolicy,
)
from dstack._internal.core.models.runs import (
    AppSpec,
    JobSpec,
    JobSSHKey,
    ProbeSpec,
    Requirements,
    Retry,
    RunSpec,
)
from dstack._internal.core.models.services import OpenAIChatModel
from dstack._internal.core.models.unix import UnixUser
from dstack._internal.core.models.volumes import MountPoint, VolumeMountPoint
from dstack._internal.core.services.profiles import get_retry
from dstack._internal.core.services.ssh.ports import filter_reserved_ports
from dstack._internal.server.services.docker import (
    ImageConfig,
    apply_server_docker_defaults,
    get_image_config_and_cpu_architectures,
)
from dstack._internal.server.services.readiness_gates import get_readiness_gate_env
from dstack._internal.utils import crypto
from dstack._internal.utils.common import run_async
from dstack._internal.utils.interpolator import InterpolatorError, VariablesInterpolator
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import is_absolute_posix_path

logger = get_logger(__name__)


DSTACK_DIR = "/dstack"
DSTACK_PROFILE_PATH = f"{DSTACK_DIR}/profile"

# A directory with preinstalled Python builds in dstackai/base image
UV_PYTHON_INSTALL_DIR = "/opt/uv/python"

# A non-existent image name used to signal that the image registry must never be requested
# and some dummy defaults should be used instead.
# As a job with such an image cannot be started, this special value only makes sense
# when used for offer collection (via `/runs/get_plan` with `for_offers_only`), not
# regular run planning/submission.
# Specifying a single "magic" value is still hacky but better than requiring clients to set
# an ever-growing list of optional configuration fields such as `commands`/`entrypoint`,
# `user`, `resources.cpu.arch`.
# In addition, it has a special effect on `resources.cpu.arch` -- unlike unset image,
# which defaults the arch to x86-only (as the default dstack image doesn't support ARM),
# this dummy image leaves the arch unset.
DUMMY_IMAGE_NAME = "scratch"


def get_default_python_verison() -> str:
    version_info = sys.version_info
    python_version_str = f"{version_info.major}.{version_info.minor}"
    try:
        return PythonVersion(python_version_str).value
    except ValueError:
        raise JobConfigurationError(
            "Failed to use the system Python version. "
            f"Python {python_version_str} is not supported."
        )


def get_default_image(nvcc: bool = False) -> str:
    """
    Note: May be overridden by dstack (e.g., EFA-enabled version for AWS EFA-capable instances).
    See `dstack._internal.server.services.backends.provisioning.resolve_provisioning_image`
    for details.

    Args:
        nvcc: If True, returns 'devel' variant, otherwise 'base'.
    """
    return f"{settings.DSTACK_DOCKER_BASE_IMAGE}:{settings.DSTACK_DOCKER_BASE_IMAGE_VERSION}-{'devel' if nvcc else 'base'}-ubuntu{settings.DSTACK_DOCKER_BASE_IMAGE_UBUNTU_VERSION}"


@dataclass(frozen=True)
class NodeGroupJobContext:
    group: NodeGroup
    group_index: int
    job_index: int


class JobConfigurator(ABC):
    TYPE: RunConfigurationType

    _image_config: Optional[ImageConfig] = None
    _image_cpu_architectures: Optional[set[gpuhunt.CPUArchitecture]] = None
    # JobSSHKey should be shared for all jobs in a replica for inter-node communication.
    _job_ssh_key: Optional[JobSSHKey] = None

    def __init__(
        self,
        run_spec: RunSpec,
        secrets: Optional[Dict[str, str]] = None,
        replica_group_name: Optional[str] = None,
    ):
        self.run_spec = run_spec
        self.secrets = secrets or {}
        self.replica_group_name = replica_group_name

    async def get_job_specs(self, replica_num: int) -> List[JobSpec]:
        job_spec = await self._get_job_spec(replica_num=replica_num, job_num=0, jobs_per_replica=1)
        return [job_spec]

    @abstractmethod
    def _shell_commands(self, node_group: Optional[NodeGroup] = None) -> List[str]:
        pass

    @abstractmethod
    def _stop_shell_commands(self, node_group: Optional[NodeGroup] = None) -> List[str]:
        pass

    @abstractmethod
    def _default_single_branch(self) -> bool:
        pass

    @abstractmethod
    def _default_max_duration(self) -> Optional[int]:
        pass

    @abstractmethod
    def _spot_policy(self) -> SpotPolicy:
        pass

    def _reservation(self) -> Optional[str]:
        return self.run_spec.merged_profile.reservation

    @abstractmethod
    def _ports(self, node_group: Optional[NodeGroup] = None) -> List[PortMapping]:
        pass

    async def _get_image_config(self) -> ImageConfig:
        image_config, _ = await self._get_image_config_and_cpu_architectures()
        return image_config

    async def _get_image_config_and_cpu_architectures(
        self,
    ) -> tuple[ImageConfig, set[gpuhunt.CPUArchitecture]]:
        if self._image_config is not None:
            assert self._image_cpu_architectures is not None
            return self._image_config, self._image_cpu_architectures
        image_name = self._image_name()
        assert image_name != DUMMY_IMAGE_NAME
        interpolate = VariablesInterpolator({"secrets": self.secrets}).interpolate_or_error
        registry_auth = self.run_spec.configuration.registry_auth
        if registry_auth is not None:
            try:
                registry_auth = RegistryAuth(
                    username=interpolate(registry_auth.username),
                    password=interpolate(registry_auth.password),
                )
            except InterpolatorError as e:
                raise JobConfigurationError(e.args[0])
        image_name, registry_auth = apply_server_docker_defaults(image_name, registry_auth)
        image_config, cpu_architectures = await run_async(
            _get_image_config_and_cpu_architectures,
            image_name,
            registry_auth,
        )
        self._image_config = image_config
        self._image_cpu_architectures = cpu_architectures
        return image_config, cpu_architectures

    async def _get_job_spec(
        self,
        replica_num: int,
        job_num: int,
        jobs_per_replica: int,
        node_group_context: Optional[NodeGroupJobContext] = None,
    ) -> JobSpec:
        node_group = node_group_context.group if node_group_context is not None else None
        job_spec = JobSpec(
            replica_num=replica_num,  # TODO(egor-s): add to env variables in the runner
            job_num=job_num,
            job_name=f"{self.run_spec.run_name}-{job_num}-{replica_num}",
            jobs_per_replica=jobs_per_replica,
            replica_group=self.replica_group_name or DEFAULT_REPLICA_GROUP_NAME,
            app_specs=self._app_specs(node_group),
            commands=await self._commands(node_group),
            stop_commands=self._stop_commands(node_group),
            env=self._env(),
            home_dir=self._home_dir(),
            image_name=self._image_name(),
            user=await self._user(),
            privileged=self._privileged(),
            single_branch=self._single_branch(),
            max_duration=self._max_duration(),
            volume_detach_duration=self._volume_detach_duration(),
            utilization_policy=self._utilization_policy(),
            registry_auth=self._registry_auth(),
            requirements=await self._requirements(jobs_per_replica, node_group),
            retry=self._retry(),
            working_dir=self._working_dir(),
            volumes=self._volumes(job_num),
            ssh_key=await self._ssh_key(jobs_per_replica),
            repo_data=self.run_spec.repo_data,
            repo_code_hash=self.run_spec.repo_code_hash,
            repo_dir=self._repo_dir(),
            repo_exists_action=self._repo_exists_action(),
            file_archives=self.run_spec.file_archives,
            service_port=self._service_port(),
            probes=self._probes(),
            node_group_index=(
                node_group_context.group_index if node_group_context is not None else 0
            ),
            node_group_name=(
                node_group.required_name if node_group is not None else DEFAULT_REPLICA_GROUP_NAME
            ),
            node_group_job_index=(
                node_group_context.job_index if node_group_context is not None else 0
            ),
        )
        return job_spec

    def _shell(self) -> str:
        shell = self.run_spec.configuration.shell
        if shell is not None:
            path = PurePosixPath(shell)
            if path.is_absolute():
                return shell
            return str("/bin" / path)
        if self.run_spec.configuration.image is None:  # dstackai/base
            return "/bin/bash"
        return "/bin/sh"

    async def _commands(self, node_group: Optional[NodeGroup] = None) -> List[str]:
        if self.run_spec.configuration.entrypoint is not None:  # docker-like format
            assert self.run_spec.configuration.type != "dev-environment"
            entrypoint = shlex.split(self.run_spec.configuration.entrypoint)
            commands = self.run_spec.configuration.commands
        elif shell_commands := self._shell_commands(node_group):
            entrypoint = [self._shell(), "-i", "-c"]
            dstack_image_commands = self._dstack_image_commands()
            commands = [_join_shell_commands(dstack_image_commands + shell_commands)]
        elif self._image_name() == DUMMY_IMAGE_NAME:
            entrypoint = []
            commands = [":"]
        else:  # custom docker image without commands
            image_config = await self._get_image_config()
            entrypoint = image_config.entrypoint or []
            commands = image_config.cmd or []

        result = entrypoint + commands
        if not result:
            raise JobConfigurationError(
                "Could not determine what command to run. "
                "Please specify either `commands` or `entrypoint` in your run configuration"
            )

        return result

    def _stop_commands(self, node_group: Optional[NodeGroup] = None) -> Optional[List[str]]:
        # Not prepended with `_dstack_image_commands()`: they set up the container, and would
        # recreate the venv the job is using
        stop_commands = self._stop_shell_commands(node_group)
        if not stop_commands:
            return None
        return [self._shell(), "-i", "-c", _join_shell_commands(stop_commands)]

    def _dstack_image_commands(self) -> List[str]:
        if self.run_spec.configuration.docker is True:
            return ["start-dockerd"]
        if (
            self.run_spec.configuration.image is not None
            or self.run_spec.configuration.entrypoint is not None
        ):
            return []
        python = self._python()
        return [
            f"eval $(echo 'export DSTACK_VENV_DIR={DSTACK_DIR}/venv' | sudo tee -a {DSTACK_PROFILE_PATH})",
            # Make sure /dstack/venv is owned by the current user.
            # XXX: Generally, /dstack and all its descendants should be owned by root, as it is
            # intended to be a place for files shared by all users, but since a non-root user
            # should be able to install packages via pip and we want to avoid cluttering the user's
            # home dir if possible, we make the venv dir owned by the current user rather than
            # creating it inside the user's home or (even worse) making /dstack/venv
            # world-writable.
            "sudo rm -rf $DSTACK_VENV_DIR",
            "sudo mkdir $DSTACK_VENV_DIR",
            "sudo chown $(id -u):$(id -g) $DSTACK_VENV_DIR",
            # `uv` may emit:
            # > warning: `VIRTUAL_ENV=/dstack/venv` does not match the project environment path
            # > `.venv` and will be ignored; use `--active` to target the active environment
            # > instead
            # Safe to ignore, reusing dstack's venv for `uv` is discouraged (it should only be
            # used for legacy `pip`-based configurations). `--no-active` suppresses the warning.
            # Alternatively, the user can call `deactivate` once before using `uv`.
            # If the user really wants to reuse dstack's venv, they must spefify `--active`.
            # Use the preinstalled Python build if available, otherwise let `uv` download it.
            # The subshell keeps the `UV_*` variables out of the user's commands.
            (
                f"(if UV_PYTHON_INSTALL_DIR={UV_PYTHON_INSTALL_DIR} uv python find {python} > /dev/null 2>&1;"
                f" then export UV_PYTHON_INSTALL_DIR={UV_PYTHON_INSTALL_DIR} UV_PYTHON_DOWNLOADS=never; fi;"
                f" uv venv -q --prompt dstack -p {python} --seed $DSTACK_VENV_DIR)"
            ),
            f"eval $(echo '. $DSTACK_VENV_DIR/bin/activate' | sudo tee -a {DSTACK_PROFILE_PATH})",
        ]

    def _app_specs(self, node_group: Optional[NodeGroup] = None) -> List[AppSpec]:
        specs = []
        for i, pm in enumerate(filter_reserved_ports(self._ports(node_group))):
            specs.append(
                AppSpec(
                    port=pm.container_port,
                    map_to_port=pm.local_port,
                    app_name=f"app_{i}",
                )
            )
        return specs

    def _env(self) -> Dict[str, str]:
        env = self.run_spec.configuration.env.as_dict()
        if self._dstack():
            env.setdefault(DSTACK_SERVER_URL_ENV, DSTACK_RUN_SERVER_URL)
        replica_group_name = self.replica_group_name or DEFAULT_REPLICA_GROUP_NAME
        for key, value in get_readiness_gate_env(
            self.run_spec.configuration, replica_group_name
        ).items():
            env.setdefault(key, value)
        return env

    def _dstack(self) -> bool:
        return bool(getattr(self.run_spec.configuration, "dstack", False))

    def _home_dir(self) -> Optional[str]:
        return self.run_spec.configuration.home_dir

    def _image_name(self) -> str:
        if self.run_spec.configuration.docker is True:
            return settings.DSTACK_DIND_IMAGE
        elif self.run_spec.configuration.image is not None:
            return self.run_spec.configuration.image
        return get_default_image(nvcc=bool(self.run_spec.configuration.nvcc))

    async def _user(self) -> Optional[UnixUser]:
        user = self.run_spec.configuration.user
        if user is None and self.run_spec.configuration.image is not None:
            if self.run_spec.configuration.image == DUMMY_IMAGE_NAME:
                return None
            image_config = await self._get_image_config()
            user = image_config.user
        if user is None:
            return None
        return UnixUser.parse(user)

    def _privileged(self) -> bool:
        if self.run_spec.configuration.docker is True:
            return True
        return self.run_spec.configuration.privileged

    def _single_branch(self) -> bool:
        if self.run_spec.configuration.single_branch is None:
            return self._default_single_branch()
        return self.run_spec.configuration.single_branch

    def _max_duration(self) -> Optional[int]:
        if self.run_spec.merged_profile.max_duration is None:
            return self._default_max_duration()
        if self.run_spec.merged_profile.max_duration == "off":
            return None
        return self.run_spec.merged_profile.max_duration

    def _volume_detach_duration(self) -> Optional[int]:
        if self.run_spec.merged_profile.volume_detach_duration is None:
            return DEFAULT_VOLUME_DETACH_DURATION
        if self.run_spec.merged_profile.volume_detach_duration == "off":
            return None
        return self.run_spec.merged_profile.volume_detach_duration

    def _utilization_policy(self) -> Optional[UtilizationPolicy]:
        return self.run_spec.merged_profile.utilization_policy

    def _registry_auth(self) -> Optional[RegistryAuth]:
        return self.run_spec.configuration.registry_auth

    async def _requirements(
        self,
        jobs_per_replica: int,
        node_group: Optional[NodeGroup] = None,
    ) -> Requirements:
        resources = self.run_spec.configuration.resources
        image = self.run_spec.configuration.image
        if self.run_spec.configuration.type == "service":
            for group in self.run_spec.configuration.replica_groups:
                if group.name == self.replica_group_name:
                    resources = group.resources
                    if group.image is not None:
                        image = group.image
                    break
        elif self.run_spec.configuration.type == "task" and node_group is not None:
            resources = node_group.resources
        resources = resources.model_copy(deep=True)
        if resources.cpu.arch is None and image != DUMMY_IMAGE_NAME:
            if image is None:
                # dstackai/base or dstackai/dind image, both don't support ARM
                resources.cpu.arch = gpuhunt.CPUArchitecture.X86
            else:
                _, cpu_architectures = await self._get_image_config_and_cpu_architectures()
                if len(cpu_architectures) == 1:
                    resources.cpu.arch = next(iter(cpu_architectures))
                # len(cpu_architectures) > 1 => multi-arch image, keep CPUSpec.arch unset.
                # In the requirements, unset arch means "any architecture supported by the
                # image", unlike the run configuration, where unset arch means "not specified,
                # resolve it here"
        spot_policy = self._spot_policy()
        return Requirements(
            resources=resources,
            max_price=self.run_spec.merged_profile.max_price,
            spot=None if spot_policy == SpotPolicy.AUTO else (spot_policy == SpotPolicy.SPOT),
            reservation=self._reservation(),
            multinode=jobs_per_replica > 1,
            backend_options=self.run_spec.merged_profile.backend_options,
        )

    def _retry(self) -> Optional[Retry]:
        return get_retry(self.run_spec.merged_profile)

    def _repo_dir(self) -> str:
        """
        Returns absolute or relative path
        """
        if repos := self.run_spec.configuration.repos:
            return repos[0].path
        # `repo_dir` may be set while `repos` is empty if the RunSpec was submitted before 0.20.0
        repo_dir = self.run_spec.repo_dir
        # We need this fallback indefinitely, as there may be RunSpecs submitted before
        # `repos[].path` was added, and JobSpec is regenerated from RunSpec on each retry
        # and in-place update.
        if repo_dir is None:
            return LEGACY_REPO_DIR
        return repo_dir

    def _repo_exists_action(self) -> Optional[RepoExistsAction]:
        if not (repos := self.run_spec.configuration.repos):
            # One of:
            # - The configuration without repo submitted by any client.
            # - The configuration _with_ repo submitted by pre-0.20.0 client (the `repos` option
            #   is always excluded by pre-0.20.0 clients for compatibility with pre-0.20.0 servers)
            # In either case, we return None, and runner falls back to "skip" action if needed
            # (the second case, the only action hardcoded in pre-0.20.0 runners)
            return None
        return repos[0].if_exists

    def _working_dir(self) -> Optional[str]:
        """
        Returns absolute path or None

        None means the default working directory taken from the image
        """
        working_dir = self.run_spec.configuration.working_dir
        if working_dir is None or is_absolute_posix_path(working_dir):
            return working_dir
        # Support for pre-0.20.0 configurations
        return str(PurePosixPath(LEGACY_REPO_DIR) / working_dir)

    def _python(self) -> str:
        if self.run_spec.configuration.python is not None:
            return self.run_spec.configuration.python.value
        return get_default_python_verison()

    def _volumes(self, job_num: int) -> List[MountPoint]:
        return interpolate_job_volumes(self.run_spec.configuration.volumes, job_num)

    async def _ssh_key(self, jobs_per_replica: int) -> Optional[JobSSHKey]:
        if jobs_per_replica < 2:
            return None
        if self._job_ssh_key is None:
            private, public = await run_async(
                crypto.generate_rsa_key_pair_bytes, comment="dstack_job"
            )
            self._job_ssh_key = JobSSHKey(
                private=private.decode(),
                public=public.decode(),
            )
        return self._job_ssh_key

    def _service_port(self) -> Optional[int]:
        if isinstance(self.run_spec.configuration, ServiceConfiguration):
            return self.run_spec.configuration.port.container_port
        return None

    def _replica_group(self) -> Optional[ReplicaGroup]:
        conf = self.run_spec.configuration
        if not isinstance(conf, ServiceConfiguration):
            return None
        # `replica_group_name` is unset for services declaring `replicas` instead of
        # `groups`; `replica_groups` synthesizes a group under the default name for them.
        name = self.replica_group_name or DEFAULT_REPLICA_GROUP_NAME
        for group in conf.replica_groups:
            if group.name == name:
                return group
        return None

    def _probes(self) -> list[ProbeSpec]:
        conf = self.run_spec.configuration
        if not isinstance(conf, ServiceConfiguration):
            return []
        if conf.probes is not None:
            return list(map(_probe_config_to_spec, conf.probes))
        # Generate default probe if model is set
        model = conf.model
        if not isinstance(model, OpenAIChatModel):
            return []
        if any(group.router is not None for group in conf.replica_groups):
            group = self._replica_group()
            if group is None or group.router is None:
                # Workers get no default probe: they may not serve HTTP at all (gRPC
                # workers), and they don't receive traffic directly.
                return []
            # The router answers chat completions only once it has workers, which it gets
            # regardless of its own readiness. For SMG routers, dstack registers workers
            # via `ServiceRouterWorkerSyncWorker`, which doesn't check router readiness.
            # Dynamo workers register themselves in etcd, which the Dynamo frontend watches.
        return [_openai_model_probe_spec(model.name, model.prefix)]


def interpolate_job_volumes(
    run_volumes: List[MountPoint],
    job_num: int,
) -> List[MountPoint]:
    if len(run_volumes) == 0:
        return []
    interpolator = VariablesInterpolator(
        namespaces={
            "dstack": {
                "job_num": str(job_num),
                "node_rank": str(job_num),  # an alias for job_num
            }
        }
    )
    job_volumes = []
    for mount_point in run_volumes:
        if not isinstance(mount_point, VolumeMountPoint):
            job_volumes.append(mount_point.model_copy())
            continue
        if isinstance(mount_point.name, str):
            names = [mount_point.name]
        else:
            names = mount_point.name
        try:
            interpolated_names = [interpolator.interpolate_or_error(n) for n in names]
        except InterpolatorError as e:
            raise JobConfigurationError(e.args[0])
        job_volumes.append(
            VolumeMountPoint(
                name=interpolated_names,
                path=mount_point.path,
            )
        )
    return job_volumes


def _probe_config_to_spec(c: ProbeConfig) -> ProbeSpec:
    return ProbeSpec(
        type=c.type,
        url=c.url if c.url is not None else DEFAULT_PROBE_URL,
        timeout=c.timeout if c.timeout is not None else DEFAULT_PROBE_TIMEOUT,
        interval=c.interval if c.interval is not None else DEFAULT_PROBE_INTERVAL,
        ready_after=c.ready_after if c.ready_after is not None else DEFAULT_PROBE_READY_AFTER,
        method=c.method if c.method is not None else DEFAULT_PROBE_METHOD,
        headers=c.headers,
        body=c.body,
        until_ready=c.until_ready if c.until_ready is not None else DEFAULT_PROBE_UNTIL_READY,
    )


def _openai_model_probe_spec(model_name: str, prefix: str) -> ProbeSpec:
    body = json.dumps(
        {
            "model": model_name,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
        }
    )
    return ProbeSpec(
        type="http",
        method="post",
        url=prefix.rstrip("/") + "/chat/completions",
        headers=[
            HTTPHeaderSpec(name="Content-Type", value="application/json"),
        ],
        body=body,
        timeout=OPENAI_MODEL_PROBE_TIMEOUT,
        interval=DEFAULT_PROBE_INTERVAL,
        ready_after=DEFAULT_PROBE_READY_AFTER,
    )


def _join_shell_commands(commands: List[str]) -> str:
    """
    Join commands so that each one runs only if the previous one succeeds.
    """
    script = ""
    for i, cmd in enumerate(commands):
        cmd = cmd.strip()
        if i > 0:
            # `a && b\nc` runs `c` even if `a` fails, so exit explicitly before a multi-line script.
            # Not `a && { b\nc\n}`, since shells ignore `set -e` inside a group followed by `&&`.
            script += " || exit\n" if _is_multiline_script(cmd) else " && "
        if cmd.endswith("&"):  # escape background command
            cmd = "{ %s }" % cmd
        script += cmd
    return script


def _is_multiline_script(cmd: str) -> bool:
    # A single command split with backslashes is safe to join with `&&`. Keeping it that way also
    # avoids changing job specs, which would cause redeployment of running services.
    return "\n" in cmd.replace("\\\n", "")


@cached(
    cache=TTLCache(maxsize=2048, ttl=80),
    lock=threading.Lock(),
)
def _get_image_config_and_cpu_architectures(
    image: str, registry_auth: Optional[RegistryAuth]
) -> tuple[ImageConfig, set[gpuhunt.CPUArchitecture]]:
    try:
        image_config, cpu_architectures = get_image_config_and_cpu_architectures(
            image, registry_auth
        )
    except TransientDockerRegistryError as e:
        raise TransientJobConfigurationError(_get_image_config_error_message(image, e)) from e
    except DockerRegistryError as e:
        raise JobConfigurationError(_get_image_config_error_message(image, e)) from e
    return image_config.config, cpu_architectures


def _get_image_config_error_message(image: str, error: DockerRegistryError) -> str:
    return f"Error pulling configuration for image {image!r} from the docker registry: {error}"
