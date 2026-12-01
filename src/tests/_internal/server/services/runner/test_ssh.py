from collections.abc import Mapping
from pathlib import Path
from unittest.mock import Mock, patch

import httpx2
import pydantic
import pytest

from dstack._internal.core.consts import (
    DSTACK_RUNNER_HTTP_PORT,
    DSTACK_SHIM_HTTP_PORT,
    DSTACK_SHIM_SOCKET_PATH,
)
from dstack._internal.core.errors import SSHError
from dstack._internal.core.services.ssh.tunnel import IPSocket, SocketPair, UnixSocket
from dstack._internal.server.schemas.runner import HealthcheckResponse
from dstack._internal.server.services.runner.client import (
    LocalAddress,
    PeerConnectionError,
    ShimResponseBodyError,
    ShimResponseError,
    ShimResponseStatusError,
)
from dstack._internal.server.services.runner.pool import InstanceConnection
from dstack._internal.server.services.runner.ssh import runner_ssh_tunnel
from dstack._internal.server.testing.common import get_job_provisioning_data, get_job_runtime_data

FORWARDED_PATHS = {DSTACK_SHIM_HTTP_PORT: Path("/tmp/shim.sock")}


class TestInstanceConnection:
    def test_private_shim_control_uses_a_distinct_tunnel(self):
        ordinary = get_job_provisioning_data(dockerized=True)
        mounted = ordinary.model_copy(update={"shim_unix_socket": True})
        # On a private-socket VM, Docker may publish the runner on the unused shim TCP port.
        runtime = get_job_runtime_data(
            network_mode="bridge", ports={DSTACK_RUNNER_HTTP_PORT: DSTACK_SHIM_HTTP_PORT}
        )
        target = "dstack._internal.server.services.runner.pool.SSHTunnel"
        with patch(target) as tunnel:
            private = InstanceConnection("key", mounted, runtime, ephemeral=True)
            forwards = tunnel.call_args.kwargs["forwarded_sockets"]
            paths = private.forwarded_paths()
            assert paths[DSTACK_SHIM_HTTP_PORT] != paths[DSTACK_RUNNER_HTTP_PORT]
            assert (
                SocketPair(
                    local=UnixSocket(path=paths[DSTACK_SHIM_HTTP_PORT]),
                    remote=UnixSocket(path=DSTACK_SHIM_SOCKET_PATH),
                )
                in forwards
            )
            assert (
                SocketPair(
                    local=UnixSocket(path=paths[DSTACK_RUNNER_HTTP_PORT]),
                    remote=IPSocket(host="localhost", port=DSTACK_SHIM_HTTP_PORT),
                )
                in forwards
            )
            public = InstanceConnection("key", ordinary, None, ephemeral=True)
            assert private.key != public.key
            assert (
                SocketPair(
                    local=UnixSocket(path=public.forwarded_paths()[DSTACK_SHIM_HTTP_PORT]),
                    remote=IPSocket(host="localhost", port=DSTACK_SHIM_HTTP_PORT),
                )
                in tunnel.call_args.kwargs["forwarded_sockets"]
            )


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
    @pytest.fixture
    def conn(self):
        conn = Mock()
        conn.forwarded_paths.return_value = FORWARDED_PATHS
        return conn

    def call(self, func, dockerized: bool = False, jpd=None):
        decorated = runner_ssh_tunnel(func)
        if jpd is None:
            jpd = get_job_provisioning_data(dockerized=dockerized)
        return decorated(("private_key", None), jpd, None)

    def test_missing_connection_details_raise(self):
        jpd = get_job_provisioning_data().model_copy(update={"hostname": None})

        with pytest.raises(PeerConnectionError, match="hostname or SSH port is not known"):
            self.call(lambda addresses: "result", jpd=jpd)


class TestEphemeralConnection(BaseRunnerSSHTunnelTest):
    """`dockerized=False` takes the branch that opens a fresh connection per call."""

    @pytest.fixture(autouse=True)
    def instance_connection(self, conn):
        with patch(
            "dstack._internal.server.services.runner.ssh.InstanceConnection", return_value=conn
        ):
            yield conn

    def test_returns_result(self, conn):
        assert self.call(lambda addresses: "result") == "result"
        assert conn.close.call_count == 1

    def test_ssh_error_on_open_raises(self, conn):
        conn.open.side_effect = SSHError("no route")

        with pytest.raises(PeerConnectionError, match="failed to open an SSH connection") as exc:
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
    def test_connection_errors_raise(self, conn, exc):
        def func(addresses: Mapping[int, LocalAddress]):
            raise exc

        with pytest.raises(PeerConnectionError, match="did not get through") as raised:
            self.call(func)
        assert raised.value.__cause__ is exc
        # the connection is still released
        assert conn.close.call_count == 1

    @pytest.mark.parametrize("error_cls", [ShimResponseStatusError, ShimResponseBodyError])
    def test_api_errors_propagate(self, conn, error_cls):
        def func(addresses: Mapping[int, LocalAddress]):
            raise _make_error(error_cls)

        with pytest.raises(ShimResponseError):
            self.call(func)
        # the connection is still released
        assert conn.close.call_count == 1


class TestPooledConnection(BaseRunnerSSHTunnelTest):
    """`dockerized=True` takes the branch that reuses pooled connections."""

    @pytest.fixture(autouse=True)
    def pool(self, conn):
        with patch(
            "dstack._internal.server.services.runner.ssh.instance_connection_pool"
        ) as pool_mock:
            pool_mock.get_or_open.return_value = conn
            yield pool_mock

    def test_returns_result(self, pool):
        assert self.call(lambda addresses: "result", dockerized=True) == "result"
        assert pool.drop.call_count == 0

    @pytest.mark.parametrize(
        "error",
        [
            httpx2.ConnectError("refused"),
            httpx2.ConnectTimeout("connect timed out"),
            httpx2.ReadError("connection reset"),
            httpx2.RemoteProtocolError("server disconnected"),
        ],
    )
    def test_connection_error_drops_and_retries_once(self, pool, error):
        def func(addresses: Mapping[int, LocalAddress]):
            raise error

        with pytest.raises(PeerConnectionError, match="did not get through") as raised:
            self.call(func, dockerized=True)
        assert raised.value.__cause__ is error
        assert pool.get_or_open.call_count == 2
        assert pool.drop.call_count == 2

    def test_other_connection_errors_do_not_retry(self, pool):
        def func(addresses: Mapping[int, LocalAddress]):
            raise httpx2.ReadTimeout("too slow")

        with pytest.raises(PeerConnectionError, match="did not get through"):
            self.call(func, dockerized=True)
        assert pool.get_or_open.call_count == 1
        assert pool.drop.call_count == 0

    def test_unopenable_connection_raises(self, pool):
        pool.get_or_open.return_value = None

        with pytest.raises(PeerConnectionError, match="failed to open an SSH connection"):
            self.call(lambda addresses: "result", dockerized=True)

    @pytest.mark.parametrize("error_cls", [ShimResponseStatusError, ShimResponseBodyError])
    def test_api_errors_propagate(self, pool, error_cls):
        def func(addresses: Mapping[int, LocalAddress]):
            raise _make_error(error_cls)

        with pytest.raises(ShimResponseError):
            self.call(func, dockerized=True)
        assert pool.get_or_open.call_count == 1
        assert pool.drop.call_count == 0
