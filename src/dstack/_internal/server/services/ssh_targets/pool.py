import shutil
import threading
from typing import Optional

from dstack._internal.server import settings
from dstack._internal.server.services.ssh_connections.pool import SSHConnectionPool

_LEGACY_CONNECTIONS_DIR_NAMES = ["instance-connections"]
"""Dirs under `SERVER_DIR_PATH` used for connection dirs by previous server versions."""

_pool: Optional[SSHConnectionPool] = None
_pool_lock = threading.Lock()


def get_ssh_connection_pool() -> SSHConnectionPool:
    """
    Returns the server's pool of SSH connections to instances and job containers.
    The pool is created on first use, so that it picks up `SERVER_DIR_PATH` set after import
    (e.g. in tests).
    """
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = SSHConnectionPool(base_dir=settings.SERVER_DIR_PATH / "ssh-connections")
        return _pool


def start_ssh_connection_pool() -> None:
    """Removes connection dirs left by previous server processes. Call on server startup."""
    for name in _LEGACY_CONNECTIONS_DIR_NAMES:
        shutil.rmtree(settings.SERVER_DIR_PATH / name, ignore_errors=True)
    get_ssh_connection_pool().start()
