from contextlib import ExitStack
from typing import Callable, Optional, TypeVar

import httpx2

from dstack._internal.core.errors import SSHError
from dstack._internal.server.services.ssh_connections.connection import SSHMasterConnection
from dstack._internal.server.services.ssh_connections.errors import PeerConnectionError
from dstack._internal.server.services.ssh_connections.pool import SSHConnectionPool
from dstack._internal.server.services.ssh_connections.spec import SSHConnectionSpec

R = TypeVar("R")

CONNECTION_ERRORS = (httpx2.NetworkError, httpx2.ConnectTimeout, httpx2.RemoteProtocolError)
"""
The errors that mean the connection to the peer could not be established, or was reset or
closed by the peer, which may be due to a dead SSH connection. Timeouts other than connect
timeouts mean the peer was reached.
"""


def with_connection(
    pool: SSHConnectionPool,
    spec: SSHConnectionSpec,
    func: Callable[[SSHMasterConnection], R],
) -> R:
    """
    Calls `func` with an open connection for `spec` and maps transport failures to
    `PeerConnectionError`.

    A reusable connection that fails with one of `CONNECTION_ERRORS` is invalidated and the
    call is retried once on a new connection: we cannot rely solely on the pool's liveness
    checks (`func` may swallow errors), but still want a fast retry in case the master dies
    mid-request. A non-reusable connection is opened for this call only and not retried.

    Raises:
        PeerConnectionError: the peer could not be reached. Errors reported by the peer
            itself propagate as they are.
    """
    if not spec.reusable:
        with ExitStack() as stack:
            conn = _enter_connection(stack, pool, spec)
            try:
                return func(conn)
            except httpx2.HTTPError as e:
                raise PeerConnectionError(f"the request did not get through: {e}") from e

    error: Optional[httpx2.TransportError] = None
    for _ in range(2):
        with ExitStack() as stack:
            conn = _enter_connection(stack, pool, spec)
            try:
                return func(conn)
            except CONNECTION_ERRORS as e:
                pool.invalidate(conn)  # dead ssh connection, re-open
                error = e
            except httpx2.HTTPError as e:
                # Reached the peer, e.g. a read timeout — do not re-open the ssh connection
                raise PeerConnectionError(f"the request did not get through: {e}") from e
    raise PeerConnectionError(f"the request did not get through: {error}") from error


def _enter_connection(
    stack: ExitStack, pool: SSHConnectionPool, spec: SSHConnectionSpec
) -> SSHMasterConnection:
    try:
        return stack.enter_context(pool.connection(spec))
    except SSHError as e:
        raise PeerConnectionError(f"failed to open an SSH connection: {e}") from e
