import base64
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional, Union

import paramiko
from filelock import FileLock
from paramiko.config import SSHConfig
from paramiko.pkey import PKey, PublicBlob
from paramiko.ssh_exception import SSHException

from dstack._internal.compat import IS_WINDOWS
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import FilePath, PathLike

logger = get_logger(__name__)


default_ssh_config_path = "~/.ssh/config"

SUPPORTED_KEY_TYPES = (paramiko.RSAKey, paramiko.ECDSAKey, paramiko.Ed25519Key)


def get_public_key_fingerprint(text: str) -> str:
    pb = PublicBlob.from_string(text)
    pk = PKey.from_type_string(pb.key_type, pb.key_blob)
    return pk.fingerprint


@dataclass
class PublicKey:
    """
    A public key in OpenSSH disk format, parsed into fields.

    Converting to str renders the key back into the one-line `type blob [comment]` form.

    Attributes:
        type: The key type, e.g. `ssh-ed25519`.
        blob_base64: The base64-encoded key blob, as it appears in the key file.
        comment: The comment or None if the key has no comment.
    """

    type: str
    blob_base64: str
    comment: Optional[str] = None

    def __str__(self) -> str:
        if not self.comment:
            return f"{self.type} {self.blob_base64}"
        return f"{self.type} {self.blob_base64} {self.comment}"


def parse_public_key(key: str) -> PublicKey:
    """
    Parses a public key in OpenSSH disk format into its fields.

    Performs basic validation -- ensures that the key consists of exactly one line, that the blob
    is valid base64, and that the type field matches the type encoded in the blob. The key type
    itself is not restricted, that is, keys of any type, including types unsupported by dstack,
    are accepted.

    Options (an optional field preceding the key type in the authorized_keys format) are not
    supported -- the first field is always interpreted as a key type, so a line with options is
    rejected as invalid.

    The comment, if present, is normalized -- surrounding whitespaces are removed, adjacent
    whitespaces are collapsed into a single space.

    Args:
        key: The public key in OpenSSH disk format, a `type blob [comment]` string.

    Returns:
        The parsed key. The blob is stored as is, without decoding.

    Raises:
        ValueError: Invalid public key.
    """
    lines = key.strip().splitlines()
    if len(lines) != 1:
        raise ValueError("Expected a single line")
    try:
        type_declared, blob_base64, *comment_parts = lines[0].split()
    except ValueError:
        raise ValueError("Not enough fields")
    # paramiko.pkey.PublicBlob.from_string() performs the same key type check
    try:
        blob = base64.b64decode(blob_base64, validate=True)
        [type_length] = struct.unpack(">I", blob[:4])
        type_parsed = blob[4 : 4 + type_length].decode()
    except (ValueError, struct.error) as e:
        raise ValueError(f"Failed to parse key: {e}") from e
    if type_declared != type_parsed:
        raise ValueError(f"Key type mismatch: {type_declared} != {type_parsed}")
    if comment_parts:
        comment = " ".join(comment_parts)
    else:
        comment = None
    return PublicKey(type=type_declared, blob_base64=blob_base64, comment=comment)


def get_host_config(hostname: str, ssh_config_path: PathLike = default_ssh_config_path) -> dict:
    ssh_config_path = os.path.expanduser(ssh_config_path)
    if os.path.exists(ssh_config_path):
        config = SSHConfig.from_path(ssh_config_path)
        return config.lookup(hostname)
    return {}


def make_ssh_command_for_git(identity_file: PathLike) -> str:
    # No need to use :func:`find_ssh_client()` even on Windows even if `ssh` not in
    # Windows `PATH` -- MSYS2 git (from Git for Windows) always has access to it,
    # see https://www.msys2.org/docs/environments/ ("MSYS environment [...] is always active")
    return (
        f'ssh -F none -i "{normalize_path(identity_file)}"'
        " -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o IdentitiesOnly=yes"
    )


def make_git_env(
    *,
    disable_prompt: bool = True,
    disable_askpass: bool = False,
    disable_config: bool = False,
    identity_file: Optional[PathLike] = None,
) -> dict[str, str]:
    env: dict[str, str] = {}
    if disable_prompt:
        # Fail with error instead of prompting on the terminal (e.g., when asking for
        # HTTP authentication)
        env["GIT_TERMINAL_PROMPT"] = "0"
    if disable_askpass:
        env["GIT_ASKPASS"] = ""
        env["SSH_ASKPASS"] = ""
    if disable_config:
        # Disable system-wide config (usually /etc/gitconfig)
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        # Disable user (aka "global") config ($XDG_CONFIG_HOME/git/config or ~/.git/config)
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        # Disable repo (aka "local") config (./.git/config)
        env["GIT_DIR"] = os.devnull
    if identity_file is not None:
        env["GIT_SSH_COMMAND"] = make_ssh_command_for_git(identity_file)
    return env


def try_ssh_key_passphrase(identity_file: PathLike, passphrase: str = "") -> bool:
    ssh_keygen = find_ssh_util("ssh-keygen")
    if ssh_keygen is None:
        logger.warning("ssh-keygen not found")
        return False
    r = subprocess.run(
        [ssh_keygen, "-y", "-P", passphrase, "-f", identity_file],
        stdout=subprocess.DEVNULL,
        stderr=sys.stdout.buffer,
    )
    return r.returncode == 0


def normalize_path(path: PathLike, *, collapse_user: bool = False) -> str:
    """
    Converts a path to the most compatible format.
    On Windows, replaces backslashes with slashes.
    Additionally, if `collapse_user` is `True`, tries to replace the user home part of the path
    with `~`.

    :param path: Path object or string
    :param collapse_user: try to replace user home prefix with `~`. `False` by default.
    :return: Normalized path as string
    """
    if collapse_user and (openssh_home := _get_openssh_home()) is not None:
        # The following "reverse" expanduser operation not only makes paths shorter and "nicer",
        # but also fixes one specific issue with OpenSSH bundled with Git for Windows (MSYS2),
        # see :func:`include_ssh_config` for details.
        try:
            path = Path(path).relative_to(openssh_home)
            path = f"~/{path}"
        except ValueError:
            pass
    if IS_WINDOWS:
        # Git for Windows ssh (based on MSYS2, but there may be subtle differences between
        # vanilla MSYS2 ssh and Git for Windows ssh) supports:
        #   * C:\\Users\\User
        #   * C:/Users/User
        #   * /c/Users/User
        # does not support:
        #   * C:\Users\User (as pathllib.WindowsPath is rendered)
        # OpenSSH_for_Windows supports:
        #   * C:\Users\User
        #   * C:\\Users\\User
        #   * C:/Users/User
        # does not support:
        #   * /c/User/User
        # We use C:/Users/User format as the safest (supported by both ssh builds;
        # no backslash-escaping pitfalls)
        return str(path).replace("\\", "/")
    return str(path)


def _get_openssh_home() -> Optional[Path]:
    if IS_WINDOWS:
        return Path.home()

    # POSIX OpenSSH expands `~` from the passwd entry, even when `HOME` is overridden.
    # Match that behavior so paths under a temporary `HOME` remain absolute in SSH config.
    import pwd

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return None


def include_ssh_config(path: PathLike, ssh_config_path: PathLike = default_ssh_config_path):
    """
    Adds Include entry on top of the default ssh config file
    :param path: Absolute path to config
    :param ssh_config_path: ~/.ssh/config
    """
    ssh_config_path = os.path.expanduser(ssh_config_path)
    Path(ssh_config_path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # MSYS2 OpenSSH accepts only /c/Users/User/... format in the Include directive (although
    # it accepts C:/Users/User/... in other directives). We try to work around this issue
    # converting the path to ~/.dstack/... format.
    path = normalize_path(path, collapse_user=True)
    include = f"Include {path}\n"
    content = ""
    try:
        with FileLock(str(ssh_config_path) + ".lock"):
            if os.path.exists(ssh_config_path):
                with open(ssh_config_path, "r") as f:
                    content = f.read()
            if include not in content:
                with open(ssh_config_path, "w") as f:
                    f.write(include + content)
    except PermissionError:
        logger.warning(
            f"Couldn't update `{ssh_config_path}` due to a permissions problem.\n"
            f"The `vscode://vscode-remote/ssh-remote+<run name>/<working_dir>` and "
            f"`cursor://vscode-remote/ssh-remote+<run name>/<working_dir>` links and "
            f"the `ssh <run name>` command won't work.\n"
            f"To fix this, make sure `{ssh_config_path}` is writable, or add "
            f"`Include {path}` to the top of `{ssh_config_path}` manually.",
            extra={"markup": True},
        )


def get_ssh_config(path: PathLike, host: str) -> Optional[Dict[str, str]]:
    if os.path.exists(path):
        config = {}
        current_host = None

        with open(path, "r") as f:
            for line in f:
                line = line.strip()

                if not line or line.startswith("#"):
                    continue

                if line.startswith("Host "):
                    current_host = line.split(" ")[1]
                    config[current_host] = {}
                else:
                    key, value = line.split(maxsplit=1)
                    config[current_host][key] = value
        return config.get(host)
    else:
        return None


def update_ssh_config(path: PathLike, host: str, options: Dict[str, Union[str, int, FilePath]]):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock"):
        copy_mode = True
        content = ""
        if os.path.exists(path):
            with open(path, "r") as f:
                for line in f:
                    m = re.match(r"^Host\s+(\S+)$", line.strip())
                    if m is not None:
                        copy_mode = m.group(1) != host
                    if copy_mode:
                        content += line
        with open(path, "w") as f:
            f.write(content)
            if options:
                f.write(f"Host {host}\n")
                for k, v in options.items():
                    if isinstance(v, FilePath):
                        v = normalize_path(v.path, collapse_user=True)
                    f.write(f"    {k} {v}\n")
            f.flush()


def convert_ssh_key_to_pem(private_string: str) -> str:
    if not private_string.startswith("-----BEGIN PRIVATE KEY-----"):
        return private_string

    with tempfile.NamedTemporaryFile(mode="w+") as key_file:
        key_file.write(private_string)
        key_file.flush()
        if ssh_keygen := find_ssh_util("ssh-keygen"):
            cmd = [ssh_keygen, "-p", "-m", "PEM", "-f", key_file.name, "-y", "-q", "-N", ""]
            try:
                subprocess.run(
                    cmd,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as e:
                logger.error("Fail to convert ssh key: stdout=%s, stderr=%s", e.stdout, e.stderr)
        else:
            logger.error("Use a PEM key or install ssh-keygen to convert it automatically")
        key_file.seek(0)
        private_string = key_file.read()
    return private_string


def pkey_from_str(private_string: str) -> PKey:
    for key_type in SUPPORTED_KEY_TYPES:
        try:
            key_file = io.StringIO(private_string.strip())
            pkey = key_type.from_private_key(key_file)
            key_file.close()
            return pkey
        except (SSHException, ValueError):
            pass

    raise ValueError("Unsupported key type")


def generate_public_key(private_key: PKey) -> str:
    public_key = f"{private_key.get_name()} {private_key.get_base64()}"
    return public_key


@lru_cache(maxsize=128)
def get_public_key_from_private_key(private_key: str) -> str:
    """Derive an OpenSSH public key, reusing results for identical private keys."""
    return generate_public_key(pkey_from_str(private_key))


def resolve_ssh_key(
    path: PathLike,
) -> Union[
    tuple[str, Path, str, Path],
    tuple[str, None, str, Path],
    tuple[str, Path, None, None],
]:
    """
    Resolves a private or public key path to key contents and paths.

    If a private key is given, only supported private key types are allowed. PKCS#8 keys are
    converted to PEM, so the returned private key may differ from the file contents. If a
    corresponding ".pub" file exists, its contents is used as a public key without any validation
    and its path is returned as the public key path, otherwise a public key is generated from the
    private key and the public key path is None.

    If a public key is given, any valid public key is allowed regardless of its type, and both
    private key values are None. No corresponding private key (a file without ".pub" suffix) is
    checked.

    Args:
        path: The private or public key path.

    Returns:
        A (public key, public key path, private key, private key path) tuple.

    Raises:
        OSError: Error reading key file(s).
        ValueError: Unsupported or invalid private key or invalid public key.
    """
    path = Path(path).expanduser()
    content = path.read_text()
    private_key = convert_ssh_key_to_pem(content)
    pkey: Optional[PKey] = None
    with suppress(ValueError):
        pkey = pkey_from_str(private_key)
    if pkey is None:
        # unsupported private key or public key or garbage
        try:
            PublicBlob.from_string(content)
        except ValueError:
            # unsupported private key or garbage
            raise ValueError("Unsupported key type or invalid key")
        # any valid public key, including unsupported (without matching SUPPORTED_KEY_TYPES PKey)
        return content, path, None, None
    # supported private key
    public_key_path = path.with_name(path.name + ".pub")
    if public_key_path.is_file():
        return public_key_path.read_text(), public_key_path, private_key, path
    return generate_public_key(pkey), None, private_key, path


def check_required_ssh_version() -> bool:
    try:
        result = subprocess.run(["ssh", "-V"], capture_output=True, text=True)
    except subprocess.CalledProcessError:
        logger.error("Failed to get ssh version information")
    else:
        if result.returncode == 0:
            # Extract the version number from stderr in unix-like and window systems
            version_output = result.stderr if result.stderr.strip() else result.stdout.strip()

            match = re.search(r"_(\d+\.\d+)", version_output)
            if match:
                ssh_version = float(match.group(1))
                if ssh_version >= 8.4:
                    return True
                else:
                    return False

    return False


def find_ssh_client() -> Optional[Path]:
    """
    Finds and returns an absolute path of `ssh` executable or `None` if not found.

    If the `DSTACK_SSH_CLIENT` environment variable is set, return its value, otherwise:
        * on POSIX, look for `ssh` executable in `PATH` and return it (if any).
        * on Windows, first look for OpenSSH bundled with Git for Windows checking
        a known directory structure, then check `PATH`, and finally check a well-known location of
        OpenSSH for Windows.
    """
    path_str = os.getenv("DSTACK_SSH_CLIENT")
    if path_str:
        path = Path(path_str)
        if path.exists():
            return path.resolve()
        logger.warning("DSTACK_SSH_CLIENT=%s does not exist", path_str)
        return None
    if not IS_WINDOWS:
        path_str = shutil.which("ssh")
        if path_str:
            return Path(path_str)
        return None
    # First, we check for ssh bundled with Git for Windows (MSYS2/MinGW-w64-built OpenSSH Portable)
    # as a preferred client. It supports ForkAfterAuthentication; ControlMaster is only partially
    # supported, we don't use it.
    git_path_str = shutil.which("git")
    if git_path_str:
        # C:\Program Files\Git\cmd\git.exe -> C:\Program Files\Git\usr\bin\ssh.exe
        path = Path(git_path_str).parent.parent / "usr" / "bin" / "ssh.exe"
        if path.exists():
            return path
    # Then we check for any ssh client in PATH. It can be anything, but most likely it will be
    # OpenSSH for Windows (see below). Nonetheless, it's worth trying since it's also may be
    # MSYS2/Cygwin OpenSSH Portable.
    path_str = shutil.which("ssh")
    if path_str:
        return Path(path_str)
    # Finally we check for OpenSSH for Windows (Microsoft's fork of OpenSSH Portable).
    # It does not support some features, namely ControlMaster and ForkAfterAuthentication.
    windir_str = os.getenv("WINDIR")
    if windir_str:
        path = Path(windir_str) / "System32" / "OpenSSH" / "ssh.exe"
        if path.exists():
            return path
    return None


_ssh_util_dir: Optional[Path] = None


def find_ssh_util(name: str) -> Optional[Path]:
    """
    Returns an absolute path of a given `ssh*` utility or `None` if not found.

    :param name: a utility binary name without `.exe` suffix, e.g., `ssh-keygen`, `ssh-copy-id`.
    :return: a Path object.
    """
    global _ssh_util_dir
    if _ssh_util_dir is None:
        ssh_client_path = find_ssh_client()
        if ssh_client_path is None:
            return None
        _ssh_util_dir = ssh_client_path.parent
    if IS_WINDOWS:
        name = f"{name}.exe"
    path = _ssh_util_dir / name
    if path.exists():
        return path
    return None


def build_ssh_command(
    *,
    username: Optional[str] = None,
    hostname: str,
    port: Optional[int] = None,
    ssh_executable: Optional[str] = None,
) -> list[str]:
    """
    Builds an SSH client command line to connect.

    The resulting command is:

        ssh [username@]hostname [-p port]

    The port argument -p is only included if the port is not the default SSH port (22).

    :param username: an optional user login name.
    :param hostname: a hostname, required.
    :param port: an optional SSH port, defaults to 22.
    :param ssh_executable: an optional file name or path of the SSH client, defaults to `ssh`.
    :return: a list of command line arguments including the executable.
    """
    if ssh_executable is None:
        ssh_executable = "ssh"
    command: list[str] = [ssh_executable]
    if username is not None:
        command.append(f"{username}@{hostname}")
    else:
        command.append(hostname)
    if port is not None and port != 22:
        command.extend(("-p", str(port)))
    return command


def build_ssh_url_authority(
    *, username: Optional[str] = None, hostname: str, port: Optional[int] = None
) -> str:
    """
    Builds an authority URL component for use with ssh:// and ssh-based URLs (e.g., vscode://).

    The authority component consists of subcomponents:

        authority = [userinfo "@"] host [":" port]

    The port subcomponent is only included if the port is not the default SSH port (22).

    :param username: an optional user login name, used as the userinfo if provided.
    :param hostname: a hostname, required.
    :param port: an optional SSH port, defaults to 22.
    :return: the authority URL component as a string.
    """
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    authority = hostname
    if username is not None:
        authority = f"{username}@{authority}"
    if port is not None and port != 22:
        authority = f"{authority}:{port}"
    return authority
