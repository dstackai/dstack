from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field
from typing import Optional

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
    via: Optional["SSHConnectionKey"] = None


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
    via: Optional["SSHConnectionSpec"] = None
    """
    The parent connection to reach `target` through. `target` is resolved on the parent's
    target host, e.g. `localhost` is the parent target's loopback.

    The parent is opened first and its master forwards the stream, so no new connection is
    made to the parent's host. The connection depends on the parent: it dies with the parent,
    and the pool drops it when the parent is dropped.

    Only one level is supported: the parent cannot have `via` itself. Jump hosts on the way
    belong to the parent's `hops`.
    """
    options: Mapping[str, str] = field(default_factory=dict)
    """`ssh -o` options. Take effect when a connection is opened, not on a live one."""

    def __post_init__(self) -> None:
        if self.via is None:
            return
        if self.hops:
            raise ValueError("A connection with `via` cannot have `hops`, set them on `via`")
        if self.via.via is not None:
            raise ValueError("Only one level of `via` is supported")
        if self.reusable and not self.via.reusable:
            raise ValueError("A reusable connection cannot depend on a non-reusable `via`")

    def route(self) -> list[tuple[SSHConnectionParams, FileContent]]:
        """
        Returns the hosts the connection goes through with their identities, from the first
        hop (or the parent's first hop) to `target`.
        """
        route = self.via.route() if self.via is not None else []
        route.extend((hop.params, hop.identity) for hop in self.hops)
        route.append((self.target, self.identity))
        return route

    @property
    def key(self) -> SSHConnectionKey:
        return SSHConnectionKey(
            target=self.target,
            forwards=self.forwards,
            hops=tuple(hop.params for hop in self.hops),
            via=self.via.key if self.via is not None else None,
        )
