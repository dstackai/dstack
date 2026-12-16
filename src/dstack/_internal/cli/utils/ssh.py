from pathlib import Path
from typing import NamedTuple

from dstack._internal.core.errors import CLIError
from dstack._internal.utils.path import PathLike
from dstack._internal.utils.ssh import resolve_ssh_key


class PrivateSSHKey(NamedTuple):
    public: str
    private: str
    private_path: Path


def resolve_private_ssh_key(path: PathLike) -> PrivateSSHKey:
    """
    Resolves a user-provided private key path, rejecting public keys.

    Raises:
        CLIError: The key cannot be read, is invalid or unsupported, or is a public key.
    """
    try:
        public_key, _, private_key, private_key_path = resolve_ssh_key(path)
    except OSError as e:
        raise CLIError(f"Unable to read the SSH key at {path}") from e
    except ValueError as e:
        raise CLIError(f"Unsupported or invalid SSH key at {path}") from e
    if private_key is None or private_key_path is None:
        raise CLIError(f"Expected a private key at {path}, got a public key")
    return PrivateSSHKey(public=public_key, private=private_key, private_path=private_key_path)
