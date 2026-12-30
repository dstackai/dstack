import abc
import asyncio
import os
import shlex
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Dict, Iterable, List, Literal, NoReturn, Optional, Union

from dstack._internal.compat import IS_WINDOWS
from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.core.services.ssh import get_ssh_error
from dstack._internal.core.services.ssh.client import get_ssh_client_info
from dstack._internal.utils.common import run_async
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import FilePath, FilePathOrContent, PathLike
from dstack._internal.utils.ssh import normalize_path

logger = get_logger(__name__)
SSH_TIMEOUT = 15
SSH_DEFAULT_OPTIONS = {
    "StrictHostKeyChecking": "no",
    "UserKnownHostsFile": "/dev/null",
    "ExitOnForwardFailure": "yes",
    "StreamLocalBindUnlink": "yes",
    "ConnectTimeout": "3",
}
_VIA_MASTER_DESTINATION = "dstack-via-master.invalid"
"""A placeholder destination for `ssh -S <socket> -W`. `.invalid` never resolves (RFC 2606)."""


class Socket(abc.ABC):
    @abc.abstractmethod
    def render(self) -> str:
        pass


@dataclass
class UnixSocket(Socket):
    path: PathLike

    def render(self) -> str:
        return str(self.path)


@dataclass
class IPSocket(Socket):
    host: str
    port: int

    def render(self) -> str:
        if ":" in self.host:  # assuming IPv6
            return f"[{self.host}]:{self.port}"
        return f"{self.host}:{self.port}"


@dataclass
class SocketPair:
    local: Socket
    remote: Socket


class SSHTunnel:
    def __init__(
        self,
        destination: str,
        identity: FilePathOrContent,
        forwarded_sockets: Iterable[SocketPair] = (),
        reverse_forwarded_sockets: Iterable[SocketPair] = (),
        control_sock_path: Optional[PathLike] = None,
        options: Dict[str, str] = SSH_DEFAULT_OPTIONS,
        ssh_config_path: Union[PathLike, Literal["none"]] = "none",
        port: Optional[int] = None,
        ssh_proxies: Iterable[tuple[SSHConnectionParams, Optional[FilePathOrContent]]] = (),
        via_control_sock_path: Optional[PathLike] = None,
        batch_mode: bool = False,
        background: bool = True,
    ):
        """
        :param forwarded_sockets: Connections to the specified local sockets will be
            forwarded to their corresponding remote sockets
        :param reverse_forwarded_sockets: Connections to the specified remote sockets
            will be forwarded to their corresponding local sockets
        :param ssh_proxies: pairs of SSH connections params and optional identities,
            in order from outer to inner. If an identity is `None`, the `identity` param
            is used instead.
        :param via_control_sock_path: The control socket of an existing master connection to
            reach `destination` through, instead of connecting to it directly. `destination` is
            resolved on the master's host. No new connection is made to the master's host:
            the master forwards the stream (`ssh -S <socket> -W`). Mutually exclusive with
            `ssh_proxies`.
        :param batch_mode: If enabled, "user interaction such as password prompts and host key
            confirmation requests will be disabled", see `ssh_config(5)`, `BatchMode`.
            Although this is probably the desired behavior in all use cases, the default value
            is `False` for gradual adoption.
            Note, this option is only applied to the `destination` and `ssh_proxies`. If you
            configured `destination` with `ProxyJump` in the `ssh_config_path` config, the proxy
            jump connection will ignore this option -- in that case, you should replace `ProxyJump`
            with explicit `ProxyCommand=ssh [...] -o BatchMode=yes` in your config.
            Control commands (`check`, `close`, `exec`) always run in batch mode, since they
            only talk to the local master and must not prompt if ssh falls back to a direct
            connection.
        :param background: If False, own a foreground SSH process instead of a daemon.
            Use only the async methods and a dedicated control socket. `aopen()` waits
            for startup readiness; `wait_closed()` waits for exit without polling;
            `aclose()` cleans up the process and its ProxyCommand children.
        """
        self.destination = destination
        self.forwarded_sockets = list(forwarded_sockets)
        self.reverse_forwarded_sockets = list(reverse_forwarded_sockets)
        self.options = options
        self.port = port
        self.ssh_config_path = normalize_path(ssh_config_path)
        temp_dir = tempfile.TemporaryDirectory()
        self.temp_dir = temp_dir
        if control_sock_path is None:
            control_sock_path = os.path.join(temp_dir.name, "control.sock")
        self.control_sock_path = normalize_path(control_sock_path)
        self.identity_path = normalize_path(self._get_identity_path(identity, "identity"))
        self.ssh_proxies: list[tuple[SSHConnectionParams, PathLike]] = []
        for proxy_index, (proxy_params, proxy_identity) in enumerate(ssh_proxies):
            if proxy_identity is None:
                proxy_identity_path = self.identity_path
            else:
                proxy_identity_path = self._get_identity_path(
                    proxy_identity, f"proxy_identity_{proxy_index}"
                )
            self.ssh_proxies.append((proxy_params, proxy_identity_path))
        if via_control_sock_path is not None and self.ssh_proxies:
            raise ValueError("via_control_sock_path and ssh_proxies are mutually exclusive")
        self.via_control_sock_path = (
            normalize_path(via_control_sock_path) if via_control_sock_path is not None else None
        )
        self.batch_mode = batch_mode
        self.background = background
        self._process: Optional[asyncio.subprocess.Process] = None
        self.log_path = normalize_path(os.path.join(temp_dir.name, "tunnel.log"))
        self.ssh_client_info = get_ssh_client_info()
        self.ssh_exec_path = str(self.ssh_client_info.path)

    def open_command(self) -> List[str]:
        # Some information about how `ssh(1)` handles options:
        # 1. Command-line options override config options regardless of the order of the arguments:
        #   `ssh -S sock2 -F config` with `ControlPath sock1` in the config -> the control socket
        #   path is `sock2`.
        # 2. First argument wins:
        #   `ssh -S sock2 -S sock1` -> the control socket path is `sock2`.
        # 3. `~` is not expanded in the arguments, but expanded in the config file.
        command = [
            self.ssh_exec_path,
            "-F",
            self.ssh_config_path,
            "-i",
            self.identity_path,
            "-E",
            self.log_path,
            "-N",  # do not run commands on remote
        ]
        if self.background:
            if not self.ssh_client_info.supports_background_mode:
                raise SSHError("Unsupported SSH client")
            command += ["-f"]  # go to background after successful authentication
        else:
            command += ["-o", "ForkAfterAuthentication=no", "-o", "ControlPersist=no"]
        if self.ssh_client_info.supports_control_socket:
            # It's safe to use ControlMaster even if the ssh client does not support multiplexing
            # as long as we don't allow more than one tunnel to the specific host to be running.
            # We use this feature for control only (see :meth:`close_command`).
            command += [
                # Background connections may reuse a master. Foreground connections must
                # own their process, rather than attach to another master and exit.
                "-o",
                "ControlMaster=auto" if self.background else "ControlMaster=yes",
                "-S",
                self.control_sock_path,
            ]
        else:
            raise SSHError("Unsupported SSH client")
        if self.port is not None:
            command += ["-p", str(self.port)]
        for k, v in self.options.items():
            command += ["-o", f"{k}={v}"]
        if self.batch_mode:
            command += ["-o", "BatchMode=yes"]
            if "serveraliveinterval" not in map(str.lower, self.options):
                # Revert Debian-specific patch effect:
                # > The default is 0, indicating that these messages will not be sent
                # > to the server, or 300 if the BatchMode option is set (Debian-specific).
                # https://salsa.debian.org/ssh-team/openssh/-/blob/d87b69641b533b892b87e2eea02dbee796682d64/debian/patches/keepalive-extensions.patch#L69-77
                command += ["-o", "ServerAliveInterval=0"]
        if proxy_command := self._get_proxy_command():
            command += ["-o", proxy_command]
        for socket_pair in self.forwarded_sockets:
            command += ["-L", f"{socket_pair.local.render()}:{socket_pair.remote.render()}"]
        for socket_pair in self.reverse_forwarded_sockets:
            command += ["-R", f"{socket_pair.remote.render()}:{socket_pair.local.render()}"]
        command += [self.destination]
        return command

    def close_command(self) -> List[str]:
        return [
            *self._control_command_prefix(),
            # If the master exits during the initial exchange, fail at once instead of connecting
            # to `destination` directly, which takes until the timeout if it is not reachable.
            "-o",
            "ProxyCommand=false",
            "-O",
            "exit",
            self.destination,
        ]

    def update_proxy_identity(self, index: int, private_key: str) -> None:
        """Replace a proxy-hop key for the next open, keeping the current tunnel open.

        ServiceConnection calls this when a fleet's `proxy_jump` key changes. Replace
        the key file atomically so concurrent SSH startup never reads a partial key.
        """
        params, _ = self.ssh_proxies[index]
        identity_path = os.path.join(self.temp_dir.name, f"proxy_identity_{index}")
        # A concurrent SSH startup must see either complete key, never a partial write.
        with tempfile.NamedTemporaryFile(mode="w", dir=self.temp_dir.name, delete=False) as f:
            temporary_path = f.name
            try:
                f.write(private_key)
                f.close()
                os.replace(temporary_path, identity_path)
            finally:
                if os.path.exists(temporary_path):
                    os.unlink(temporary_path)
        self.ssh_proxies[index] = (params, identity_path)

    def check_command(self) -> List[str]:
        return [*self._control_command_prefix(), "-O", "check", self.destination]

    def exec_command(self) -> List[str]:
        return [*self._control_command_prefix(), self.destination]

    def open(self) -> None:
        if not self.background:
            raise SSHError("Foreground SSH tunnels require aopen()")
        # We cannot use `stderr=subprocess.PIPE` here since the forked process (daemon) does not
        # close standard streams if ProxyJump is used, therefore we will wait EOF from the pipe
        # as long as the daemon exists.
        self._remove_log_file()
        try:
            r = subprocess.run(
                self.open_command(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=SSH_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            msg = f"SSH tunnel to {self.destination} did not open in {SSH_TIMEOUT} seconds"
            logger.debug(msg)
            raise SSHError(msg) from e
        if r.returncode == 0:
            return
        log_output = self._read_log_file()
        self._raise_ssh_error_from_log_output(log_output)

    async def aopen(self) -> None:
        if not self.background:
            await self._aopen_foreground()
            return
        await run_async(self._remove_log_file)
        proc = await asyncio.create_subprocess_exec(
            *self.open_command(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.communicate(), SSH_TIMEOUT)
        except asyncio.TimeoutError as e:
            proc.kill()
            msg = f"SSH tunnel to {self.destination} did not open in {SSH_TIMEOUT} seconds"
            logger.debug(msg)
            raise SSHError(msg) from e
        if proc.returncode == 0:
            return
        log_output = await run_async(self._read_log_file)
        self._raise_ssh_error_from_log_output(log_output)

    async def wait_closed(self) -> int:
        """Wait for the foreground process to exit; retain it for `aclose()` cleanup."""
        if self._process is None:
            raise SSHError("No foreground SSH process to wait for")
        return await self._process.wait()

    def close(self) -> None:
        if not os.path.exists(self.control_sock_path):
            logger.debug(
                "Control socket does not exist, it seems that ssh process has already exited"
            )
            return
        try:
            proc = subprocess.run(
                self.close_command(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=SSH_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            logger.error("Failed to close SSH tunnel in %d seconds", SSH_TIMEOUT)
            return
        if proc.returncode:
            # The master may have exited on its own since the check above
            if not self.check():
                logger.debug("The ssh process has already exited")
                return
            logger.error(
                "Failed to close SSH tunnel, exit status: %d, output: %s",
                proc.returncode,
                proc.stdout,
            )

    async def aclose(self) -> None:
        if not self.background:
            if self._process is None:
                return
            cleanup = asyncio.create_task(self._close_foreground(self._process))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            return
        if not os.path.exists(self.control_sock_path):
            logger.debug(
                "Control socket does not exist, it seems that ssh process has already exited"
            )
            return
        try:
            returncode, stdout, stderr = await _arun(self.close_command(), SSH_TIMEOUT)
        except asyncio.TimeoutError:
            logger.error("Failed to close SSH tunnel in %d seconds", SSH_TIMEOUT)
            return
        if returncode:
            # The master may have exited on its own since the check above
            if not await self.acheck():
                logger.debug("The ssh process has already exited")
                return
            logger.error(
                "Failed to close SSH tunnel, exit status: %d, output: %s",
                returncode,
                stdout + stderr,
            )

    def check(self) -> bool:
        try:
            proc = subprocess.run(
                self.check_command(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=SSH_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            logger.debug("SSH tunnel check did not complete in %d seconds", SSH_TIMEOUT)
            return False
        return proc.returncode == 0

    async def acheck(self) -> bool:
        try:
            returncode, _, _ = await _arun(self.check_command(), SSH_TIMEOUT)
        except asyncio.TimeoutError:
            logger.debug("SSH tunnel check did not complete in %d seconds", SSH_TIMEOUT)
            return False
        return returncode == 0

    async def aexec(self, command: str, timeout: float = SSH_TIMEOUT) -> str:
        """
        Runs `command` on the remote host over the open tunnel.

        :param timeout: Seconds to wait for `command` to complete before killing it
            and raising `SSHError`.
        """
        try:
            returncode, stdout, stderr = await _arun([*self.exec_command(), command], timeout)
        except asyncio.TimeoutError as e:
            raise SSHError(f"Command did not complete in {timeout} seconds") from e
        if returncode != 0:
            raise SSHError(stderr.decode())
        return stdout.decode()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    async def __aenter__(self):
        await self.aopen()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.aclose()

    def _control_command_prefix(self) -> List[str]:
        # If the master does not complete the initial exchange (or, for exec, the control socket
        # is missing), OpenSSH falls back to connecting to `destination` directly, even for `-O`
        # commands. Ignore the user's ssh config and disable prompts so that such a connection
        # fails instead of waiting for input on the terminal.
        return [
            self.ssh_exec_path,
            "-F",
            "none",
            "-o",
            "BatchMode=yes",
            "-S",
            self.control_sock_path,
        ]

    async def _aopen_foreground(self) -> None:
        if self._process is not None:
            raise SSHError("Close the previous foreground SSH process before opening")
        await run_async(self._remove_log_file)
        creation = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *self.open_command(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=not IS_WINDOWS,
            )
        )
        try:
            # Retain the process handle even if cancellation arrives during its creation.
            proc = await asyncio.shield(creation)
            self._process = proc
            await asyncio.wait_for(self._wait_until_ready(proc), SSH_TIMEOUT)
        except BaseException as e:
            if self._process is None:
                try:
                    self._process = await creation
                except Exception:
                    # Preserve cancellation if creation also failed.
                    pass
            await self.aclose()
            if isinstance(e, asyncio.TimeoutError):
                raise SSHError(
                    f"SSH tunnel to {self.destination} did not open in {SSH_TIMEOUT} seconds"
                ) from e
            raise

    async def _wait_until_ready(self, proc: asyncio.subprocess.Process) -> None:
        while proc.returncode is None:
            if os.path.exists(self.control_sock_path) and await self.acheck():
                if proc.returncode is None:
                    return
                break
            await asyncio.sleep(0.1)
        log_output = await run_async(self._read_log_file)
        self._raise_ssh_error_from_log_output(log_output)

    async def _close_foreground(self, proc: asyncio.subprocess.Process) -> None:
        try:
            if IS_WINDOWS:
                proc.kill()
            else:
                # The launcher may have exited while a ProxyCommand child remains alive.
                os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        self._process = None
        # SIGKILL leaves the control socket behind. This path is owned by this tunnel.
        try:
            os.remove(self.control_sock_path)
        except FileNotFoundError:
            pass

    def _get_proxy_command(self) -> Optional[str]:
        if self.via_control_sock_path is not None:
            return self._build_via_proxy_command(self.via_control_sock_path)
        proxy_command: Optional[str] = None
        for params, identity_path in self.ssh_proxies:
            proxy_command = self._build_proxy_command(params, identity_path, proxy_command)
        return proxy_command

    def _build_proxy_command(
        self,
        params: SSHConnectionParams,
        identity_path: PathLike,
        prev_proxy_command: Optional[str],
    ) -> Optional[str]:
        command = [
            self.ssh_exec_path,
            "-i",
            str(identity_path),
            "-W",
            "%h:%p",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
        ]
        if self.batch_mode:
            # ServerAliveInterval is explained in the open_command() comment
            command += [
                "-o",
                "BatchMode=yes",
                "-o",
                "ServerAliveInterval=0",
            ]
        if prev_proxy_command is not None:
            command += ["-o", prev_proxy_command.replace("%", "%%")]
        command += [
            "-p",
            str(params.port),
            f"{params.username}@{params.hostname}",
        ]
        return "ProxyCommand=" + shlex.join(command)

    def _build_via_proxy_command(self, control_sock_path: PathLike) -> str:
        command = [
            self.ssh_exec_path,
            "-F",
            "none",
            "-o",
            "BatchMode=yes",
            "-S",
            str(control_sock_path).replace("%", "%%"),
            "-W",
            "%h:%p",
            # The master's control socket ignores the destination, but ssh falls back to
            # connecting to it directly if the master is gone. An unresolvable name makes
            # the fallback fail instead of reaching some other host.
            _VIA_MASTER_DESTINATION,
        ]
        return "ProxyCommand=" + shlex.join(command)

    def _read_log_file(self) -> Optional[bytes]:
        try:
            with open(self.log_path, "rb") as f:
                return f.read()
        except OSError as e:
            logger.debug("Failed to read SSH tunnel log file %s: %s", self.log_path, e)
            return None

    def _remove_log_file(self) -> None:
        try:
            os.remove(self.log_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.debug("Failed to remove SSH tunnel log file %s: %s", self.log_path, e)

    def _raise_ssh_error_from_log_output(self, output: Optional[bytes]) -> NoReturn:
        if output is None:
            msg = "(no log file)"
            ssh_error = SSHError()
        else:
            msg = output
            ssh_error = get_ssh_error(output)
        logger.debug("SSH tunnel failed: %s", msg)
        raise ssh_error

    def _get_identity_path(self, identity: FilePathOrContent, tmp_filename: str) -> PathLike:
        if isinstance(identity, FilePath):
            return identity.path
        identity_path = os.path.join(self.temp_dir.name, tmp_filename)
        with open(
            identity_path, opener=lambda path, flags: os.open(path, flags, 0o600), mode="w"
        ) as f:
            f.write(identity.content)
        return identity_path


async def _arun(command: List[str], timeout: float) -> tuple[int, bytes, bytes]:
    """
    Runs `command` with stdin redirected from /dev/null and returns its exit status, stdout,
    and stderr. Kills and reaps the process on cancellation or if it does not exit in
    `timeout` seconds, preserving the cancellation or `asyncio.TimeoutError`.
    """
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    assert proc.returncode is not None
    return proc.returncode, stdout, stderr


def ports_to_forwarded_sockets(
    ports: Dict[int, int], bind_local: str = "localhost"
) -> List[SocketPair]:
    """
    Converts remote->local ports mapping to List[SocketPair] suitable for SSHTunnel
    """
    return [
        SocketPair(
            local=IPSocket(host=bind_local, port=port_local),
            remote=IPSocket(host="localhost", port=port_remote),
        )
        for port_remote, port_local in ports.items()
    ]
