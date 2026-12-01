import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx2
import pytest
from gpuhunt import AcceleratorVendor

from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT, DSTACK_SHIM_HTTP_PORT
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import NetworkMode
from dstack._internal.core.models.configurations import TaskConfiguration
from dstack._internal.core.models.instances import GpuDriverInfo
from dstack._internal.core.models.resources import Memory
from dstack._internal.core.models.runs import ClusterInfo, Job, JobSpec, JobSubmission, Run
from dstack._internal.core.models.volumes import (
    InstanceMountPoint,
    VolumeAttachment,
    VolumeAttachmentData,
    VolumeInstance,
    VolumeMountPoint,
)
from dstack._internal.server.schemas.runner import (
    HealthcheckResponse,
    InstanceInfoResponse,
    JobResult,
    LegacyPullResponse,
    PortMapping,
    TaskInfoResponse,
    TaskStatus,
)
from dstack._internal.server.services.runner.client import (
    RunnerClient,
    RunnerJobSubmissionMismatchError,
    RunnerResponseBodyError,
    RunnerResponseStatusError,
    ShimClient,
    ShimResponseBodyError,
    ShimResponseStatusError,
    ShimVolumeError,
    _parse_version,
    healthcheck_response_to_instance_check,
    instance_info_response_to_gpu_driver,
)
from dstack._internal.server.testing.common import (
    get_run_spec,
    get_volume,
    get_volume_configuration,
    get_volume_provisioning_data,
)
from tests.http_mock import HTTPMock

RUNNER_URL = f"http://localhost:{DSTACK_RUNNER_HTTP_PORT}"
SHIM_URL = f"http://localhost:{DSTACK_SHIM_HTTP_PORT}"


class BaseShimClientTest:
    @pytest.fixture
    def client(self, request: pytest.FixtureRequest, http_mock: HTTPMock) -> ShimClient:
        shim_version_marker = request.node.get_closest_marker("shim_version")
        if shim_version_marker is not None:
            healthcheck_resp = {"service": "dstack-shim", "version": shim_version_marker.args[0]}
            http_mock.get(f"{SHIM_URL}/api/healthcheck", json=healthcheck_resp)
        return ShimClient(port=DSTACK_SHIM_HTTP_PORT, hostname="localhost")

    def assert_request(
        self,
        http_mock: HTTPMock,
        index: int,
        method: str,
        path: str,
        json: Optional[dict] = None,
    ):
        history = http_mock.request_history
        assert index < len(history), "index out of history bounds"
        req = history[index]
        assert req.method == method
        assert req.url.path == path
        if json is not None:
            assert req.json() == json


class TestRunnerClientSubmitJob(BaseShimClientTest):
    def test_adds_default_project_for_server_access(self, http_mock: HTTPMock):
        http_mock.post(f"{RUNNER_URL}/api/submit", json={})
        run_spec = get_run_spec(
            repo_id="repo", configuration=TaskConfiguration(commands=["true"], dstack=True)
        )
        run = Run.model_construct(id=uuid.uuid4(), project_name="main", run_spec=run_spec)
        job = Job.model_construct(
            job_spec=JobSpec.model_construct(env={"DSTACK_TOKEN": "token"}),
            job_submissions=[
                JobSubmission.model_construct(
                    id=uuid.uuid4(),
                    submitted_at=datetime.now(timezone.utc),
                )
            ],
        )
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        client.submit_job(
            run=run,
            job=job,
            cluster_info=ClusterInfo(job_ips=[], master_job_ip="", gpus_per_job=0),
            secrets={},
            repo_credentials=None,
        )

        assert http_mock.last_request is not None
        assert http_mock.last_request.json()["job_spec"]["env"] == {
            "DSTACK_PROJECT": "main",
            "DSTACK_TOKEN": "token",
        }
        assert job.job_spec.env == {"DSTACK_TOKEN": "token"}

    def test_preserves_explicit_project_for_server_access(self, http_mock: HTTPMock):
        http_mock.post(f"{RUNNER_URL}/api/submit", json={})
        run_spec = get_run_spec(
            repo_id="repo", configuration=TaskConfiguration(commands=["true"], dstack=True)
        )
        run = Run.model_construct(id=uuid.uuid4(), project_name="main", run_spec=run_spec)
        job = Job.model_construct(
            job_spec=JobSpec.model_construct(env={"DSTACK_PROJECT": "other"}),
            job_submissions=[
                JobSubmission.model_construct(
                    id=uuid.uuid4(),
                    submitted_at=datetime.now(timezone.utc),
                )
            ],
        )
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        client.submit_job(
            run=run,
            job=job,
            cluster_info=ClusterInfo(job_ips=[], master_job_ip="", gpus_per_job=0),
            secrets={},
            repo_credentials=None,
        )

        assert http_mock.last_request is not None
        assert http_mock.last_request.json()["job_spec"]["env"]["DSTACK_PROJECT"] == "other"


class TestRunnerClientUploadCode(BaseShimClientTest):
    def test_sends_code_as_body(self, http_mock: HTTPMock):
        http_mock.post(f"{RUNNER_URL}/api/upload_code")
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        client.upload_code(b"code")

        assert http_mock.last_request.content == b"code"
        assert http_mock.last_request.timeout["read"] == 60


class TestRunnerClientUnixSocket:
    def test_requests_localhost(self, http_mock: HTTPMock, tmp_path: Path):
        http_mock.get(
            "http://localhost/api/healthcheck",
            json={"service": "dstack-runner", "version": "0.20.0"},
        )
        client = RunnerClient.from_address(tmp_path / "runner.sock")

        assert client.healthcheck() == HealthcheckResponse(
            service="dstack-runner", version="0.20.0"
        )


class TestRunnerClientResponseErrors(BaseShimClientTest):
    def test_status_error_reports_endpoint_status_and_body(self, http_mock: HTTPMock):
        http_mock.post(
            f"{RUNNER_URL}/api/run",
            status_code=502,
            extensions={"reason_phrase": b"Bad Gateway"},
            text="upstream is down",
        )
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        with pytest.raises(RunnerResponseStatusError) as excinfo:
            client.run_job()

        exc = excinfo.value
        assert exc.status_code == 502
        assert exc.response.status_code == 502
        # The status line reason is dropped: Go derives it from the status code alone,
        # while the body carries the message the handler actually wrote.
        assert str(exc) == "POST /api/run: 502: upstream is down"
        assert repr(exc) == "RunnerResponseStatusError(502)"
        # API errors must not be confused with connection errors
        assert not isinstance(exc, httpx2.HTTPError)

    def test_status_error_without_body(self, http_mock: HTTPMock):
        http_mock.post(f"{RUNNER_URL}/api/run", status_code=500, text="")
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        with pytest.raises(RunnerResponseStatusError) as excinfo:
            client.run_job()

        assert str(excinfo.value) == "POST /api/run: 500: <empty>"

    def test_status_error_truncates_long_body(self, http_mock: HTTPMock):
        http_mock.post(f"{RUNNER_URL}/api/run", status_code=500, text="x" * 4096)
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        with pytest.raises(RunnerResponseStatusError) as excinfo:
            client.run_job()

        message = str(excinfo.value)
        assert message.endswith("x" * 512 + "...")
        assert len(message) < 600

    def test_body_error_on_malformed_json(self, http_mock: HTTPMock):
        http_mock.get(f"{RUNNER_URL}/api/healthcheck", text="<html>not json")
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        with pytest.raises(RunnerResponseBodyError) as excinfo:
            client.healthcheck()

        exc = excinfo.value
        assert str(exc).startswith("GET /api/healthcheck: 1 validation error(s)")
        assert str(exc).endswith("body: <html>not json")
        # Parsing the body with pydantic rather than `Response.json()` keeps this out of the
        # `httpx2.HTTPError` hierarchy, where the tunnel would read it as transport.
        assert not isinstance(exc, httpx2.HTTPError)

    def test_body_error_on_schema_mismatch(self, http_mock: HTTPMock):
        http_mock.get(f"{RUNNER_URL}/api/healthcheck", json={"service": "dstack-runner"})
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        with pytest.raises(RunnerResponseBodyError) as excinfo:
            client.healthcheck()

        exc = excinfo.value
        assert "first at version: Field required" in str(exc)
        assert exc.error.error_count() == 1

    def test_healthcheck_returns_none_on_connection_error(self, http_mock: HTTPMock):
        http_mock.get(f"{RUNNER_URL}/api/healthcheck", exc=httpx2.ConnectError("refused"))
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        assert client.healthcheck() is None

    def test_healthcheck_raises_on_error_status(self, http_mock: HTTPMock):
        http_mock.get(f"{RUNNER_URL}/api/healthcheck", status_code=500)
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)

        with pytest.raises(RunnerResponseStatusError):
            client.healthcheck()


class TestRunnerClientJobSubmissionScoped(BaseShimClientTest):
    @pytest.mark.parametrize(
        ("method", "path", "call"),
        [
            pytest.param("GET", "/api/pull", lambda c, id_: c.pull(id_, 0), id="pull"),
            pytest.param("GET", "/api/metrics", lambda c, id_: c.get_metrics(id_), id="metrics"),
            pytest.param("POST", "/api/stop", lambda c, id_: c.stop(id_), id="stop"),
        ],
    )
    def test_raises_mismatch_error_on_conflict(
        self,
        http_mock: HTTPMock,
        method: str,
        path: str,
        call: Callable[[RunnerClient, uuid.UUID], object],
    ):
        http_mock.register(method, RUNNER_URL + path, status_code=409, text="no job submitted")
        client = RunnerClient(port=DSTACK_RUNNER_HTTP_PORT)
        job_submission_id = uuid.uuid4()

        with pytest.raises(RunnerJobSubmissionMismatchError) as excinfo:
            call(client, job_submission_id)

        assert http_mock.last_request is not None
        assert http_mock.last_request.qs["job_submission_id"] == [str(job_submission_id)]
        assert str(excinfo.value).endswith(": 409: no job submitted")


class TestShimClientNegotiate(BaseShimClientTest):
    @pytest.mark.parametrize(
        ["expected_shim_version", "expected_api_version"],
        [
            # final versions with optional build metadata ("local segment" according to PEP 440);
            # boundary-value cases
            pytest.param((0, 18, 33), 1, marks=pytest.mark.shim_version("0.18.33")),
            pytest.param((0, 18, 33), 1, marks=pytest.mark.shim_version("0.18.33+build.1")),
            pytest.param((0, 18, 34), 2, marks=pytest.mark.shim_version("0.18.34")),
            pytest.param((0, 18, 34), 2, marks=pytest.mark.shim_version("0.18.34+build.1")),
            # looks like major-only version, but not a version at all (stgn build),
            # assuming the latest version
            pytest.param(None, 2, marks=pytest.mark.shim_version("1494")),
            # invalid versions, assuming local builds with the latest version
            pytest.param(None, 2, marks=pytest.mark.shim_version("latest")),
            pytest.param(None, 2, marks=pytest.mark.shim_version("0.17.0-next")),
            # pre-release versions are treated as the final version they lead to
            pytest.param((0, 17, 0), 1, marks=pytest.mark.shim_version("0.17.0rc1")),
            pytest.param((0, 18, 34), 2, marks=pytest.mark.shim_version("0.18.34rc1")),
        ],
    )
    def test(
        self,
        client: ShimClient,
        http_mock: HTTPMock,
        expected_shim_version: Optional[tuple[int, int, int]],
        expected_api_version: int,
    ):
        assert not hasattr(client, "_shim_version")
        assert not hasattr(client, "_api_version")

        client._negotiate()

        assert client._shim_version_tuple == expected_shim_version
        assert client._api_version == expected_api_version
        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")


class TestShimClientResponseErrors(BaseShimClientTest):
    def test_flush_requires_completed_http_response(self, client: ShimClient, http_mock: HTTPMock):
        # A 202 acknowledges receipt. Its body must never authorize instance deletion.
        http_mock.post(
            f"{SHIM_URL}/api/instance/flush-volumes", status_code=202, json={"status": "done"}
        )
        with pytest.raises(ShimResponseStatusError):
            client.flush_volumes(uuid.uuid4(), ["/persistent/checkpoints"])

    def test_status_error(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.get(
            f"{SHIM_URL}/test/path",
            status_code=502,
            extensions={"reason_phrase": b"Bad Gateway"},
            text="Task not found",
        )
        response = client._request("GET", "/test/path")

        with pytest.raises(ShimResponseStatusError) as excinfo:
            client._raise_for_status(response)

        exc = excinfo.value
        assert exc.status_code == 502
        assert str(exc) == "GET /test/path: 502: Task not found"
        assert repr(exc) == "ShimResponseStatusError(502)"

    def test_body_error(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.get(f"{SHIM_URL}/test/path", json={"service": "dstack-shim"})
        response = client._request("GET", "/test/path")

        with pytest.raises(ShimResponseBodyError) as excinfo:
            client._response(HealthcheckResponse, response)

        assert "first at version: Field required" in str(excinfo.value)


@pytest.mark.shim_version("0.18.30")
class TestShimClientV1(BaseShimClientTest):
    def test_healthcheck(self, client: ShimClient, http_mock: HTTPMock):
        resp = client.healthcheck()

        assert resp == HealthcheckResponse(service="dstack-shim", version="0.18.30")
        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        # healthcheck() method also performs negotiation to save API calls
        assert client._shim_version_tuple == (0, 18, 30)
        assert client._api_version == 1

    def test_submit(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.post(f"{SHIM_URL}/api/submit", json={"state": "pulling"})
        volume = get_volume(
            name="vol",
            volume_id="vol-id",
            configuration=get_volume_configuration(backend=BackendType.GCP),
            external=False,
            attachments=[
                VolumeAttachment(
                    instance=VolumeInstance(name="instance", instance_num=0, instance_id="i-1"),
                    attachment_data=VolumeAttachmentData(device_name="/dev/sdv"),
                )
            ],
        )

        submitted = client.submit(
            username="",
            password="",
            image_name="debian",
            privileged=False,
            container_name="test-0-0",
            container_user="root",
            shm_size=None,
            public_keys=["project_key", "user_key"],
            ssh_user="dstack",
            ssh_key="host_key",
            mounts=[VolumeMountPoint(name="vol", path="/vol")],
            volumes=[volume],
            instance_mounts=[InstanceMountPoint(instance_path="/mnt/nfs/home", path="/home")],
            instance_id="i-1",
        )

        assert submitted is True
        assert http_mock.call_count == 1
        expected_request = {
            "username": "",
            "password": "",
            "image_name": "debian",
            "privileged": False,
            "container_name": "test-0-0",
            "container_user": "root",
            "shm_size": 0,
            "public_keys": ["project_key", "user_key"],
            "ssh_user": "dstack",
            "ssh_key": "host_key",
            "mounts": [{"name": "vol", "path": "/vol"}],
            "volumes": [
                {
                    "backend": "gcp",
                    "name": "vol",
                    "volume_id": "vol-id",
                    "init_fs": True,
                    "device_name": "/dev/sdv",
                }
            ],
            "instance_mounts": [
                {"instance_path": "/mnt/nfs/home", "path": "/home", "optional": False}
            ],
        }
        self.assert_request(http_mock, 0, "POST", "/api/submit", expected_request)

    def test_submit_conflict(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.post(f"{SHIM_URL}/api/submit", status_code=409)

        submitted = client.submit(
            username="",
            password="",
            image_name="debian",
            privileged=False,
            container_name="test-0-0",
            container_user="root",
            shm_size=None,
            public_keys=["project_key", "user_key"],
            ssh_user="dstack",
            ssh_key="host_key",
            mounts=[],
            volumes=[],
            instance_mounts=[],
            instance_id="",
        )

        assert submitted is False
        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "POST", "/api/submit")

    def test_stop(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.post(f"{SHIM_URL}/api/stop", json={"state": "pending"})

        client.stop()

        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "POST", "/api/stop", {"force": False})

    def test_stop_force(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.post(f"{SHIM_URL}/api/stop", json={"state": "pending"})

        client.stop(force=True)

        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "POST", "/api/stop", {"force": True})

    def test_pull(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.get(
            f"{SHIM_URL}/api/pull",
            json={
                "state": "pending",
                "result": {"reason": "CONTAINER_EXITED_WITH_ERROR", "reason_message": "killed"},
            },
        )

        resp = client.pull()

        assert resp == LegacyPullResponse(
            state="pending",
            result=JobResult(reason="CONTAINER_EXITED_WITH_ERROR", reason_message="killed"),
        )
        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "GET", "/api/pull")


@pytest.mark.shim_version("0.18.40")
class TestShimClientV2(BaseShimClientTest):
    def test_healthcheck(self, client: ShimClient, http_mock: HTTPMock):
        resp = client.healthcheck()

        assert resp == HealthcheckResponse(service="dstack-shim", version="0.18.40")
        assert http_mock.call_count == 1
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        # healthcheck() method also performs negotiation to save API calls
        assert client._shim_version_tuple == (0, 18, 40)
        assert client._api_version == 2

    def test_is_safe_to_restart_false_old_shim(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.get(
            f"{SHIM_URL}/api/tasks",
            json={
                # pre-0.19.26 shim returns ids instead of tasks
                "tasks": None,
                "ids": [],
            },
        )

        res = client.is_safe_to_restart()

        assert res is False
        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        self.assert_request(http_mock, 1, "GET", "/api/tasks")

    @pytest.mark.parametrize(
        "task_status",
        [
            TaskStatus.PENDING,
            TaskStatus.PREPARING,
            TaskStatus.PULLING,
            TaskStatus.CREATING,
            TaskStatus.RUNNING,
        ],
    )
    def test_is_safe_to_restart_false_status_not_safe(
        self, client: ShimClient, http_mock: HTTPMock, task_status: TaskStatus
    ):
        http_mock.get(
            f"{SHIM_URL}/api/tasks",
            json={
                "tasks": [
                    {
                        "id": str(uuid.uuid4()),
                        "status": "terminated",
                    },
                    {
                        "id": str(uuid.uuid4()),
                        "status": task_status.value,
                    },
                ],
                "ids": None,
            },
        )

        res = client.is_safe_to_restart()

        assert res is False
        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        self.assert_request(http_mock, 1, "GET", "/api/tasks")

    def test_is_safe_to_restart_true(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.get(
            f"{SHIM_URL}/api/tasks",
            json={
                "tasks": [
                    {
                        "id": str(uuid.uuid4()),
                        "status": "terminated",
                    },
                    {
                        "id": str(uuid.uuid4()),
                        # TODO: replace with "running" once it's safe
                        "status": "terminated",
                    },
                ],
                "ids": None,
            },
        )

        res = client.is_safe_to_restart()

        assert res is True
        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        self.assert_request(http_mock, 1, "GET", "/api/tasks")

    def test_get_task(self, client: ShimClient, http_mock: HTTPMock):
        task_id = "d35b6e24-b556-4d6e-81e3-5982d2c34449"
        url = f"/api/tasks/{task_id}"
        http_mock.get(
            SHIM_URL + url,
            json={
                "id": task_id,
                "status": "terminated",
                "termination_reason": "CONTAINER_EXITED_WITH_ERROR",
                "termination_message": "killed",
                "ports": [
                    {"host": 34770, "container": 10022},
                    {"host": 34771, "container": 10999},
                ],
                "container_name": "horrible-mule-1-0-0-44f7cb95",  # ignored
            },
        )

        resp = client.get_task(uuid.UUID(task_id))

        assert resp == TaskInfoResponse(
            id=task_id,
            status=TaskStatus.TERMINATED,
            termination_reason="CONTAINER_EXITED_WITH_ERROR",
            termination_message="killed",
            ports=[
                PortMapping(host=34770, container=10022),
                PortMapping(host=34771, container=10999),
            ],
        )
        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        self.assert_request(http_mock, 1, "GET", url)

    def test_submit_task(self, client: ShimClient, http_mock: HTTPMock):
        http_mock.post(f"{SHIM_URL}/api/tasks", status_code=200)
        volume = get_volume(
            name="vol",
            volume_id="vol-id",
            configuration=get_volume_configuration(backend=BackendType.GCP),
            external=False,
            attachments=[
                VolumeAttachment(
                    instance=VolumeInstance(name="instance", instance_num=0, instance_id="i-1"),
                    attachment_data=VolumeAttachmentData(device_name="/dev/sdv"),
                )
            ],
        )

        def submit(paths=None):
            client.submit_task(
                task_id=uuid.UUID("c514f4ee-dfe7-472c-99a3-047178aafb5b"),
                name="test-0-0",
                registry_username="user",
                registry_password="pass",
                image_name="debian",
                container_user="root",
                privileged=True,
                gpu=1,
                cpu=4.0,
                memory=Memory.parse("16GB"),
                shm_size=Memory.parse("1GB"),
                network_mode=NetworkMode.BRIDGE,
                volumes=[volume],
                volume_mounts=[VolumeMountPoint(name="vol", path="/vol")],
                instance_mounts=[InstanceMountPoint(instance_path="/mnt/nfs/home", path="/home")],
                gpu_devices=[],
                host_ssh_user="dstack",
                host_ssh_keys=["host_key"],
                container_ssh_keys=["project_key", "user_key"],
                instance_id="i-1",
                volume_mount_paths=paths,
            )

        submit()

        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        expected_request = {
            "id": "c514f4ee-dfe7-472c-99a3-047178aafb5b",
            "name": "test-0-0",
            "registry_username": "user",
            "registry_password": "pass",
            "image_name": "debian",
            "container_user": "root",
            "privileged": True,
            "gpu": 1,
            "cpu": 4.0,
            "memory": 17179869184,
            "shm_size": 1073741824,
            "network_mode": "bridge",
            "volumes": [
                {
                    "backend": "gcp",
                    "name": "vol",
                    "volume_id": "vol-id",
                    "init_fs": True,
                    "device_name": "/dev/sdv",
                }
            ],
            "volume_mounts": [{"name": "vol", "path": "/vol"}],
            "instance_mounts": [
                {"instance_path": "/mnt/nfs/home", "path": "/home", "optional": False}
            ],
            "gpu_devices": [],
            "host_ssh_user": "dstack",
            "host_ssh_keys": ["host_key"],
            "container_ssh_keys": ["project_key", "user_key"],
        }
        self.assert_request(http_mock, 1, "POST", "/api/tasks", expected_request)

        volume.provisioning_data = get_volume_provisioning_data(backend=BackendType.GCP)
        volume.provisioning_data.mount_on_instance = True
        with pytest.raises(ShimVolumeError, match="upgraded"):
            submit({volume.id: "/srv/checkpoints"})
        assert (
            http_mock.call_count == 2
        )  # An older shim must never fall back to its block device path.

    def test_terminate_task(self, client: ShimClient, http_mock: HTTPMock):
        task_id = "c514f4ee-dfe7-472c-99a3-047178aafb5b"
        url = f"/api/tasks/{task_id}/terminate"
        http_mock.post(SHIM_URL + url, status_code=200)

        client.terminate_task(uuid.UUID(task_id), "TEST_REASON", "test message", timeout=5)

        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        expected_request = {
            "termination_reason": "TEST_REASON",
            "termination_message": "test message",
            "timeout": 5,
        }
        self.assert_request(http_mock, 1, "POST", url, expected_request)

    def test_terminate_task_default_params(self, client: ShimClient, http_mock: HTTPMock):
        task_id = uuid.UUID("c514f4ee-dfe7-472c-99a3-047178aafb5b")
        url = f"/api/tasks/{task_id}/terminate"
        http_mock.post(SHIM_URL + url, status_code=200)

        client.terminate_task(task_id)

        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        expected_request = {
            "termination_reason": "",
            "termination_message": "",
            "timeout": 10,
        }
        self.assert_request(http_mock, 1, "POST", url, expected_request)

    def test_remove_task(self, client: ShimClient, http_mock: HTTPMock):
        task_id = "c514f4ee-dfe7-472c-99a3-047178aafb5b"
        url = f"/api/tasks/{task_id}/remove"
        http_mock.post(SHIM_URL + url, status_code=200)

        client.remove_task(uuid.UUID(task_id))

        assert http_mock.call_count == 2
        self.assert_request(http_mock, 0, "GET", "/api/healthcheck")
        self.assert_request(http_mock, 1, "POST", url)


class TestParseVersion:
    @pytest.mark.parametrize(
        ["value", "expected"],
        [
            ["1.12", (1, 12, 0)],
            ["1.12.3", (1, 12, 3)],
            ["1.12.3.1", (1, 12, 3)],
            ["1.12.3+build.1", (1, 12, 3)],  # local builds are OK
        ],
    )
    def test_valid_final(self, value: str, expected: tuple[int, int, int]):
        assert _parse_version(value) == expected

    @pytest.mark.parametrize(
        ["value", "expected"],
        [
            ["1.12alpha1", (1, 12, 0)],
            ["1.12.3rc1", (1, 12, 3)],
            ["1.12.3.dev0", (1, 12, 3)],
            ["1.12.3.post1", (1, 12, 3)],
        ],
    )
    def test_valid_pre_dev_post(self, value: str, expected: tuple[int, int, int]):
        assert _parse_version(value) == expected

    @pytest.mark.parametrize("value", ["1", "1234"])
    def test_valid_major_only(self, value: str):
        assert _parse_version(value) is None

    @pytest.mark.parametrize("value", ["", "foo", "1.12.3-next.20241231"])
    def test_invalid(self, value: str):
        assert _parse_version(value) is None


class TestHealthcheckResponseToInstanceCheck:
    def test_reachable(self):
        response = HealthcheckResponse(service="dstack-shim", version="0.19.0")
        check = healthcheck_response_to_instance_check(response)
        assert check.reachable
        assert check.gpu_driver is None

    def test_unexpected_service(self):
        response = HealthcheckResponse(service="not-dstack-shim", version="0.19.0")
        check = healthcheck_response_to_instance_check(response)
        assert not check.reachable
        assert check.gpu_driver is None


class TestInstanceInfoResponseToGpuDriver:
    def test_none_response(self):
        assert instance_info_response_to_gpu_driver(None) is None

    def test_no_gpus(self):
        assert instance_info_response_to_gpu_driver(InstanceInfoResponse()) is None

    def test_vendor_without_version(self):
        response = InstanceInfoResponse(gpu_vendor="nvidia")
        assert instance_info_response_to_gpu_driver(response) is None

    def test_gpu_driver(self):
        response = InstanceInfoResponse(gpu_vendor="nvidia", gpu_driver_version="570.86.15")
        assert instance_info_response_to_gpu_driver(response) == GpuDriverInfo(
            vendor=AcceleratorVendor.NVIDIA, version="570.86.15"
        )


class TestShimClientGetInstanceInfo(BaseShimClientTest):
    @pytest.mark.shim_version("0.21.0")
    def test_returns_instance_info(self, http_mock: HTTPMock, client: ShimClient):
        http_mock.get(
            f"{SHIM_URL}/api/instance/info",
            json={"gpu_vendor": "nvidia", "gpu_driver_version": "570.86.15"},
        )
        resp = client.get_instance_info()
        assert resp is not None
        assert resp.gpu_vendor == "nvidia"
        assert resp.gpu_driver_version == "570.86.15"
        self.assert_request(http_mock, 1, "GET", "/api/instance/info")

    @pytest.mark.shim_version("0.20.29")
    def test_returns_none_if_not_supported(self, http_mock: HTTPMock, client: ShimClient):
        assert client.get_instance_info() is None
        assert len(http_mock.request_history) == 1  # healthcheck only

    @pytest.mark.shim_version("latest")
    def test_returns_none_if_not_found(self, http_mock: HTTPMock, client: ShimClient):
        http_mock.get(f"{SHIM_URL}/api/instance/info", status_code=404, text="Not Found")
        assert client.get_instance_info() is None
        # An unknown shim version is assumed to support the endpoint, so it is requested
        self.assert_request(http_mock, 1, "GET", "/api/instance/info")
