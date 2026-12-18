import asyncio
import shutil
import threading
from collections.abc import AsyncGenerator, Generator, Hashable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from weakref import WeakValueDictionary

from dstack._internal.core.errors import SSHError
from dstack._internal.server.services.ssh_connections.connection import (
    SSHMasterConnection,
    get_conn_dir_name,
)
from dstack._internal.server.services.ssh_connections.spec import (
    SSHConnectionKey,
    SSHConnectionSpec,
)
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class SSHConnectionPool:
    """
    A cache of SSH master connections, keyed by `SSHConnectionSpec.key`.

    Sync callers (e.g. runner/shim clients) use `connection()`, async callers use
    `aconnection()`, which runs the blocking work in the pool's own threads.

    Connections are opened lazily and kept until they die (`ControlPersist` reaps idle ones),
    are invalidated by a caller, or are dropped with their owner.
    A connection with `via` is dropped with its parent.

    The pool owns its base dir exclusively: `start()` removes everything in it, so multiple
    processes must not share one base dir.
    """

    def __init__(self, base_dir: Path, max_async_workers: int = 32):
        """
        Args:
            base_dir: The dir for connection dirs.
            max_async_workers: How many connections `aconnection()` callers may open or close
                at once. Opening a connection takes a full SSH handshake, which can take
                seconds, so the pool uses its own threads rather than the event loop's default
                executor.
        """
        self._base_dir = base_dir
        self._executor = ThreadPoolExecutor(
            max_workers=max_async_workers, thread_name_prefix="ssh-connections"
        )
        self._connections: dict[SSHConnectionKey, SSHMasterConnection] = {}
        """
        Opened connections. An entry is added, replaced, or removed only by a thread holding
        the key's access lock, so a thread holding it can read the entry without `_state_lock`.
        """
        # Use `WeakValueDictionary` for automatic GC of unused locks and avoid manual refcounting.
        # A lock is expected to exist only while a thread holds a strong reference to it.
        self._access_locks: WeakValueDictionary[SSHConnectionKey, threading.Lock] = (
            WeakValueDictionary()
        )
        """Per-key locks that serialize opening, checking, and closing a key's connection."""
        self._children: dict[SSHConnectionKey, set[SSHConnectionKey]] = {}
        """Keys of the opened connections that go through a parent, by the parent's key."""
        self._closed = False
        self._state_lock = threading.Lock()
        """
        Guards `_connections` writes and iteration, `_children`, `_access_locks`,
        and `_closed` writes.
        Held only for the operations on them, never while opening or closing a connection.

        Lock order: a parent's access lock, then a child's access lock, then `_state_lock`.
        A child's lock is never held while taking its parent's lock: a child is opened after
        its parent has been opened and the parent's lock released.
        """

    @contextmanager
    def connection(self, spec: SSHConnectionSpec) -> Generator[SSHMasterConnection, None, None]:
        """
        Yields an open connection for `spec`.

        If `spec.reusable`, the connection is taken from the pool or opened and cached,
        and stays open after the block. Otherwise, a connection is opened for the block
        and closed after it.

        Raises:
            SSHError: the connection could not be opened, or the pool is closed.
        """
        if spec.reusable:
            yield self._get_or_open(spec)
            return
        self._raise_if_closed()
        with ExitStack() as stack:
            via = stack.enter_context(self.connection(spec.via)) if spec.via else None
            conn = SSHMasterConnection(spec, via=via)
            conn.open()
            stack.callback(conn.close)
            yield conn

    @asynccontextmanager
    async def aconnection(
        self, spec: SSHConnectionSpec
    ) -> AsyncGenerator[SSHMasterConnection, None]:
        """
        The async counterpart of `connection()`. Opening and closing run in the pool's threads.

        If the caller is cancelled while the connection is opening, the open completes in the
        background: a reusable connection stays in the pool, a non-reusable one is closed.

        Raises:
            SSHError: the connection could not be opened, or the pool is closed.
        """
        loop = asyncio.get_running_loop()
        cm = self.connection(spec)
        try:
            opening = loop.run_in_executor(self._executor, cm.__enter__)
        except RuntimeError:
            if not self._closed:
                raise
            raise SSHError("The SSH connection pool is closed") from None
        try:
            conn = await asyncio.shield(opening)
        except asyncio.CancelledError:
            opening.add_done_callback(lambda f: _exit_if_entered(f, cm, self._executor))
            raise
        try:
            yield conn
        finally:
            # The connection is released the same way whether or not the block raised.
            try:
                exiting = loop.run_in_executor(self._executor, cm.__exit__, None, None, None)
            except RuntimeError:
                if not self._closed:
                    raise
                # The pool was closed. A connection that is not cached is left for ControlPersist.
                exiting = None
            if exiting is not None:
                await asyncio.shield(exiting)

    def invalidate(self, conn: SSHMasterConnection) -> None:
        """
        Drops `conn` from the pool and closes it, so that the next call opens a new connection.
        Also drops the connections that go through `conn`.
        Does nothing if the pool no longer holds this exact connection, e.g. if another caller
        has already replaced it.
        """
        with self._get_access_lock(conn.key):
            if self._connections.get(conn.key) is not conn:
                return
            self._drop_locked(conn.key)

    def drop_owner(self, owner: Hashable) -> None:
        """
        Drops and closes all pooled connections of `owner`, and the connections that go
        through them, whatever their owner.
        """
        with self._state_lock:
            candidates = [
                key for key, conn in self._connections.items() if conn.spec.owner == owner
            ]
        for key in candidates:
            with self._get_access_lock(key):
                conn = self._connections.get(key)
                if conn is not None and conn.spec.owner == owner:
                    self._drop_locked(key)

    def start(self) -> None:
        """
        Removes connection dirs left by a previous process (e.g. after SIGKILL).
        Must be called before the pool is used.
        Leftover live masters are reaped by `ControlPersist`.
        """
        shutil.rmtree(self._base_dir, ignore_errors=True)

    def close(self) -> None:
        """
        Closes all connections, prevents new ones from being opened, and stops the pool's
        threads once they finish the queued work: queued opens fail fast, and queued closes
        of non-reusable connections still run. Safe to call concurrently with in-flight
        `connection()` and `aconnection()` calls, which raise `SSHError` after `close()`.
        """
        with self._state_lock:
            self._closed = True
            # self._connections holds cached connections, and
            # self._access_locks may hold mid-open connections not yet cached.
            keys = set(self._connections) | set(self._access_locks.keys())
        logger.debug("Closing %d SSH connection(s)", len(keys))
        for key in keys:
            self._drop(key)
        self._executor.shutdown(wait=False)

    def _get_or_open(self, spec: SSHConnectionSpec) -> SSHMasterConnection:
        key = spec.key
        via = self._get_or_open(spec.via) if spec.via is not None else None
        with self._get_access_lock(key):
            self._raise_if_closed()
            conn = self._connections.get(key)
            if conn is not None:
                if conn.is_alive():
                    return conn
                # The master process is gone — evict and reopen.
                logger.debug("SSH connection %s is dead, reopening", key)
                self._drop_locked(key)
            conn = SSHMasterConnection(
                spec, conn_dir=self._base_dir / get_conn_dir_name(key), via=via
            )
            conn.open()
            with self._state_lock:
                # The parent may have been dropped while this connection was opening.
                via_dropped = via is not None and self._connections.get(via.key) is not via
                if not via_dropped:
                    self._connections[key] = conn
                    if via is not None:
                        self._children.setdefault(via.key, set()).add(key)
            if via_dropped:
                conn.close()
                raise SSHError(f"The parent SSH connection of {key} was closed")
            return conn

    def _drop(self, key: SSHConnectionKey) -> None:
        with self._get_access_lock(key):
            self._drop_locked(key)

    def _drop_locked(self, key: SSHConnectionKey) -> None:
        with self._state_lock:
            conn = self._connections.pop(key, None)
            if conn is None:
                return
            children = self._children.pop(key, set())
            if key.via is not None and (siblings := self._children.get(key.via)) is not None:
                siblings.discard(key)
        # Close the parent first so that children being opened through it fail fast.
        try:
            conn.close()
        except Exception:
            logger.exception("Failed to close SSH connection %s", key)
        for child in children:
            self._drop(child)

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise SSHError("The SSH connection pool is closed")

    def _get_access_lock(self, key: SSHConnectionKey) -> threading.Lock:
        with self._state_lock:
            lock = self._access_locks.get(key)
            if lock is not None:
                return lock
            lock = threading.Lock()
            self._access_locks[key] = lock
            return lock


def _exit_if_entered(
    opening: asyncio.Future, cm: AbstractContextManager, executor: ThreadPoolExecutor
) -> None:
    if opening.cancelled() or opening.exception() is not None:
        return
    try:
        executor.submit(cm.__exit__, None, None, None)
    except RuntimeError:
        # The pool was closed. A connection that is not cached is left for ControlPersist.
        pass
