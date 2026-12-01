import uuid
from collections.abc import Generator
from http import HTTPStatus
from pathlib import Path
from typing import BinaryIO, Dict, List, Literal, Optional, Self, TypeVar, Union, overload

import httpx2
import packaging.version
import pydantic

from dstack._internal.core.consts import DSTACK_PROJECT_ENV
from dstack._internal.core.errors import DstackError
from dstack._internal.core.models.common import (
    CoreModel,
    NetworkMode,
    validate_json_extra_ignore,
)
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.instances import GpuDriverInfo
from dstack._internal.core.models.repos.remote import RemoteRepoCreds
from dstack._internal.core.models.resources import Memory
from dstack._internal.core.models.runs import ClusterInfo, Job, Run
from dstack._internal.core.models.volumes import InstanceMountPoint, Volume, VolumeMountPoint
from dstack._internal.server import settings as server_settings
from dstack._internal.server.schemas.instances import InstanceCheck
from dstack._internal.server.schemas.runner import (
    AdmitVolumeMountsRequest,
    AdmitVolumeMountsResponse,
    ComponentInfo,
    ComponentInstallRequest,
    ComponentListResponse,
    ComponentName,
    FlushVolumesRequest,
    FlushVolumesResponse,
    GPUDevice,
    HealthcheckResponse,
    InstanceHealthResponse,
    InstanceInfoResponse,
    JobInfoResponse,
    LegacyPullResponse,
    LegacyStopBody,
    LegacySubmitBody,
    MetricsResponse,
    PullResponse,
    ShimVolumeInfo,
    ShutdownRequest,
    SubmitBody,
    TaskInfoResponse,
    TaskListResponse,
    TaskStatus,
    TaskSubmitRequest,
    TaskTerminateRequest,
)
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.http import HTTPClient, make_uds_transport
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import PathLike

REQUEST_TIMEOUT = 9
UPLOAD_CODE_REQUEST_TIMEOUT = 60

logger = get_logger(__name__)

LocalAddress = Union[int, Path]
"""A local TCP port or a Unix domain socket path the client connects to."""


_M = TypeVar("_M", bound=CoreModel)
"""A response model parsed from a peer's response body."""

_MAX_ERROR_BODY_BYTES = 512
"""How much of an unusable response body is kept in the error message."""


class PeerConnectionError(DstackError):
    """
    The shim or the runner could not be reached: the SSH tunnel could not be established or
    broke, or the request did not get through. The counterpart of the `*ResponseError`
    families: nothing is known about the peer's state, and retrying may help.
    """


class _ResponseError(DstackError):
    """
    A base implementation for the `*ResponseError` families: the peer was reached and answered,
    but the answer cannot be used. Unlike `PeerConnectionError`, which means the request
    did not get through, repeating the same request is not expected to help.
    """

    def __init__(self, response: httpx2.Response) -> None:
        super().__init__()
        self.response = response

    def __str__(self) -> str:
        return self.message

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.response.status_code})"

    @property
    def message(self) -> str:
        raise NotImplementedError

    @property
    def _request_line(self) -> str:
        request = self.response.request
        # The full URL is noise: the authority is always localhost, since the client always
        # talks to a locally forwarded port or socket.
        return f"{request.method} {request.url.raw_path.decode()}"

    @property
    def _body(self) -> str:
        content = self.response.content
        text = content[:_MAX_ERROR_BODY_BYTES].decode("utf-8", "replace").strip()
        if not text:
            return "<empty>"
        if len(content) > _MAX_ERROR_BODY_BYTES:
            text += "..."
        return text


class _ResponseStatusError(_ResponseError):
    """
    The peer answered with an error status. Both shim and runner use HTTP status codes as API
    error codes and put the message in the body, so the body is worth more than the status line
    reason, which Go generates from the status code alone.
    """

    @property
    def status_code(self) -> int:
        return self.response.status_code

    @property
    def message(self) -> str:
        return f"{self._request_line}: {self.status_code}: {self._body}"


class _ResponseBodyError(_ResponseError):
    """
    The peer answered with a body we cannot read: malformed JSON, or a payload that does not
    match the expected schema, e.g. because shim or runner is too old or too new.
    """

    def __init__(self, response: httpx2.Response, error: pydantic.ValidationError) -> None:
        super().__init__(response)
        self.error = error

    @property
    def message(self) -> str:
        errors = self.error.errors()
        detail = f"{len(errors)} validation error(s)"
        if errors:
            location = ".".join(str(item) for item in errors[0]["loc"]) or "<root>"
            detail = f"{detail}, first at {location}: {errors[0]['msg']}"
        return f"{self._request_line}: {detail}; body: {self._body}"


class RunnerError(DstackError):
    pass


class RunnerResponseError(RunnerError):
    pass


class RunnerResponseStatusError(_ResponseStatusError, RunnerResponseError):
    pass


class RunnerResponseBodyError(_ResponseBodyError, RunnerResponseError):
    pass


class RunnerJobSubmissionMismatchError(RunnerResponseStatusError):
    """
    The runner refused a request meant for another job submission than its own, or it has none.
    The backend may have restarted the container, starting the runner anew, or given the job's
    address to another container. Either way, the runner the job was submitted to is gone.
    """


class ShimError(DstackError):
    pass


class ShimAPIVersionError(ShimError):
    """Raised when a caller uses an API the peer does not support. Signals a server-side bug."""


class ShimVolumeError(ShimError):
    """The requested volume cannot be passed safely to this shim."""


class ShimResponseError(ShimError):
    pass


class ShimResponseStatusError(_ResponseStatusError, ShimResponseError):
    pass


class ShimResponseBodyError(_ResponseBodyError, ShimResponseError):
    pass


class RunnerClient:
    # `/api/upload_code` call is not required if there is no code
    _OPTIONAL_CODE_UPLOAD_MIN_VERSION = (0, 20, 17)

    _version_string: str
    _version_tuple: Optional["_Version"]
    _negotiated: bool = False

    def __init__(
        self,
        port: Optional[int] = None,
        hostname: str = "localhost",
        uds: Optional[PathLike] = None,
    ):
        self._client = _make_client(port, hostname, uds)

    @classmethod
    def from_address(cls, address: LocalAddress) -> Self:
        """
        Builds a client from a TCP port (`int`) or a Unix domain socket path (`Path`).
        """
        if isinstance(address, int):
            return cls(port=address)
        return cls(uds=address)

    def get_version_string(self) -> str:
        if not self._negotiated:
            self._negotiate()
        return self._version_string

    def get_version_tuple(self) -> Optional["_Version"]:
        if not self._negotiated:
            self._negotiate()
        return self._version_tuple

    def is_code_upload_optional(self) -> bool:
        version_tuple = self.get_version_tuple()
        return version_tuple is None or version_tuple >= self._OPTIONAL_CODE_UPLOAD_MIN_VERSION

    def healthcheck(self) -> Optional[HealthcheckResponse]:
        """
        Returns the healthcheck response, or `None` if the runner cannot be reached.

        Only connection errors mean "not up yet". An error status or a body we cannot read
        means something is listening that is not a working runner, which is not expected to
        resolve on its own, so `RunnerResponseError` propagates instead of being reported as
        unavailable.
        """
        try:
            healthcheck_response = self._healthcheck()
        except httpx2.HTTPError:
            return None
        if not self._negotiated:
            self._negotiate(healthcheck_response)
        return healthcheck_response

    def get_metrics(self, job_submission_id: uuid.UUID) -> Optional[MetricsResponse]:
        resp = self._client.get(
            "/api/metrics",
            params={"job_submission_id": str(job_submission_id)},
        )
        if resp.status_code == 404:
            return None
        self._raise_for_job_submission_status(resp)
        return self._response(MetricsResponse, resp)

    def submit_job(
        self,
        run: Run,
        job: Job,
        cluster_info: ClusterInfo,
        secrets: Dict[str, str],
        repo_credentials: Optional[RemoteRepoCreds],
        instance_env: Optional[Union[Env, Dict[str, str]]] = None,
    ):
        # XXX: This is a quick-and-dirty hack to deliver InstanceModel-specific
        # environment variables to the runner without runner API modification.
        # They are merged into a deep-copied job_spec so the shared spec object
        # held by the caller is not mutated.
        job_spec = job.job_spec
        server_access = bool(getattr(run.run_spec.configuration, "dstack", False))
        if instance_env is not None or server_access:
            merged_env: Dict[str, str] = {}
            if instance_env is not None:
                if isinstance(instance_env, Env):
                    merged_env.update(instance_env.as_dict())
                else:
                    merged_env.update(instance_env)
            merged_env.update(job_spec.env)
            if server_access:
                merged_env.setdefault(DSTACK_PROJECT_ENV, run.project_name)
            job_spec = job_spec.model_copy(deep=True)
            job_spec.env = merged_env
        quota = server_settings.SERVER_LOG_QUOTA_PER_JOB_HOUR
        body = SubmitBody(
            run=run,
            job_spec=job_spec,
            job_submission=job.job_submissions[-1],
            cluster_info=cluster_info,
            secrets=secrets,
            repo_credentials=repo_credentials,
            log_quota_hour=quota if quota > 0 else None,
            run_spec=run.run_spec,
        )
        resp = self._client.post(
            "/api/submit",
            content=body.json_for_runner(),
            headers={"Content-Type": "application/json"},
        )
        self._raise_for_status(resp)

    def upload_archive(self, id: uuid.UUID, file: Union[BinaryIO, bytes]):
        resp = self._client.post(
            "/api/upload_archive",
            files={"archive": (str(id), file)},
            timeout=UPLOAD_CODE_REQUEST_TIMEOUT,
        )
        self._raise_for_status(resp)

    def upload_code(self, file: Union[BinaryIO, bytes]):
        resp = self._client.post(
            "/api/upload_code", content=file, timeout=UPLOAD_CODE_REQUEST_TIMEOUT
        )
        self._raise_for_status(resp)

    def run_job(self) -> Optional[JobInfoResponse]:
        resp = self._client.post("/api/run")
        self._raise_for_status(resp)
        if not _is_json_response(resp):
            # Old runner or runner failed to get job info
            return None
        return self._response(JobInfoResponse, resp)

    def pull(self, job_submission_id: uuid.UUID, timestamp: int) -> PullResponse:
        resp = self._client.get(
            "/api/pull",
            params={"job_submission_id": str(job_submission_id), "timestamp": timestamp},
        )
        self._raise_for_job_submission_status(resp)
        return self._response(PullResponse, resp)

    def stop(self, job_submission_id: uuid.UUID):
        resp = self._client.post(
            "/api/stop",
            params={"job_submission_id": str(job_submission_id)},
        )
        self._raise_for_job_submission_status(resp)

    def _response(self, model_cls: type[_M], response: httpx2.Response) -> _M:
        try:
            return validate_json_extra_ignore(model_cls, response.content)
        except pydantic.ValidationError as e:
            raise RunnerResponseBodyError(response, e) from e

    def _raise_for_status(self, response: httpx2.Response) -> None:
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            raise RunnerResponseStatusError(response)

    def _raise_for_job_submission_status(self, response: httpx2.Response) -> None:
        """`_raise_for_status` for the endpoints that take `job_submission_id`."""
        if response.status_code == HTTPStatus.CONFLICT:
            raise RunnerJobSubmissionMismatchError(response)
        self._raise_for_status(response)

    def _healthcheck(self) -> HealthcheckResponse:
        resp = self._client.get("/api/healthcheck")
        self._raise_for_status(resp)
        return self._response(HealthcheckResponse, resp)

    def _negotiate(self, healthcheck_response: Optional[HealthcheckResponse] = None) -> None:
        if healthcheck_response is None:
            healthcheck_response = self._healthcheck()
        version_string = healthcheck_response.version
        version_tuple = _parse_version(version_string)
        self._version_string = version_string
        self._version_tuple = version_tuple
        self._negotiated = True


class ComponentList:
    _items: dict[ComponentName, ComponentInfo]

    def __init__(self) -> None:
        self._items = {}

    def __iter__(self) -> Generator[ComponentInfo, None, None]:
        for component_info in self._items.values():
            yield component_info

    @classmethod
    def from_response(cls, response: ComponentListResponse) -> Self:
        components = cls()
        for component_info in response.components:
            try:
                components.add(component_info)
            except ValueError as e:
                logger.warning("Error processing ComponentInfo: %s", e)
        return components

    @property
    def runner(self) -> Optional[ComponentInfo]:
        return self.get(ComponentName.RUNNER)

    @property
    def shim(self) -> Optional[ComponentInfo]:
        return self.get(ComponentName.SHIM)

    def get(self, name: ComponentName) -> Optional[ComponentInfo]:
        return self._items.get(name)

    def add(self, component_info: ComponentInfo) -> None:
        try:
            name = ComponentName(component_info.name)
        except ValueError as e:
            raise ValueError(f"Unknown component: {component_info.name}") from e
        if name in self._items:
            raise ValueError(f"Duplicate component: {component_info.name}")
        self._items[name] = component_info


class ShimClient:
    # API v2 (a.k.a. Future API) — `/api/tasks/[:id[/{terminate,remove}]]`
    # API v1 (a.k.a. Legacy API) — `/api/{submit,pull,stop}`
    _API_V2_MIN_SHIM_VERSION = (0, 18, 34)

    # `/api/instance/health`
    _INSTANCE_HEALTH_MIN_SHIM_VERSION = (0, 19, 22)

    # `/api/instance/info`
    _INSTANCE_INFO_MIN_SHIM_VERSION = (0, 20, 30)

    # `/api/components`
    _COMPONENTS_MIN_SHIM_VERSION = (0, 20, 0)

    # `/api/shutdown`
    _SHUTDOWN_MIN_SHIM_VERSION = (0, 20, 1)

    # Whether it is safe to restart the shim while at least one task is still running
    # (not terminated). Other task statuses are not restart-safe regardless of the shim version
    _RESTART_SAFE_RUNNING_STATUS_MIN_SHIM_VERSION = (0, 21, 3)

    _shim_version_string: str
    _shim_version_tuple: Optional["_Version"]
    _api_version: int
    _negotiated: bool = False

    def __init__(
        self,
        port: Optional[int] = None,
        hostname: str = "localhost",
        uds: Optional[PathLike] = None,
    ):
        self._client = _make_client(port, hostname, uds)

    @classmethod
    def from_address(cls, address: LocalAddress) -> Self:
        """
        Builds a client from a TCP port (`int`) or a Unix domain socket path (`Path`).
        """
        if isinstance(address, int):
            return cls(port=address)
        return cls(uds=address)

    # Methods shared by all API versions

    def get_version_string(self) -> str:
        if not self._negotiated:
            self._negotiate()
        return self._shim_version_string

    def get_version_tuple(self) -> Optional["_Version"]:
        if not self._negotiated:
            self._negotiate()
        return self._shim_version_tuple

    def is_api_v2_supported(self) -> bool:
        if not self._negotiated:
            self._negotiate()
        return self._api_version == 2

    def is_instance_health_supported(self) -> bool:
        return self._check_min_version(self._INSTANCE_HEALTH_MIN_SHIM_VERSION)

    def is_instance_info_supported(self) -> bool:
        return self._check_min_version(self._INSTANCE_INFO_MIN_SHIM_VERSION)

    def are_components_supported(self) -> bool:
        return self._check_min_version(self._COMPONENTS_MIN_SHIM_VERSION)

    def is_shutdown_supported(self) -> bool:
        return self._check_min_version(self._SHUTDOWN_MIN_SHIM_VERSION)

    @overload
    def healthcheck(self) -> Optional[HealthcheckResponse]: ...

    @overload
    def healthcheck(self, unmask_exceptions: Literal[True]) -> HealthcheckResponse: ...

    def healthcheck(self, unmask_exceptions: bool = False) -> Optional[HealthcheckResponse]:
        try:
            resp = self._request("GET", "/api/healthcheck", raise_for_status=True)
        except httpx2.HTTPError:
            if unmask_exceptions:
                raise
            return None
        if not self._negotiated:
            self._negotiate(resp)
        return self._response(HealthcheckResponse, resp)

    # API v2 methods

    def get_instance_health(self) -> Optional[InstanceHealthResponse]:
        if not self.is_instance_health_supported():
            logger.debug("instance health is not supported: %s", self._shim_version_string)
            return None
        resp = self._request("GET", "/api/instance/health")
        if resp.status_code == HTTPStatus.NOT_FOUND:
            logger.warning("instance health: %s", resp.text)
            return None
        self._raise_for_status(resp)
        return self._response(InstanceHealthResponse, resp)

    def get_instance_info(self) -> Optional[InstanceInfoResponse]:
        if not self.is_instance_info_supported():
            logger.debug("instance info is not supported: %s", self._shim_version_string)
            return None
        resp = self._request("GET", "/api/instance/info")
        if resp.status_code == HTTPStatus.NOT_FOUND:
            # Old dev build of shim
            logger.debug("instance info is not supported: %s", self._shim_version_string)
            return None
        self._raise_for_status(resp)
        return self._response(InstanceInfoResponse, resp)

    def admit_volume_mounts(self, paths: list[str]) -> uuid.UUID:
        """Record and verify the guest filesystems before the first job may write."""
        response = self._request(
            "POST", "/api/instance/volume-mounts", AdmitVolumeMountsRequest(paths=paths)
        )
        if response.status_code != HTTPStatus.OK:
            raise ShimResponseStatusError(response)
        return self._response(AdmitVolumeMountsResponse, response).boot_id

    def flush_volumes(self, boot_id: uuid.UUID, paths: list[str]) -> FlushVolumesResponse:
        """Start or check the terminal flush for these mounts on the admitted guest boot."""
        body = FlushVolumesRequest(boot_id=str(boot_id), paths=paths)
        response = self._request(
            "POST", "/api/instance/flush-volumes", body, raise_for_status=True
        )
        if response.status_code != HTTPStatus.OK:
            raise ShimResponseStatusError(response)
        return self._response(FlushVolumesResponse, response)

    def shutdown(self, *, force: bool) -> bool:
        if not self.is_shutdown_supported():
            logger.debug("shim shutdown is not supported: %s", self._shim_version_string)
            return False
        body = ShutdownRequest(force=force)
        resp = self._request("POST", "/api/shutdown", body)
        # TODO: Remove this check after 0.20.1 release, use _request(..., raise_for_status=True)
        if resp.status_code == HTTPStatus.NOT_FOUND and self._shim_version_tuple is None:
            # Old dev build of shim
            logger.debug("shim shutdown is not supported: %s", self._shim_version_string)
            return False
        self._raise_for_status(resp)
        return True

    def is_safe_to_restart(self) -> bool:
        if not self.is_api_v2_supported():
            # old shim, `/api/shutdown` is not supported anyway
            return False
        task_list = self.list_tasks()
        if (tasks := task_list.tasks) is None:
            # old shim, `/api/shutdown` is not supported anyway
            return False
        restart_safe_task_statuses = self._get_restart_safe_task_statuses()
        return all(t.status in restart_safe_task_statuses for t in tasks)

    def get_components(self) -> Optional[ComponentList]:
        if not self.are_components_supported():
            logger.debug("components are not supported: %s", self._shim_version_string)
            return None
        resp = self._request("GET", "/api/components", raise_for_status=True)
        return ComponentList.from_response(self._response(ComponentListResponse, resp))

    def install_runner(self, url: str) -> None:
        body = ComponentInstallRequest(
            name=ComponentName.RUNNER,
            url=url,
        )
        self._request("POST", "/api/components/install", body, raise_for_status=True)

    def install_shim(self, url: str) -> None:
        body = ComponentInstallRequest(
            name=ComponentName.SHIM,
            url=url,
        )
        self._request("POST", "/api/components/install", body, raise_for_status=True)

    def list_tasks(self) -> TaskListResponse:
        if not self.is_api_v2_supported():
            raise ShimAPIVersionError()
        resp = self._request("GET", "/api/tasks", raise_for_status=True)
        return self._response(TaskListResponse, resp)

    def get_task(self, task_id: "_TaskID") -> TaskInfoResponse:
        if not self.is_api_v2_supported():
            raise ShimAPIVersionError()
        resp = self._request("GET", f"/api/tasks/{task_id}", raise_for_status=True)
        return self._response(TaskInfoResponse, resp)

    def submit_task(
        self,
        task_id: "_TaskID",
        name: str,
        registry_username: str,
        registry_password: str,
        image_name: str,
        container_user: str,
        privileged: bool,
        gpu: Optional[int],
        cpu: Optional[float],
        memory: Optional[Memory],
        shm_size: Optional[Memory],
        network_mode: NetworkMode,
        volumes: list[Volume],
        volume_mounts: list[VolumeMountPoint],
        instance_mounts: list[InstanceMountPoint],
        gpu_devices: list[GPUDevice],
        host_ssh_user: str,
        host_ssh_keys: list[str],
        container_ssh_keys: list[str],
        instance_id: str,
        volume_mount_paths: Optional[dict[uuid.UUID, str]] = None,
    ) -> None:
        if not self.is_api_v2_supported():
            raise ShimAPIVersionError()
        if any(v.mount_on_instance for v in volumes) and not self._supports_volume_mount_path:
            raise ShimVolumeError(
                "The shim must be upgraded to use volumes mounted on the instance"
            )
        body = TaskSubmitRequest(
            id=str(task_id),
            name=name,
            registry_username=registry_username,
            registry_password=registry_password,
            image_name=image_name,
            container_user=container_user,
            privileged=privileged,
            gpu=gpu if gpu is not None else -1,  # None = -1 = "all available" (0 means "0 GPU")
            cpu=cpu if cpu is not None else 0,  # None = 0 = "all available"
            memory=_memory_to_bytes(memory),  # None = 0 = "all available"
            shm_size=_memory_to_bytes(shm_size),  # None = 0 = "use default value"
            network_mode=network_mode,
            volumes=[
                _volume_to_shim_volume_info(v, instance_id, volume_mount_paths) for v in volumes
            ],
            volume_mounts=volume_mounts,
            instance_mounts=instance_mounts,
            gpu_devices=gpu_devices,
            host_ssh_user=host_ssh_user,
            host_ssh_keys=host_ssh_keys,
            container_ssh_keys=container_ssh_keys,
        )
        self._request("POST", "/api/tasks", body, raise_for_status=True)

    def terminate_task(
        self,
        task_id: "_TaskID",
        reason: Optional[str] = None,
        message: Optional[str] = None,
        *,
        timeout: int = 10,
    ) -> None:
        if not self.is_api_v2_supported():
            raise ShimAPIVersionError()
        body = TaskTerminateRequest(
            termination_reason=reason or "",
            termination_message=message or "",
            timeout=timeout,
        )
        self._request("POST", f"/api/tasks/{task_id}/terminate", body, raise_for_status=True)

    def remove_task(self, task_id: "_TaskID") -> None:
        if not self.is_api_v2_supported():
            raise ShimAPIVersionError()
        self._request("POST", f"/api/tasks/{task_id}/remove", raise_for_status=True)

    # API v1 methods

    def submit(
        self,
        username: str,
        password: str,
        image_name: str,
        privileged: bool,
        container_name: str,
        container_user: str,
        shm_size: Optional[Memory],
        public_keys: List[str],
        ssh_user: str,
        ssh_key: str,
        mounts: List[VolumeMountPoint],
        volumes: List[Volume],
        instance_mounts: List[InstanceMountPoint],
        instance_id: str,
    ) -> bool:
        """
        Returns `True` if submitted and `False` if the shim already has a job (`409 Conflict`).
        Other error statuses raise an exception.
        """
        body = LegacySubmitBody(
            username=username,
            password=password,
            image_name=image_name,
            privileged=privileged,
            container_name=container_name,
            container_user=container_user,
            shm_size=int(shm_size * 1024**3) if shm_size else 0,
            public_keys=public_keys,
            ssh_user=ssh_user,
            ssh_key=ssh_key,
            mounts=mounts,
            volumes=[_volume_to_shim_volume_info(v, instance_id) for v in volumes],
            instance_mounts=instance_mounts,
        )
        resp = self._request("POST", "/api/submit", body)
        if resp.status_code == HTTPStatus.CONFLICT:
            return False
        self._raise_for_status(resp)
        return True

    def stop(self, force: bool = False) -> None:
        body = LegacyStopBody(force=force)
        self._request("POST", "/api/stop", body, raise_for_status=True)

    def pull(self) -> LegacyPullResponse:
        resp = self._request("GET", "/api/pull", raise_for_status=True)
        return self._response(LegacyPullResponse, resp)

    # Metrics

    def get_task_metrics(self, task_id: "_TaskID") -> Optional[str]:
        resp = self._request("GET", f"/metrics/tasks/{task_id}")
        if resp.status_code == HTTPStatus.NOT_FOUND:
            # Metrics exporter is not installed or old shim version
            return None
        if resp.status_code == HTTPStatus.BAD_GATEWAY:
            # Metrics exporter is not available or returned an error
            logger.info("failed to collect metrics for task %s: %s", task_id, resp.text)
            return None
        self._raise_for_status(resp)
        return resp.text

    # Private methods used for public methods implementations

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[CoreModel] = None,
        *,
        raise_for_status: bool = False,
    ) -> httpx2.Response:
        if body is not None:
            json = body.model_dump()
        else:
            json = None
        resp = self._client.request(method, path, json=json)
        if raise_for_status:
            self._raise_for_status(resp)
        return resp

    def _response(self, model_cls: type[_M], response: httpx2.Response) -> _M:
        try:
            return validate_json_extra_ignore(model_cls, response.content)
        except pydantic.ValidationError as e:
            raise ShimResponseBodyError(response, e) from e

    def _raise_for_status(self, response: httpx2.Response) -> None:
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            raise ShimResponseStatusError(response)

    def _negotiate(self, healthcheck_response: Optional[httpx2.Response] = None) -> None:
        if healthcheck_response is None:
            healthcheck_response = self._request("GET", "/api/healthcheck", raise_for_status=True)
        health = self._response(HealthcheckResponse, healthcheck_response)
        self._supports_volume_mount_path = health.supports_volume_mount_path
        version_string = health.version
        version_tuple = _parse_version(version_string)
        if version_tuple is None or version_tuple >= self._API_V2_MIN_SHIM_VERSION:
            api_version = 2
        else:
            api_version = 1
        self._shim_version_string = version_string
        self._shim_version_tuple = version_tuple
        self._api_version = api_version
        self._negotiated = True

    def _check_min_version(self, min_version: "_Version") -> bool:
        current_version = self.get_version_tuple()
        return current_version is None or current_version >= min_version

    def _get_restart_safe_task_statuses(self) -> list[TaskStatus]:
        statuses = [TaskStatus.TERMINATED]
        if self._check_min_version(self._RESTART_SAFE_RUNNING_STATUS_MIN_SHIM_VERSION):
            statuses.append(TaskStatus.RUNNING)
        return statuses


def _make_client(port: Optional[int], hostname: str, uds: Optional[PathLike]) -> HTTPClient:
    """
    Builds a client for HTTP over TCP (`port`) or over a Unix domain socket (`uds`).
    Exactly one of the two must be specified.
    """
    if (port is None) == (uds is None):
        raise ValueError("Either port or uds must be specified, not both")
    if uds is not None:
        return HTTPClient(
            base_url="http://localhost",
            timeout=REQUEST_TIMEOUT,
            follow_redirects=True,
            transport=make_uds_transport(str(uds)),
        )
    return HTTPClient(
        base_url=f"http://{hostname}:{port}",
        timeout=REQUEST_TIMEOUT,
        follow_redirects=True,
        verify=False,  # plain HTTP, no need to build an SSL context
    )


def healthcheck_response_to_instance_check(
    response: HealthcheckResponse,
    instance_health_response: Optional[InstanceHealthResponse] = None,
    gpu_driver: Optional[GpuDriverInfo] = None,
) -> InstanceCheck:
    if response.service == "dstack-shim":
        message: Optional[str] = None
        if (
            instance_health_response is not None
            and instance_health_response.dcgm is not None
            and instance_health_response.dcgm.incidents
        ):
            message = instance_health_response.dcgm.incidents[0].error_message
        return InstanceCheck(
            reachable=True,
            health_response=instance_health_response,
            message=message,
            gpu_driver=gpu_driver,
        )
    return InstanceCheck(
        reachable=False,
        message=f"unexpected service: {response.service} version: {response.version}",
        health_response=instance_health_response,
    )


def instance_info_response_to_gpu_driver(
    response: Optional[InstanceInfoResponse],
) -> Optional[GpuDriverInfo]:
    if response is None or not response.gpu_driver_version:
        return None
    return GpuDriverInfo.model_validate(
        {"vendor": response.gpu_vendor, "version": response.gpu_driver_version}
    )


def _volume_to_shim_volume_info(
    volume: Volume, instance_id: str, volume_mount_paths: Optional[dict[uuid.UUID, str]] = None
) -> ShimVolumeInfo:
    device_name = None
    attachment_data = volume.get_attachment_data_for_instance(instance_id)
    if attachment_data is not None:
        device_name = attachment_data.device_name
    mount_path = None
    if volume.mount_on_instance:
        mount_path = (volume_mount_paths or {}).get(volume.id)
        if not mount_path:
            raise ShimVolumeError(f"No host mount was provided for volume {volume.name}")
    return ShimVolumeInfo(
        backend=volume.configuration.backend.value,
        name=volume.name,
        volume_id=get_or_error(volume.volume_id),
        init_fs=not volume.external and mount_path is None,
        device_name=device_name,
        mount_path=mount_path,
    )


def _memory_to_bytes(memory: Optional[Memory]) -> int:
    if memory is None:
        return 0
    return int(memory * 1024**3)


def _is_json_response(response: httpx2.Response) -> bool:
    content_type = response.headers.get("content-type")
    if not content_type:
        return False
    return content_type.split(";", maxsplit=1)[0].strip() == "application/json"


_TaskID = Union[uuid.UUID, str]

_Version = tuple[int, int, int]


def _parse_version(version_string: str) -> Optional[_Version]:
    """
    Returns a (major, minor, micro) tuple for feature gating. The pre-release, dev, post-release,
    and local segments are ignored, that is, `0.20.1rc1` is treated as `0.20.1` -- assuming that
    a build carrying a version has the features released in that version.
    Returns `None`, which means "latest", if the version consists of only major part or not valid
    at all, e.g., staging builds have GitHub run number (e.g., 1234) instead of the version
    -- assuming that it's a "bleeding edge", not yet released version.
    """
    try:
        version = packaging.version.parse(version_string)
    except packaging.version.InvalidVersion:
        return None
    release = version.release
    if len(release) <= 1:
        return None
    if len(release) == 2:
        return (*release, 0)
    return release[:3]
