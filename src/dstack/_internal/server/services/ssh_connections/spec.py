from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field

from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.utils.path import FileContent


@dataclass(frozen=True)
class Forward:
    """
    A remote TCP address forwarded to a local Unix socket.
    `host` is resolved by the sshd of the connection's target, so `localhost` is the target's
    loopback.
    """

    host: str
    port: int


@dataclass(frozen=True, eq=False)
class SSHHop:
    """A jump host the connection goes through via `ProxyCommand`."""

    params: SSHConnectionParams
    identity: FileContent = field(repr=False)


@dataclass(frozen=True)
class SSHConnectionKey:
    """
    The identity of a pooled connection: what it connects to and what it forwards.
    Contains no secrets or tuning options, so it is safe to log.
    """

    target: SSHConnectionParams
    forwards: tuple[Forward, ...]
    hops: tuple[SSHConnectionParams, ...] = ()


@dataclass(frozen=True, eq=False)
class SSHConnectionSpec:
    """
    Everything needed to open an SSH connection.
    Specs are not hashable on purpose: the pool identifies connections by `key`.
    """

    target: SSHConnectionParams
    identity: FileContent = field(repr=False)
    forwards: tuple[Forward, ...]
    owner: Hashable
    """
    Groups connections for `SSHConnectionPool.drop_owner()`, e.g. all connections to an
    instance. Opaque to the pool.
    """
    reusable: bool
    """
    Whether the connection may be kept open and reused by later calls.
    Non-reusable connections are opened for one call and closed after it.
    """
    hops: tuple[SSHHop, ...] = ()
    options: Mapping[str, str] = field(default_factory=dict)
    """`ssh -o` options. Take effect when a connection is opened, not on a live one."""

    @property
    def key(self) -> SSHConnectionKey:
        return SSHConnectionKey(
            target=self.target,
            forwards=self.forwards,
            hops=tuple(hop.params for hop in self.hops),
        )
