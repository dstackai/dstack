from collections.abc import Mapping
from pathlib import Path
from typing import Optional
from unittest.mock import Mock, patch

import httpx2
import pydantic
import pytest

from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT, DSTACK_SHIM_HTTP_PORT
from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobSpec, Requirements
from dstack._internal.server.models import JobModel
from dstack._internal.server.schemas.runner import HealthcheckResponse
from dstack._internal.server.services.runner.client import (
    LocalAddress,
    ShimResponseBodyError,
    ShimResponseError,
    ShimResponseStatusError,
)
from dstack._internal.server.services.runner.ssh import runner_ssh_tunnel
from dstack._internal.server.services.ssh_connections.errors import PeerConnectionError
from dstack._internal.server.services.ssh_connections.pool import SSHConnectionPool
from dstack._internal.server.services.ssh_connections.spec import SSHConnectionSpec
from dstack._internal.server.testing.common import get_job_provisioning_data


def make_job(service_port: Optional[int]) -> JobModel:
    job_spec = JobSpec(
        job_num=0,
        job_name="test-run-0-0",
        commands=["sleep infinity"],
        env={},
        image_name="ubuntu",
        requirements=Requirements(resources=ResourcesSpec()),
        service_port=service_port,
    )
    return JobModel(job_spec_data=job_spec.model_dump_json())


def _shim_response(status_code: int, content: bytes) -> httpx2.Response:
    return httpx2.Response(
        status_code,
        content=content,
        request=httpx2.Request("GET", "http://localhost/api/tasks/id"),
    )


def _make_error(error_cls: type[ShimResponseError]) -> ShimResponseError:
    """Builds either leaf of the `ShimResponseError` family without going through a client."""
    if error_cls is ShimResponseStatusError:
        return ShimResponseStatusError(_shim_response(404, b"Task not found"))
    try:
        HealthcheckResponse.model_validate({})
    except pydantic.ValidationError as error:
        return ShimResponseBodyError(_shim_response(200, b"{}"), error)
    raise AssertionError("expected a validation error")


class BaseRunnerSSHTunnelTest:
    @pytest.fixture(autouse=True)
    def conns(self, tmp_path: Path):
        """The connections the pool opens, in order. Each is a mock with a live master."""
        conns: list[Mock] = []

        def make_conn(
            spec: SSHConnectionSpec, conn_dir: Optional[Path] = None, via: Optional[Mock] = None
        ) -> Mock:
            conn = Mock()
            conn.spec = spec
            conn.key = spec.key
            conn.is_alive.return_value = True
            conn.forwarded_path.side_effect = lambda f: Path(f"/tmp/{f.host}-{f.port}.sock")
            conns.append(conn)
            return conn

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.pool.SSHMasterConnection",
                side_effect=make_conn,
            ),
            patch(
                "dstack._internal.server.services.runner.ssh.get_ssh_connection_pool",
                return_value=SSHConnectionPool(base_dir=tmp_path),
            ),
        ):
            yield conns

    def call(self, func, dockerized: bool = False, jpd=None, job: Optional[JobModel] = None):
        decorated = runner_ssh_tunnel(func)
        if jpd is None:
            jpd = get_job_provisioning_data(dockerized=dockerized)
        return decorated(("private_key", None), jpd, None, job)

    def test_missing_connection_details_raise(self, conns):
        jpd = get_job_provisioning_data().model_copy(update={"hostname": None})

        with pytest.raises(PeerConnectionError, match="hostname or SSH port is not known"):
            self.call(lambda addresses: "result", jpd=jpd)
        assert conns == []

    def test_passes_forwarded_addresses(self, conns):
        addresses = self.call(lambda addresses: dict(addresses), dockerized=True)

        assert addresses == {
            DSTACK_RUNNER_HTTP_PORT: Path(f"/tmp/localhost-{DSTACK_RUNNER_HTTP_PORT}.sock"),
            DSTACK_SHIM_HTTP_PORT: Path(f"/tmp/localhost-{DSTACK_SHIM_HTTP_PORT}.sock"),
        }


class TestEphemeralConnection(BaseRunnerSSHTunnelTest):
    """`dockerized=False` opens a fresh connection per call."""

    def test_returns_result(self, conns):
        assert self.call(lambda addresses: "result") == "result"
        assert self.call(lambda addresses: "result") == "result"
        assert len(conns) == 2
        assert all(conn.close.call_count == 1 for conn in conns)

    def test_ssh_error_on_open_raises(self, conns):
        with patch(
            "dstack._internal.server.services.ssh_connections.pool.SSHMasterConnection"
        ) as conn_cls:
            conn_cls.return_value.open.side_effect = SSHError("no route")

            with pytest.raises(
                PeerConnectionError, match="failed to open an SSH connection"
            ) as exc:
                self.call(lambda addresses: "result")
        assert isinstance(exc.value.__cause__, SSHError)

    @pytest.mark.parametrize(
        "exc",
        [
            httpx2.ConnectError("refused"),
            httpx2.ReadTimeout("too slow"),
            httpx2.RemoteProtocolError("truncated"),
        ],
    )
    def test_connection_errors_raise(self, conns, exc):
        def func(addresses: Mapping[int, LocalAddress]):
            raise exc

        with pytest.raises(PeerConnectionError, match="did not get through") as raised:
            self.call(func)
        assert raised.value.__cause__ is exc
        # not retried, and the connection is still released
        assert len(conns) == 1
        assert conns[0].close.call_count == 1

    @pytest.mark.parametrize("error_cls", [ShimResponseStatusError, ShimResponseBodyError])
    def test_api_errors_propagate(self, conns, error_cls):
        def func(addresses: Mapping[int, LocalAddress]):
            raise _make_error(error_cls)

        with pytest.raises(ShimResponseError):
            self.call(func)
        # the connection is still released
        assert conns[0].close.call_count == 1


class TestPooledConnection(BaseRunnerSSHTunnelTest):
    """`dockerized=True` reuses pooled connections."""

    def test_reuses_connection(self, conns):
        assert self.call(lambda addresses: "result", dockerized=True) == "result"
        assert self.call(lambda addresses: "result", dockerized=True) == "result"
        assert len(conns) == 1
        assert conns[0].close.call_count == 0

    def test_reopens_dead_connection(self, conns):
        self.call(lambda addresses: "result", dockerized=True)
        conns[0].is_alive.return_value = False

        self.call(lambda addresses: "result", dockerized=True)
        assert len(conns) == 2
        assert conns[0].close.call_count == 1

    @pytest.mark.parametrize(
        "error",
        [
            httpx2.ConnectError("refused"),
            httpx2.ConnectTimeout("connect timed out"),
            httpx2.ReadError("connection reset"),
            httpx2.RemoteProtocolError("server disconnected"),
        ],
    )
    def test_connection_error_drops_and_retries_once(self, conns, error):
        def func(addresses: Mapping[int, LocalAddress]):
            raise error

        with pytest.raises(PeerConnectionError, match="did not get through") as raised:
            self.call(func, dockerized=True)
        assert raised.value.__cause__ is error
        assert len(conns) == 2
        assert all(conn.close.call_count == 1 for conn in conns)

    def test_other_connection_errors_do_not_retry(self, conns):
        def func(addresses: Mapping[int, LocalAddress]):
            raise httpx2.ReadTimeout("too slow")

        with pytest.raises(PeerConnectionError, match="did not get through"):
            self.call(func, dockerized=True)
        assert len(conns) == 1
        assert conns[0].close.call_count == 0

    def test_unopenable_connection_raises(self, conns):
        with patch(
            "dstack._internal.server.services.ssh_connections.pool.SSHMasterConnection"
        ) as conn_cls:
            conn_cls.return_value.open.side_effect = SSHError("no route")

            with pytest.raises(PeerConnectionError, match="failed to open an SSH connection"):
                self.call(lambda addresses: "result", dockerized=True)

    @pytest.mark.parametrize("error_cls", [ShimResponseStatusError, ShimResponseBodyError])
    def test_api_errors_propagate(self, conns, error_cls):
        def func(addresses: Mapping[int, LocalAddress]):
            raise _make_error(error_cls)

        with pytest.raises(ShimResponseError):
            self.call(func, dockerized=True)
        assert len(conns) == 1
        assert conns[0].close.call_count == 0


class TestContainerBackendReuse(BaseRunnerSSHTunnelTest):
    """`dockerized=False` reuses connections only for services."""

    def test_service_job_reuses_connection(self, conns):
        job = make_job(service_port=8000)
        self.call(lambda addresses: "result", job=job)
        self.call(lambda addresses: "result", job=job)

        assert len(conns) == 1
        assert conns[0].close.call_count == 0

    @pytest.mark.parametrize(
        "job",
        [
            pytest.param(make_job(service_port=None), id="non-service"),
            pytest.param(None, id="no-job"),
        ],
    )
    def test_other_calls_open_connection_per_call(self, conns, job):
        self.call(lambda addresses: "result", job=job)
        self.call(lambda addresses: "result", job=job)

        assert len(conns) == 2
        assert all(conn.close.call_count == 1 for conn in conns)
