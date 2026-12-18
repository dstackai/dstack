import hashlib
import os
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from dstack._internal.core.services.ssh.tunnel import (
    IPSocket,
    SocketPair,
    SSHTunnel,
    UnixSocket,
)
from dstack._internal.server.services.ssh_connections.spec import (
    Forward,
    SSHConnectionKey,
    SSHConnectionSpec,
)
from dstack._internal.utils.path import make_tmp_symlink_to_dir

MIN_ALIVE_CHECK_INTERVAL = 30
"""How often (at most) `SSHMasterConnection.is_alive()` runs `ssh -O check`, in seconds."""


class SSHMasterConnection:
    """
    A background SSH ControlMaster process that forwards `spec.forwards` to local Unix sockets.
    Requests go over the forwarded sockets as channels of the master's single SSH session.
    """

    def __init__(
        self,
        spec: SSHConnectionSpec,
        conn_dir: Optional[Path] = None,
        via: Optional["SSHMasterConnection"] = None,
    ) -> None:
        """
        Args:
            spec: What to connect to and forward.
            conn_dir: A dir for the control socket and the forwarded sockets, owned by this
                connection, so that the same spec maps to the same paths across reopens.
                If not set, a unique temporary dir is used (for connections that are not
                reused).
            via: The open connection for `spec.via`. Required if and only if `spec.via` is set.
        """
        if (spec.via is None) != (via is None):
            raise ValueError("`via` must be passed if and only if `spec.via` is set")
        if via is not None and via.key != spec.key.via:
            raise ValueError("`via` does not match `spec.via`")
        self.spec = spec
        self.key = spec.key
        self._last_verified_at: float = 0.0
        self._temp_dir, self._effective_conn_dir, self._real_conn_dir = _resolve_conn_dir(conn_dir)
        self._control_socket_path = self._effective_conn_dir / "control.sock"
        self._real_control_socket_path = self._real_conn_dir / "control.sock"
        self._forwarded_paths = {
            forward: self._effective_conn_dir / f"{forward.host}-{forward.port}.sock"
            for forward in spec.forwards
        }
        self._tunnel = SSHTunnel(
            destination=f"{spec.target.username}@{spec.target.hostname}",
            port=spec.target.port,
            identity=spec.identity,
            control_sock_path=self._control_socket_path,
            forwarded_sockets=[
                SocketPair(
                    local=UnixSocket(path=path),
                    remote=IPSocket(host=forward.host, port=forward.port),
                )
                for forward, path in self._forwarded_paths.items()
            ],
            ssh_proxies=[(hop.params, hop.identity) for hop in spec.hops],
            via_control_sock_path=via.control_socket_path if via is not None else None,
            options=dict(spec.options),
            batch_mode=True,
        )

    @property
    def control_socket_path(self) -> Path:
        """The master's control socket, at a path short enough to pass to ssh."""
        return self._control_socket_path

    def open(self) -> None:
        """
        Raises:
            SSHError: the connection could not be established.
        """
        # A control socket left by a killed master or by a master that exited after
        # its tmp symlink was deleted prevents ssh from becoming a mux master
        # ("ControlSocket ... already exists, disabling multiplexing").
        # Remove it unless it's served by a live master (then open() attaches to it).
        if self._real_control_socket_path.exists() and not self._tunnel.check():
            self._real_control_socket_path.unlink(missing_ok=True)
        self._tunnel.open()
        self._last_verified_at = time.monotonic()

    def is_alive(self) -> bool:
        """
        Verifies that the connection's SSH master process is alive:

        1. The control socket exists (a stat). Catches cleanly exited masters (incl. ControlPersist).
        2. `ssh -O check`. Catches killed masters that left a stale socket file behind.
            Rate-limited to once per `MIN_ALIVE_CHECK_INTERVAL`.

        Does not detect half-open TCP (ServerAliveInterval converts it into a clean exit)
        or mid-request deaths (handled by the callers' invalidate-on-error pattern).
        """
        if not self._control_socket_path.exists():
            return False
        now = time.monotonic()
        if now - self._last_verified_at < MIN_ALIVE_CHECK_INTERVAL:
            return True
        if not self._tunnel.check():
            return False
        # Keep the symlink fresh so that age-based /tmp cleanup is less likely to remove it.
        try:
            os.utime(self._effective_conn_dir, follow_symlinks=False)
        except OSError:
            pass
        self._last_verified_at = now
        return True

    def forwarded_path(self, forward: Forward) -> Path:
        """Returns the local Unix socket path of a forward from `spec.forwards`."""
        return self._forwarded_paths[forward]

    def close(self) -> None:
        self._tunnel.close()
        # Remove a stale control.sock left by a killed master, forwarded UDS files
        # (ssh does not unlink them on exit), and the dir itself, so that
        # the connections dir does not accumulate dirs of gone targets.
        # A master that survives close() because it is unreachable via a deleted
        # symlink is reaped by ControlPersist.
        shutil.rmtree(self._real_conn_dir, ignore_errors=True)


def get_conn_dir_name(key: SSHConnectionKey) -> str:
    """
    A stable dir name for a key: readable target plus a digest of the whole key, which also
    covers the forwards and the hops.
    """
    digest = hashlib.sha256(repr(key).encode()).hexdigest()[:16]
    return f"{key.target.hostname}:{key.target.port}-{digest}"


def _resolve_conn_dir(
    conn_dir: Optional[Path],
) -> tuple[TemporaryDirectory, Path, Path]:
    """
    Returns (temp dir to retain, dir to be used by ssh, real conn dir).
    """
    if conn_dir is None:
        temp_dir = TemporaryDirectory()
        path = Path(temp_dir.name)
        return temp_dir, path, path

    conn_dir.mkdir(parents=True, exist_ok=True)
    # conn_dir can have a long path that won't be accepted by the ssh command,
    # so we create a short temporary symlink.
    # The symlink may be removed by age-based /tmp cleanup while the connection is still alive.
    # The connection dir will be removed and the connection is re-opened.
    temp_dir, conn_symlink_dir = make_tmp_symlink_to_dir(
        dirpath=conn_dir,
        symlink_dirname="connection",
    )
    return temp_dir, conn_symlink_dir, conn_dir
